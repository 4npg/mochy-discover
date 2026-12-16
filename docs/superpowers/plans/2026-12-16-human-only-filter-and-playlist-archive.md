# Human-Only Music Verification & Daily Playlist Archiving Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate AI-generated tracks and spam-farm channels across `mochy-discover` playlists and Smart Radio via a strict free multi-catalog human verification gate (Deezer + Apple iTunes), and preserve past `Discover Daily` playlists in Mochy's `Library.json` instead of overwriting them in place.

**Architecture:** Extend `AppConfig` and CLI (`human_filter_mode`, `min_artist_fans`, `daily_archive_keep`) while keeping built-in AI detection active even when an existing `config.toml` carries legacy `exclude_keywords`; add `DeezerClient.search_tracks`/`artist_details` plus a rate-limited, cached `ITunesClient`; implement a 3-tier verification pipeline (`engine/human_verify.py`) plugged into `run_refresh` and `run_smart_radio` with circuit-breaker abort protection; and update `mochy_io.write_managed_playlists` to archive changed `mochy-discover-daily` playlists under unpinned `mochy-discover-archive-daily-*` entries capped at `daily_archive_keep` (`14`) so reference-safe GC preserves songs until archives expire.

**Tech Stack:** Python 3.14, `httpx`, SQLite (`StateStore` cache), `tomli_w`/`tomllib`, `pytest` (`httpx.MockTransport`), Windows `Library.json` JSON I/O.

**Spec:** `docs/superpowers/specs/2026-12-16-human-only-filter-and-playlist-archive-design.md`

## Global Constraints

- Work directly on `main`. Never touch or mutate `C:\Users\Admin\AppData\Roaming\Mochy\Library.json`, `C:\Users\Admin\AppData\Local\mochy-discover`, or Windows Task Scheduler during tests or verification.
- Never call Spotify Web API or unauthenticated `open.spotify.com` scraping workarounds.
- Apple iTunes requests MUST default to `rps = 0.30` (<= 18 req/min, strictly below Apple's ~20 req/min IP limit), cache hits for 14 days and HTTP 200 misses for 3 days, NEVER cache `"error"` responses, and NEVER attempt a secondary country fallback after `"error"`.
- Built-in AI keyword detection MUST work even when loading an existing `config.toml` containing an older `exclude_keywords` list.
- All HTTP verification tests run completely offline via `httpx.MockTransport` or stubs; all PowerShell commands use PowerShell 5.1 syntax (`;` instead of `&&`/`||`).

## Review Focus

1. An existing `config.toml` from an older install with only `exclude_keywords = ["sped up"]` still rejects `"Suno AI Version"` / `"Artist (Udio)"` / `"Album (AI Generated)"` and `"V-Ballad"` in `strict` and `standard` modes without needing manual config edits.
2. When a user plays/re-runs `mochy-discover apply` twice with the same staged `Discover Daily` (`songIds` unchanged), `write_managed_playlists` creates zero duplicate archive playlists; and when a distinct `Discover Daily` rotates an archive past `daily_archive_keep = 14`, unplayed injected songs unique to the evicted archive are pruned by GC while songs in the retained 14 archives remain intact in `Library.json["songs"]`.
3. A transient iTunes `429`/network outage (`>= 3` consecutive `"error"` results) triggers the circuit breaker immediately without trying a fallback storefront or stalling toward Task Scheduler's `PT10M` limit; cached SQLite iTunes hits still evaluate cleanly, and if `Discover Daily` drops below `max(4, playlist_size // 2)` after a circuit-breaker trip, `run_refresh` aborts cleanly without mutating `Library.json`, `staged_playlists`, or `last_refresh_date`.
4. Homonymous or fuzzy-search false matches (e.g., searching `"V-Ballad - Believe in Me"` returning `"Olivia Rodrigo"`, or `"Lãng"` returning an unrelated `"Lang"`) fail the strict similarity check (`artist_sim >= 0.85` and `title_sim >= 0.80`; exact normalized artist match for artist-name fallback) instead of bypassing Tier 2/3.
5. Legitimate multi-part song titles containing `"Pt. 2"` (e.g., `"Song Pt. 2"`) by a verified artist (`>= 50` fans, clean catalog ratio) pass Tier 1–3, while genre-suffixed spam artists (e.g., `"Nguyên R&B"` ending with `" r&b"`) require `max(min_artist_fans, 200)` fans in both `"strict"` and `"standard"` and spam farms fail before touching iTunes in `"standard"` mode.

---

### Task 1: Config Knobs, CLI Config Support & Shared Matcher Helpers

**Files:**
- Modify: `src/mochy_discover/config.py:28-163`
- Modify: `src/mochy_discover/cli.py:554-646`
- Modify: `src/mochy_discover/engine/matcher.py:59-151`
- Test: `tests/test_config_and_db.py`
- Test: `tests/test_cli_and_tui.py`
- Test: `tests/test_matcher_and_bandit.py`

**Interfaces:**
- Produces in `src/mochy_discover/config.py`:
  - `AppConfig` fields: `human_filter_mode: str = "strict"`, `min_artist_fans: int = 50`, `daily_archive_keep: int = 14` (persisted via `save_config` and loaded cleanly by `load_config`).
  - `DEFAULT_EXCLUDE_KEYWORDS` includes `"suno"`, `"udio"`, `"ai cover"`, `"ai version"`, `"ai generated"`, `"ai music"`, `"ai song"`, `"ai vocal"`, `"ai remix"`, `"made with ai"`, `"nhạc ai"`, `"nhac ai"`.
- Produces in `src/mochy_discover/engine/matcher.py`:
  - `strip_benign_editions(title: str) -> str`
  - `blended_similarity(a: str, b: str) -> float`
  - `track_artist_similarity(query_artist: str, artist_names: list[str]) -> float`

- [ ] **Step 1: Write failing tests in `tests/test_config_and_db.py`, `tests/test_cli_and_tui.py`, and `tests/test_matcher_and_bandit.py`**

In `tests/test_config_and_db.py`:
```python
def test_human_filter_and_archive_config_defaults_roundtrip_and_ai_keywords(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert cfg.human_filter_mode == "strict"
    assert cfg.min_artist_fans == 50
    assert cfg.daily_archive_keep == 14
    for kw in ("suno", "udio", "ai cover", "ai generated", "nhạc ai"):
        assert kw in cfg.exclude_keywords

    cfg.human_filter_mode = "standard"
    cfg.min_artist_fans = 80
    cfg.daily_archive_keep = 7
    save_config(tmp_path, cfg)

    reloaded = load_config(tmp_path)
    assert reloaded.human_filter_mode == "standard"
    assert reloaded.min_artist_fans == 80
    assert reloaded.daily_archive_keep == 7
```

In `tests/test_cli_and_tui.py`:
```python
def test_cli_config_set_validates_and_prints_human_filter_and_archive_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    assert main(["--data-dir", str(data_dir), "config", "set", "human_filter_mode", "standard"]) == 0
    assert main(["--data-dir", str(data_dir), "config", "set", "min_artist_fans", "75"]) == 0
    assert main(["--data-dir", str(data_dir), "config", "set", "daily_archive_keep", "10"]) == 0
    assert main(["--data-dir", str(data_dir), "config", "set", "human_filter_mode", "invalid"]) == 1
    assert main(["--data-dir", str(data_dir), "config", "set", "min_artist_fans", "-1"]) == 1
    assert main(["--data-dir", str(data_dir), "config", "set", "daily_archive_keep", "-2"]) == 1

    capsys.readouterr()
    assert main(["--data-dir", str(data_dir), "--ascii", "config", "show"]) == 0
    out = capsys.readouterr().out
    assert "human_filter_mode" in out and "standard" in out
    assert "min_artist_fans" in out and "75" in out
    assert "daily_archive_keep" in out and "10" in out
```

In `tests/test_matcher_and_bandit.py`:
```python
def test_exported_similarity_helpers_handle_diacritics_and_multi_artists() -> None:
    from mochy_discover.engine.matcher import (
        blended_similarity,
        strip_benign_editions,
        track_artist_similarity,
    )

    assert strip_benign_editions("Để Ý (Official Audio)") == "Để Ý"
    assert blended_similarity("Đêm Giao Mùa", "Dem Giao Mua") >= 0.90
    assert track_artist_similarity("VSTRA", ["VSTRA", "Tyronee"]) == 1.0
    assert track_artist_similarity("V-Ballad", ["Olivia Rodrigo"]) < 0.40
```

- [ ] **Step 2: Run tests to verify failure**

Run: `.\.venv\Scripts\pytest.exe tests/test_config_and_db.py -k "human_filter_and_archive" tests/test_cli_and_tui.py -k "human_filter_and_archive" tests/test_matcher_and_bandit.py -k "exported_similarity" -v`
Expected: FAIL (`AttributeError` / `ImportError` / `AssertionError`).

- [ ] **Step 3: Implement changes in `config.py`, `cli.py`, and `matcher.py`**

- `src/mochy_discover/config.py`:
  - Add `"suno"`, `"udio"`, `"ai cover"`, `"ai version"`, `"ai generated"`, `"ai music"`, `"ai song"`, `"ai vocal"`, `"ai remix"`, `"made with ai"`, `"nhạc ai"`, `"nhac ai"` to `DEFAULT_EXCLUDE_KEYWORDS`.
  - Add `VALID_HUMAN_FILTER_MODES = ("strict", "standard", "off")`.
  - Add `human_filter_mode: str = "strict"`, `min_artist_fans: int = 50`, `daily_archive_keep: int = 14` to `AppConfig`.
  - Update `load_config` (normalize `human_filter_mode` to lowercase if in `VALID_HUMAN_FILTER_MODES`, clamp/int-parse `min_artist_fans` & `daily_archive_keep` >= 0; keep existing file defaults when absent) and `save_config` (write all 3 keys to TOML payload).
- `src/mochy_discover/cli.py`:
  - Print `human_filter_mode`, `min_artist_fans`, and `daily_archive_keep` in `_print_config`.
  - Handle `human_filter_mode` (`strict`/`standard`/`off`), `min_artist_fans` (`>= 0`), and `daily_archive_keep` (`>= 0`) in `_apply_config_set`, raising `ValueError` on invalid values.
- `src/mochy_discover/engine/matcher.py`:
  - Expose `strip_benign_editions` (alias/rename `_strip_benign_editions` keeping `_strip_benign_editions` if any internal/test imports use it), `blended_similarity(a: str, b: str) -> float`, and `track_artist_similarity(query_artist: str, artist_names: list[str]) -> float` (reusing the same `lead / 0.95 * other / 0.95 * joined` weighting as `_artist_similarity`, which can delegate to `track_artist_similarity`).

- [ ] **Step 4: Run targeted tests to verify pass**

Run: `.\.venv\Scripts\pytest.exe tests/test_config_and_db.py tests/test_cli_and_tui.py tests/test_matcher_and_bandit.py -v`
Expected: PASS (all existing + new tests pass).

- [ ] **Step 5: Commit**

```bash
git add src/mochy_discover/config.py src/mochy_discover/cli.py src/mochy_discover/engine/matcher.py tests/test_config_and_db.py tests/test_cli_and_tui.py tests/test_matcher_and_bandit.py
git commit -m "feat: add human filter/archive config, CLI settings, and shared matcher helpers"
```

---

### Task 2: Deezer Track/Artist Lookup Additions & `ITunesClient`

**Files:**
- Modify: `src/mochy_discover/clients/deezer.py:151-247`
- Create: `src/mochy_discover/clients/itunes.py`
- Modify: `src/mochy_discover/clients/__init__.py`
- Test: `tests/test_clients.py`

**Interfaces:**
- Consumes: `StateStore.get_cache`, `StateStore.set_cache`.
- Produces in `src/mochy_discover/clients/deezer.py`:
  - `DeezerClient.search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]` (14d cache key `deezer:search_track:{norm_query}:{limit}`).
  - `DeezerClient.artist_details(self, artist_id: int) -> dict[str, Any] | None` (14d cache key `deezer:artist:{aid}`).
- Produces in `src/mochy_discover/clients/itunes.py` (re-exported in `clients/__init__.py`):
  - `ITunesSearchResult(status: Literal["hit", "miss", "error"], results: list[dict[str, Any]], country: str)` dataclass (`slots=True`, `frozen=True`).
  - `ITunesClient(store: StateStore, http: httpx.AsyncClient | None = None, rps: float = 0.30, retry_base_delay: float = 1.0)` with `async def aclose()`, `__aenter__`/`__aexit__`, and `async def search_songs(self, term: str, *, country: str = "VN", limit: int = 5, cache_only: bool = False) -> ITunesSearchResult`.

- [ ] **Step 1: Write failing tests in `tests/test_clients.py`**

Add offline `httpx.MockTransport` tests verifying:
1. `test_deezer_search_tracks_and_artist_details_use_14d_cache`: `/search/track` returns `data` list and caches in SQLite; `/artist/{id}` returns `nb_fan` / `nb_album` and caches in SQLite.
2. `test_itunes_client_caches_hits_and_200_misses_but_never_caches_429_errors`:
   - Clean HTTP 200 non-empty `results` -> `status="hit"`, cached for 14d (second call skips transport).
   - Clean HTTP 200 `results: []` -> `status="miss"`, cached for 3d (second call skips transport, returns `status="miss"` without network).
   - HTTP 429 / 403 / 5xx / `httpx.RequestError` -> retries up to 2 times (`429`/`5xx`/transport error; `403` returns `"error"` without retry) and returns `status="error"`; subsequent call with healthy transport succeeds (`status="hit"`), proving errors are NEVER cached.
   - `cache_only=True` when cache is absent returns `ITunesSearchResult(status="error", results=[], country=...)` without hitting HTTP transport, while returning cached `"hit"`/`"miss"` if cached.
3. `test_itunes_client_enforces_safe_default_rps_and_rate_spacing`:
   - `ITunesClient(store)._rps == 0.30` (<= 18 req/min).
   - Two consecutive uncached calls with fake monotonic clock/sleep space out by `>= 1 / rps`.

- [ ] **Step 2: Run tests to verify failure**

Run: `.\.venv\Scripts\pytest.exe tests/test_clients.py -k "deezer_search_tracks or itunes_client" -v`
Expected: FAIL (`ImportError` / `AttributeError`).

- [ ] **Step 3: Implement Deezer extensions and `ITunesClient`**

- In `src/mochy_discover/clients/deezer.py`:
  - Add `search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]`: normalize whitespace/lowercase `cleaned = " ".join(query.strip().split())`, return `[]` if empty, call `self._cached_list(f"deezer:search_track:{cleaned.lower()}:{max(1, int(limit))}", "/search/track", {"q": cleaned, "limit": max(1, int(limit))}, _TTL_14D)`.
  - Add `artist_details(self, artist_id: int) -> dict[str, Any] | None`: call `self._cached_dict(f"deezer:artist:{int(artist_id)}", f"/artist/{int(artist_id)}", _TTL_14D)`.
- Create `src/mochy_discover/clients/itunes.py`:
  - Mirror `DeezerClient`'s async `_http` ownership, `_rate_lock` spacing (`rps=0.30` default, validating `rps > 0` and `retry_base_delay >= 0`), and `aclose()` lifecycle.
  - `search_songs(term, *, country="VN", limit=5, cache_only=False) -> ITunesSearchResult`:
    - Normalize `clean_term = " ".join(term.strip().split())`, `ctry = (country or "VN").strip().upper()`, `lim = max(1, int(limit))`. If empty `clean_term`, return `ITunesSearchResult("miss", [], ctry)`.
    - Cache key: `f"itunes:search:{ctry}:{clean_term.lower()}:{lim}"`.
    - Check `self._store.get_cache(cache_key, _now_ms())`: if dict with `results` list, return `"hit"` if non-empty else `"miss"`.
    - If `cache_only=True` and cache missed: return `ITunesSearchResult("error", [], ctry)`.
    - Otherwise GET `https://itunes.apple.com/search` with `params={"term": clean_term, "media": "music", "entity": "song", "country": ctry, "limit": lim}` under rate limiter; retry up to `_MAX_RETRIES = 2` ONLY on `resp.status_code == 429`, `500 <= resp.status_code < 600`, or `(httpx.RequestError, ValueError)`. On HTTP `400..499` (non-429, e.g. `403`), return `"error"` immediately without caching.
    - On HTTP `200`: validate `isinstance(payload.get("results"), list)`; extract dicts; if empty cache `{"results": []}` for `3 * _DAY_SECS` and return `"miss"`; if non-empty cache `{"results": items}` for `14 * _DAY_SECS` and return `"hit"`.
- Export `ITunesClient`, `ITunesSearchResult` in `src/mochy_discover/clients/__init__.py`.

- [ ] **Step 4: Run `tests/test_clients.py` to verify pass**

Run: `.\.venv\Scripts\pytest.exe tests/test_clients.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/mochy_discover/clients/deezer.py src/mochy_discover/clients/itunes.py src/mochy_discover/clients/__init__.py tests/test_clients.py
git commit -m "feat: add Deezer track/artist details and rate-limited cached ITunesClient"
```

---

### Task 3: Archive Previous `Discover Daily` in `mochy_io.py` with Retention Cap & Reference-Safe GC

**Files:**
- Modify: `src/mochy_discover/mochy_io.py:21-52, 457-591, 631-694`
- Test: `tests/test_mochy_io.py`

**Interfaces:**
- Produces in `src/mochy_discover/mochy_io.py`:
  - Constant `ARCHIVE_DAILY_PREFIX = "mochy-discover-archive-daily-"`
  - `write_managed_playlists(library_path: Path, backup_dir: Path, store: StateStore, playlists: list[ManagedPlaylist], max_backups: int = 10, *, daily_archive_keep: int = 14) -> dict[str, int]` (returning `written_playlists`, `added_songs`, `pruned_songs`, `removed_playlists`, `archived_playlists`)
  - `graceful_restart_apply(mochy_dir: Path, library_path: Path, backup_dir: Path, store: StateStore, playlists: list[ManagedPlaylist], saved_exe: Path | None, force: bool = False, wait_secs: float = 4.0, *, daily_archive_keep: int = 14) -> tuple[bool, str]`

- [ ] **Step 1: Update legacy non-archive assertion & write failing tests in `tests/test_mochy_io.py`**

In `tests/test_mochy_io.py`:
- Update line 261–268 (`test_write_managed_playlists_reference_safe_gc_and_field_preservation`): pass `daily_archive_keep=0` for that immediate-prune GC test and assert `stats == {"written_playlists": 2, "added_songs": 1, "pruned_songs": 1, "removed_playlists": 1, "archived_playlists": 0}`.
- Add tests covering:
  1. `test_write_managed_playlists_archives_old_daily_unpinned_and_skips_identical_reapply`:
     - Writing new `Discover Daily` with different `songIds` archives the previous `mochy-discover-daily` into a playlist whose `id` starts with `"mochy-discover-archive-daily-"`, `isPinned` is `False`, `songIds` preserves the old daily tracks, old unplayed songs remain in `raw["songs"]` (NOT pruned by GC), while `mochy-discover-mix-1..3` remain replaced in place without creating Mix archives.
     - Re-applying with identical `Discover Daily` `songIds` returns `archived_playlists == 0` and does NOT create a duplicate archive.
     - Two different refreshes on the same calendar day disambiguate both archived playlist IDs and display names (first `"Discover Daily (DD/MM)"`, second includes time / `#2`).
  2. `test_write_managed_playlists_rotates_daily_archives_and_gc_prunes_evicted_songs`:
     - With `daily_archive_keep=2`, applying 4 distinct `Discover Daily` rotations retains only the 2 newest `mochy-discover-archive-daily-*` entries, keeps unplayed songs from the 2 retained archives in `Library.json["songs"]`, and prunes unplayed injected songs that belonged only to the evicted oldest archive (while preserving any liked/played song even from evicted archives).

- [ ] **Step 2: Run `tests/test_mochy_io.py` to verify failure**

Run: `.\.venv\Scripts\pytest.exe tests/test_mochy_io.py -v`
Expected: FAIL (`TypeError` on `daily_archive_keep`, missing archive behavior).

- [ ] **Step 3: Implement archive creation and cap rotation in `mochy_io.py`**

In `src/mochy_discover/mochy_io.py`:
- Define `ARCHIVE_DAILY_PREFIX = "mochy-discover-archive-daily-"`.
- Before `_replace_managed_playlists`: check if incoming `playlists` includes `MANAGED_PLAYLIST_IDS[0]` (`"mochy-discover-daily"`), and locate existing `"mochy-discover-daily"` in `existing_playlists`.
- Extract helper `_archive_previous_daily_if_changed(existing_playlists, incoming_playlists, now_ms, daily_archive_keep) -> tuple[dict[str, Any] | None, int]`:
  - Only archive if `daily_archive_keep > 0`, existing daily entry is a dict with non-empty `songIds`, incoming daily exists, and `[str(x) for x in old_song_ids] != [t.song.id for t in incoming_daily.tracks]`.
  - Format `ts_ms = int(old_entry.get("createdAt") or 0) or now_ms` in local `datetime.fromtimestamp(ts_ms / 1000)` -> base ID `f"{ARCHIVE_DAILY_PREFIX}{dt.strftime('%Y%m%d-%H%M%S')}"`; if already in existing playlist IDs, append `-{seq:03d}`.
  - Format name: `f"Discover Daily ({dt.strftime('%d/%m')})"`; if any existing archive already has that exact name, use `f"Discover Daily ({dt.strftime('%d/%m %H:%M')})"`; if still colliding, append ` #{n}`.
  - Preserve `createdAt = ts_ms`, `songIds = [str(s) for s in old_song_ids]`, `isPinned = False`, `cover = old_entry.get("cover") or "bl"`, `description = old_entry.get("description") or "Lưu trữ từ Discover Daily"`.
- Append newly archived dict (if any) to the updated playlist list, then enforce retention via `_rotate_daily_archives(updated_playlists, daily_archive_keep)`:
  - Partition `archive_entries` (`id.startswith(ARCHIVE_DAILY_PREFIX)`) vs non-archive playlists.
  - Sort `archive_entries` newest-first by `(-int(e.get("createdAt") or 0), str(e.get("id") or ""))` (or explicit desc ID fallback: sort descending on `(createdAt, id)` -> keep first `max(0, int(daily_archive_keep))`).
  - Keep non-archive playlists (with active managed slots + user playlists) followed by kept archives sorted newest-first, so `referenced_ids = _collect_referenced_song_ids(raw)` automatically keeps songs in retained archives and GC-prunes songs from evicted ones!
- Forward `daily_archive_keep` through `graceful_restart_apply` into `write_managed_playlists`.

- [ ] **Step 4: Run `tests/test_mochy_io.py` to verify pass**

Run: `.\.venv\Scripts\pytest.exe tests/test_mochy_io.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/mochy_discover/mochy_io.py tests/test_mochy_io.py
git commit -m "feat: archive overwritten Discover Daily playlists with bounded retention"
```

---

### Task 4: Strict 3-Tier Human-Artist Verification Gate (`engine/human_verify.py`)

**Files:**
- Create: `src/mochy_discover/engine/human_verify.py`
- Test: `tests/test_human_verify.py`

**Interfaces:**
- Consumes:
  - `matcher.is_junk_track`, `matcher.strip_benign_editions`, `matcher.blended_similarity`, `matcher.track_artist_similarity`, `matcher.normalize_text`
  - `taste.TasteProfile`, `taste.normalize_artist_name`, `taste.detect_script_language`
  - `ranker._combined_blocked` (or local union `taste.hard_ban_artists | {normalize_artist_name(a) for a in cfg.blocked_artists}` — keep independent without importing private ranker helpers if simpler)
  - `DeezerClient.search_tracks`, `DeezerClient.search_artist`, `DeezerClient.artist_details`
  - `ITunesClient.search_songs`, `ITunesSearchResult`
- Produces in `src/mochy_discover/engine/human_verify.py`:
  - `VerificationReport(verified: list[RankedTrack], dropped_counts: dict[str, int], itunes_circuit_broken: bool, verified_unheard_count: int)` dataclass
  - `verify_ranked_tracks(ranked: list[RankedTrack], taste: TasteProfile, cfg: AppConfig, deezer: DeezerClient, itunes: ITunesClient, *, target_unheard_count: int, max_consecutive_itunes_errors: int = 3) -> VerificationReport`

- [ ] **Step 1: Write comprehensive failing tests in `tests/test_human_verify.py`**

Cover all spec scenarios & Review Focus edge cases:
1. `test_tier1_ai_keywords_and_exact_genre_artists_reject_even_with_legacy_config_and_allow_real_pt2_titles`:
   - `cfg = AppConfig(exclude_keywords=["sped up"])` (simulating legacy `config.toml`): rejects tracks whose title, album, or secondary/lead artist contains `"Suno"`, `"Udio"`, `"AI Cover"`, `"AI Generated"`, `"Nhạc AI"`, or whose artist name is verbatim `"V-Ballad"` / `"R&B Viet"` (exact genre artist).
   - Passes familiar tracks (`is_familiar=True`) as long as Tier 1 baseline is clean without hitting Deezer/iTunes.
   - Allows legitimate sequel track `"Ngủ Quên Pt. 2"` by real artist `"Wren Evans"` (`nb_fan=1216`, `nb_album=30`) on iTunes.
2. `test_tier2_blocks_ai_spam_farms_and_enforces_200_fan_floor_for_genre_suffixed_artists`:
   - Rejects `"Nguyên R&B - Đêm Giao Mùa"` (`nb_fan=0, nb_album=23` -> spam farm AND `" r&b"` suffix requiring `>= 200` fans even in `"standard"` mode!).
   - Rejects `"NDMT - Chiếc Lá Tình Yêu"` (`nb_fan=25, nb_album=138`) and `"Vic Viet Official - That Secret Made Us New"` (`nb_fan=11, nb_album=499`).
   - Rejects `"V-Ballad - Believe in Me"` even when mocked Deezer/iTunes returns fuzzy `"Olivia Rodrigo - Can't Catch Me Now"` (similarity mismatch rejected!).
   - Allows `"Phương Phương Thảo"` (`nb_fan=381, nb_album=61`) and `"HUSTLANG Robber"` (`nb_fan=149, nb_album=60`) with clean iTunes hits.
   - Rejects `"Lang"` homonym when `/search/artist` or `/artist/{id}` indicates spam ratio (`nb_fan=44, nb_album=112`), and verifies `search_artist` fallback ONLY accepts exact `normalize_artist_name` equality.
3. `test_positive_library_artist_exemption_and_strict_vs_standard_vs_off_modes`:
   - Positive library artist (`taste.artist_scores["saabirose"] = 4.0`, Deezer `nb_fan=28, nb_album=28`): passes in `"strict"` WHEN Deezer profile is non-farm AND iTunes matches; STILL rejected in `"strict"` if iTunes returns `"miss"` (YTM-only) or if Deezer profile is a spam farm!
   - `"standard"` mode: short-circuits Tier 3 (0 iTunes calls) when Deezer passes non-farm & `nb_fan >= min(10, min_artist_fans)`; rejects spam-farm immediately without falling back to iTunes; only falls back to iTunes on clean Deezer miss (`artist not found`) or `< relaxed_fans` non-farm!
   - `"off"` mode: runs baseline `is_junk_track` + blocked artists only, 0 Deezer/iTunes calls.
4. `test_itunes_storefront_fallback_circuit_breaker_and_stop_early_quota`:
   - Vietnamese track misses `"VN"` cleanly (`status="miss"`) -> queries `"US"`, succeeds (`"hit"`).
   - `"VN"` returns `status="error"` (`429`) -> does NOT query `"US"` fallback!
   - 3 consecutive uncached iTunes `status="error"` responses trip `itunes_circuit_broken=True`; 4th track with pre-cached iTunes `"hit"` uses `cache_only=True` and passes, while 5th uncached track fails closed without network calls!
   - `target_unheard_count=2` stops verifying excess unheard tracks after 2 unheard tracks pass (0 iTunes calls for unheard #3+), while still allowing later familiar tracks in `ranked` to pass Tier 1.

- [ ] **Step 2: Run `tests/test_human_verify.py` to verify failure**

Run: `.\.venv\Scripts\pytest.exe tests/test_human_verify.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.engine.human_verify'`).

- [ ] **Step 3: Implement `src/mochy_discover/engine/human_verify.py`**

Follow exact Tier 1 -> Tier 2 -> Tier 3 specification from Design Section 4.2:
- `BUILTIN_AI_KEYWORDS`, `EXACT_GENRE_ARTIST_NAMES`, `GENRE_SUFFIX_TOKENS`.
- Check all artist credits (`[a.name for a in song.artists]`), title, and album against `BUILTIN_AI_KEYWORDS` (using boundary regex matching matching `matcher._compile_keyword_pattern` style) plus `is_junk_track` across title AND AI/blocked check across artists.
- Track Deezer profile resolution helper:
  - Note: run `deezer.search_tracks(f"{lead_artist} {strip_benign_editions(song.title)}")` to find matching Deezer tracks where `blended_similarity(strip_benign_editions(song.title), strip_benign_editions(item["title"])) >= 0.80` AND `track_artist_similarity(lead_artist, [item_artist_name]) >= 0.85` (or lead/contributors list).
  - If matched track has `artist.id`, call `deezer.artist_details(int(artist_id))`; cache per `(artist_id)` / `(norm_artist)` in-run so multiple tracks by same artist skip duplicate RPCs!
  - If `search_tracks` didn't yield an artist ID, fallback to `deezer.search_artist(lead_artist)`: ONLY accept if `normalize_artist_name(found["name"]) == normalize_artist_name(lead_artist)`, then fetch `deezer.artist_details(found_id)` if `nb_fan`/`nb_album` missing or keep consistent details!
- Apply spam-farm rule `(nb_fan == 0 and nb_album >= 5) or (nb_album >= 40 and nb_album > max(20, nb_fan * 2))`, plus suspicious genre-suffix floor `max(cfg.min_artist_fans, 200)` if `norm_lead` ends with any `GENRE_SUFFIX_TOKENS`.
- Apply Tier 3 iTunes check (`blended_similarity >= 0.80` on cleaned title AND `track_artist_similarity >= 0.85` on `item["artistName"]`) with storefront order `("VN", "US")` when `detect_script_language([song.title], lead_artist) == "vi"` else `("US", "VN")`, ONLY querying secondary storefront when primary `status == "miss"`, tracking consecutive uncached errors (`consecutive_errors >= max_consecutive_itunes_errors` -> `circuit_broken = True` and subsequent checks pass `cache_only=True`).

- [ ] **Step 4: Run `tests/test_human_verify.py` to verify pass**

Run: `.\.venv\Scripts\pytest.exe tests/test_human_verify.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/mochy_discover/engine/human_verify.py tests/test_human_verify.py
git commit -m "feat: implement 3-tier strict human-artist verification engine"
```

---

### Task 5: Pipeline Wiring, Circuit-Breaker Abort Guard & Full Suite Verification

**Files:**
- Modify: `src/mochy_discover/engine/pipeline.py:18-35, 163-276, 565-620`
- Modify: `tests/test_pipeline_and_scheduler.py`
- Verify: All unit tests (`pytest -v -W error::RuntimeWarning`) + CLI smoke check

**Interfaces:**
- Consumes: `ITunesClient`, `verify_ranked_tracks`, `VerificationReport`, `write_managed_playlists(..., daily_archive_keep=...)`, `graceful_restart_apply(..., daily_archive_keep=...)`.
- Updates in `src/mochy_discover/engine/pipeline.py`:
  - `run_refresh` instantiates `ITunesClient(store)`, calls `verify_ranked_tracks(...)` after `rank_candidates`, logs report stats, aborts cleanly when `daily_count < MIN_DISCOVER_DAILY_TRACKS` OR (`verify_report.itunes_circuit_broken and daily_count < min_healthy`), and passes `daily_archive_keep=cfg.daily_archive_keep` when applying.
  - `run_smart_radio` instantiates `ITunesClient(store)`, calls `verify_ranked_tracks(...)` before `assemble_smart_radio`, and closes `itunes` in `finally`.

- [ ] **Step 1: Update stubs & write failing integration tests in `tests/test_pipeline_and_scheduler.py`**

In `tests/test_pipeline_and_scheduler.py`:
- Extend `_StubDeezerClient` with `search_tracks` & `artist_details` returning clean verified artist stats (`id=101, nb_fan=250, nb_album=8`), and add `_StubITunesClient` matching searched terms (`status="hit"` with matching `trackName`/`artistName` derived cleanly from `term` or configured fixtures) + monkeypatch `"mochy_discover.engine.pipeline.ITunesClient"` in existing `run_refresh` / `run_smart_radio` tests (and update `test_refresh_dry_run_and_only_if_due_today` check that `ITunesClient` is not instantiated when `only_if_due_today` skips).
- Add 3 new integration tests:
  1. `test_refresh_filters_ai_spam_tracks_and_archives_old_daily_on_apply`: seeds candidate pool containing both legitimate artists (`Artist Ok`, `nb_fan=200`) and AI spam (`Nguyên R&B`, `nb_fan=0, nb_album=23`; `V-Ballad`, missing on Deezer & iTunes); verifies `run_refresh` excludes all AI tracks, archives the pre-existing `mochy-discover-daily` (`olddaily000..004`) as unpinned `mochy-discover-archive-daily-*` in `Library.json` on apply, and preserves `Daily Mix` replace-in-place.
  2. `test_refresh_aborts_safely_when_itunes_circuit_breaker_cuts_daily_below_half_playlist_size`: `playlist_size=10`, only 5 tracks survive before 3 consecutive HTTP `429` (`status="error"`) trip circuit breaker (`5 < max(4, 10 // 2)` if `5 >= 4`? Wait: `10 // 2 = 5`, so set 4 surviving tracks `< 5`, or `playlist_size=25` -> `min_healthy=12` and 6 tracks survive `< 12`!): verify `res.applied is False`, `res.staged is False`, `Library.json` bytes untouched, prior staged playlists untouched, and `last_refresh_date` stays `None`.
  3. `test_smart_radio_filters_ai_candidates_via_human_verify`: `watch_next` returns mix of verified tracks and `"NDMT"` spam-farm / `"Suno"` AI track -> MCP `queue_add_batch` receives ONLY verified human tracks.

- [ ] **Step 2: Run targeted tests in `tests/test_pipeline_and_scheduler.py` to verify failure**

Run: `.\.venv\Scripts\pytest.exe tests/test_pipeline_and_scheduler.py -k "filters_ai or itunes_circuit_breaker" -v`
Expected: FAIL (`ITunesClient` / verification not wired yet).

- [ ] **Step 3: Wire `ITunesClient`, `verify_ranked_tracks`, circuit-breaker abort, and `daily_archive_keep` into `pipeline.py`**

In `src/mochy_discover/engine/pipeline.py`:
- Import `ITunesClient` and `verify_ranked_tracks`.
- Update `_apply_to_library` to pass `daily_archive_keep=cfg.daily_archive_keep` to `graceful_restart_apply` and `write_managed_playlists`.
- In `run_refresh`: create `itunes = ITunesClient(store)`, ensure `await _close_client(itunes)` in `finally`. After `ranked = rank_candidates(...)`, call:
  ```python
  target_unheard = max(0, int(cfg.playlist_size)) * (1 + max(0, int(cfg.max_daily_mixes))) + 25
  verify_report = await verify_ranked_tracks(
      ranked, taste, cfg, deezer, itunes, target_unheard_count=target_unheard
  )
  logger.info(
      "Human verification: kept=%d unheard=%d dropped=%s circuit_broken=%s",
      len(verify_report.verified),
      verify_report.verified_unheard_count,
      verify_report.dropped_counts,
      verify_report.itunes_circuit_broken,
  )
  playlists = assemble_daily_playlists(
      verify_report.verified, taste, library, cfg, now_ms, rng
  )
  ```
- Abort check right after `daily_count = _discover_daily_count(playlists)`:
  ```python
  min_healthy = (
      max(MIN_DISCOVER_DAILY_TRACKS, cfg.playlist_size // 2)
      if cfg.playlist_size >= MIN_DISCOVER_DAILY_TRACKS
      else MIN_DISCOVER_DAILY_TRACKS
  )
  if daily_count < MIN_DISCOVER_DAILY_TRACKS or (
      verify_report.itunes_circuit_broken and daily_count < min_healthy
  ):
      ... # abort safely without touching Library.json, staged_playlists, or last_refresh_date
  ```
- In `run_smart_radio`: create `itunes = ITunesClient(store)`, close in `finally`, call `verify_report = await verify_ranked_tracks(ranked, taste, cfg, deezer, itunes, target_unheard_count=count + 10)`, log drops/breaker cleanly, and pass `verify_report.verified` to `assemble_smart_radio(...)`.

- [ ] **Step 4: Run full test suite & non-mutating CLI verification**

Run:
- `.\.venv\Scripts\pytest.exe -v -W error::RuntimeWarning`
  Expected: ALL PASS with zero failures and zero skipped assertions introduced.
- Check global console script smoke (`mochy-discover --help` & `mochy-discover --data-dir "$env:TEMP\md_verify_cfg" config show` using throwaway temp dir) and clean up temp dir so live `Library.json` and `%LOCALAPPDATA%\mochy-discover` are untouched.

- [ ] **Step 5: Commit**

```bash
git add src/mochy_discover/engine/pipeline.py tests/test_pipeline_and_scheduler.py
git commit -m "feat: integrate strict human-artist filter and daily archive into pipeline"
```
