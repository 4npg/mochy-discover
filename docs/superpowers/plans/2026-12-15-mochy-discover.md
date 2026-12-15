# Mochy Discover Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `mochy-discover`, a standalone local Spotify-style music discovery engine, CLI, and lightweight ASCII TUI for Windows that generates daily fresh discovery playlists (`Discover Daily` + up to 3 clustered `Daily Mix`es) safely synced to Mochy Desktop (`Library.json` → Android via Mochy Link) plus live on-demand `Smart Radio` via Mochy's local MCP server.

**Architecture:** A modular Python 3.14 package (`src/mochy_discover`) reading live listening history (`songs`, `events`, `skips`) from `%APPDATA%\Mochy\Library.json`, enriching taste via two zero-key public APIs (Deezer Public API + unauthenticated YouTube Music InnerTube `WEB_REMIX`), running a 4-stage recommendation pipeline (Completion/Skip Taste Profile & Graph Clustering → 3-Layer Multi-Hop + Adjacent Genre Bridge Retrieval → Track Matching, Quality Filtering, Multi-Signal Scoring & Thompson Sampling Bandit → BPM-Sequenced Assembly), persisting 30-day novelty/bandit/cache/staging state in SQLite (`%LOCALAPPDATA%\mochy-discover\state.db`), writing atomically to `Library.json` only when Mochy Desktop's OS file lock is free, and pushing live queues over Mochy Desktop's local TCP JSON-line MCP endpoint.

**Tech Stack:** Python 3.14+, `httpx` (async HTTP), `sqlite3` (stdlib), `tomllib` (stdlib) + `tomli-w`, `rich` (ASCII/Unicode terminal rendering), `msvcrt` + `ctypes` (Windows key input & Win32 `LockFileEx`/`WM_CLOSE`/`QueryFullProcessImageNameW`), `pytest` + `pytest-asyncio` (dev).

**Spec:** `docs/superpowers/specs/2026-12-15-mochy-discover-design.md`

---

## Global Constraints

- **Target platform & runtime:** Windows (PowerShell 5.1 / Windows Terminal), Python 3.14+, project root `C:\Users\Admin\mochy-discover`, runtime data dir `%LOCALAPPDATA%\mochy-discover\` (override via `MOCHY_DISCOVER_HOME` or `--data-dir`).
- **External APIs (v1):** Strictly **Deezer Public API** (`https://api.deezer.com`, `<=4 req/s`) and **unauthenticated YouTube Music InnerTube** (`https://music.youtube.com/youtubei/v1/`, `WEB_REMIX`, concurrency `Semaphore(4)`). Zero paid API keys, zero Spotify API calls, zero MusicBrainz.
- **`Library.json` preservation & safety:** Never modify `events`, `journal`, `journalSeq`, `skips`, `settings`, `session`, `mirrored`, `shownMirrored`, `lyricsOffsets`, user-owned playlists, or unknown extra keys. Only manage fixed playlist IDs (`mochy-discover-daily`, `mochy-discover-mix-1..3`). Insert new `songs` entries strictly with `likedAt: null, lastPlayedAt: null, playCount: 0, listenedMs: 0`. Always rotate up to 10 backups before atomic `.tmp` → `os.replace`.
- **Mochy process lock & MCP constraints:** Detect running Mochy via Win32 `LockFileEx` on `instance.lock` (never `os.path.exists`). Never force-kill on Close-to-Tray unless `--force` is explicitly passed. Batch MCP `queue_add` to 5 `video_id`s per call (server max 10, rolling rate limit 30 tracks) and submit chunks in **reverse chunk order** when `position="next"`.
- **UI & Background constraints:** Pure CLI + lightweight ASCII TUI (`<30 MB` RAM, zero web server, zero long-running daemon). Scheduled execution strictly via Windows Task Scheduler (`MochyDiscoverDaily` at `AtLogOn+30s` & `07:30`; `MochyDiscoverApplyStaged` every 30 min exiting `<20ms` when idle).

## Review Focus

1. **Unknown fields & nullable `serde` fields in `Library.json`:** Newer Mochy Desktop versions may add top-level keys or omit optional fields (`events[].playTime`, `item.album`, `item.artists[].id`, `item.musicVideoType`); writing back must preserve all unknown keys verbatim and never crash or emit invalid `thumbnail: null`. *(Pinned in Task 2)*
2. **Persistent `instance.lock`, stale `instance.addr`, and Close-to-Tray trap:** `instance.lock` remains on disk after Mochy exits (must probe Win32 exclusive lock, not file existence), a stale `instance.addr` after a crash must not falsely block writes, and `WM_CLOSE` swallowed by Close-to-Tray must abort safely without force-killing unless `--force` is set. *(Pinned in Task 2)*
3. **MCP `position="next"` multi-chunk ordering, idle `now_playing`, and remote-steering `queue_clear`:** Multi-batch `position="next"` must send chunks in reverse order to preserve BPM sequencing; idle `now_playing` (`track.video_id == ""`) must fail gracefully with an actionable prompt; remote-steering errors from `queue_clear` must propagate cleanly. *(Pinned in Task 3)*
4. **Vietnamese diacritics & edition/junk filtering:** Latin-named Vietnamese artists (`Wren Evans`, `GREY D`) must be classified as Vietnamese from their song titles; matcher must accept benign `(Official Audio)` while rejecting `sped up`/`slowed`/`remix`/`live`/`cover`/non-ATV videos and deduplicating different `videoId`s of the same `(norm_title, primary_artist)`. *(Pinned in Tasks 5 & 6)*
5. **Cold-start library & single-provider outage resilience:** Libraries with `<10` artists must still produce `Discover Daily` + `Daily Mix 1`; Deezer quota code `4` or network outage must degrade gracefully to YTM-only (and vice versa) without crashing or wiping existing managed playlists if candidate yield is empty. *(Pinned in Tasks 4, 7 & 8)*

---

## File Structure

```text
C:\Users\Admin\mochy-discover/
├── pyproject.toml                         # Build config, dependencies, `mochy-discover` script entrypoint
├── .gitignore
├── src/mochy_discover/
│   ├── __init__.py                        # Package version
│   ├── models.py                          # Pure dataclasses matching Mochy JSON + pipeline domain models
│   ├── config.py                          # AppConfig, defaults, TOML load/save, bridge map, path helpers
│   ├── db.py                              # SQLite StateStore (6 tables: cache, matches, history, bandit, staged, injected)
│   ├── mochy_io.py                        # Library.json load/atomic write, LockFileEx probe, GC, WM_CLOSE restart
│   ├── mcp_client.py                      # Local TCP JSON-line MCP client (batched-5, reverse-chunk next)
│   ├── clients/
│   │   ├── __init__.py
│   │   ├── deezer.py                      # Async Deezer API client with rate limiter, code-4 backoff, TTL cache
│   │   └── innertube.py                   # Async YTM WEB_REMIX client + renderer parsers + Semaphore(4) + cache
│   ├── engine/
│   │   ├── __init__.py
│   │   ├── taste.py                       # Stage 1: Completion decay, Desktop+Android skips, graph clustering (K=2..3)
│   │   ├── matcher.py                     # Unicode NFKD track matching, junk/video filter, title+artist dedup
│   │   ├── bandit.py                      # Thompson Sampling Beta(α, β), 14d feedback evaluation, 0.95 weekly decay
│   │   ├── retrieval.py                   # Stage 2: 3-layer retrieval (60% 2-hop, 30% bridges, 10% fresh <=180d)
│   │   ├── ranker.py                      # Stage 3+4: Multi-signal scorer, reason builder, playlist & radio sequencer
│   │   └── pipeline.py                    # End-to-end orchestrator: refresh, apply_staged, smart_radio
│   ├── scheduler.py                       # Windows Task Scheduler install/remove/status (2 tasks, pythonw.exe)
│   ├── cli.py                             # CLI subcommands: ui, refresh, apply, radio, play, explain, status, config, schedule
│   └── tui.py                             # Lightweight interactive ASCII/Unicode TUI (Rich + msvcrt, 4 views, 80x24)
└── tests/
    ├── conftest.py                        # Shared sample Library.json & temp data-dir fixtures
    ├── test_config_and_db.py
    ├── test_mochy_io.py
    ├── test_mcp_client.py
    ├── test_clients.py
    ├── test_taste_and_clustering.py
    ├── test_matcher_and_bandit.py
    ├── test_retrieval_and_ranker.py
    ├── test_pipeline_and_scheduler.py
    └── test_cli_and_tui.py
```

---

### Task 1: Project Scaffolding, Data Models, Config & SQLite StateStore

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/mochy_discover/__init__.py`, `src/mochy_discover/models.py`, `src/mochy_discover/config.py`, `src/mochy_discover/db.py`
- Test: `tests/conftest.py`, `tests/test_config_and_db.py`

**Interfaces:**
- Consumes: None (foundation layer).
- Produces:
  - `models.py`: `ArtistRef(name, id)`, `AlbumRef(name, id)`, `SongItem(id, title, artists, album, duration, thumbnail, explicit, music_video_type, source=None)` with `.to_mochy_dict()` / `.from_mochy_dict()`, `LibrarySong`, `PlayEvent`, `SkipEvent`, `LocalPlaylist`, `CandidateTrack(source, layer, arm_id, seed_label, title, artist, artists, album, duration_secs, video_id, song_item, deezer_track_id, deezer_rank, bpm, release_year, release_date, cluster_id)`, `RankedTrack(song, score, arm_id, layer, cluster_id, reason, bpm, is_familiar=False)`, `TasteCluster(id, name, language, primary_genre, bridge_genres, weight, artist_names, artist_ids, top_song_ids)`, `ManagedPlaylist(id, name, description, cover, tracks, generated_at_ms)`.
  - `config.py`: `MANAGED_PLAYLIST_IDS = ("mochy-discover-daily", "mochy-discover-mix-1", "mochy-discover-mix-2", "mochy-discover-mix-3")`, `DEFAULT_BRIDGE_GENRES: dict[str, list[str]]`, `AppConfig`, `resolve_data_dir(override: Path | None = None) -> Path`, `load_config(data_dir: Path) -> AppConfig`, `save_config(data_dir: Path, cfg: AppConfig) -> Path`.
  - `db.py`: `StateStore(db_path: Path)` with methods `get_cache(key, now_ms)`, `set_cache(key, payload, ttl_secs, now_ms)`, `get_track_match(source_key, now_ms)`, `set_track_match(source_key, video_id, song, confidence, now_ms)`, `record_recommendations(playlist_id, tracks, now_ms)`, `recent_recommended_ids(window_days, now_ms) -> set[str]`, `unevaluated_recommendations(window_days, now_ms) -> list[dict]`, `mark_recommendation_evaluated(row_id, outcome, now_ms)`, `get_arm(arm_id) -> tuple[float, float]`, `update_arm(arm_id, alpha, beta, now_ms)`, `all_arms() -> list[dict]`, `decay_arms_if_due(now_ms)`, `save_staged_playlists(playlists, now_ms)`, `load_staged_playlists() -> list[ManagedPlaylist]`, `has_pending_staged() -> bool`, `mark_staged_applied(now_ms)`, `record_injected_songs(video_ids, now_ms)`, `all_injected_song_ids() -> set[str]`, `remove_injected_songs(video_ids)`, `last_refresh_date() -> str | None`, `set_last_refresh_date(date_str: str) -> None`.

- [ ] **Step 1: Initialize git repo, `pyproject.toml`, `.gitignore`, and install editable package**
  - Run `git init` in `C:\Users\Admin\mochy-discover` (preserving existing `docs/`).
  - Create `pyproject.toml` requiring `python >= 3.12`, dependencies `["httpx>=0.27", "rich>=13.7", "tomli-w>=1.0"]`, optional dev `["pytest>=8.0", "pytest-asyncio>=0.24"]`, `[project.scripts]` `mochy-discover = "mochy_discover.cli:main"`, src-layout via `setuptools`.
  - Create `.gitignore` ignoring `.venv/`, `__pycache__/`, `*.egg-info/`, `.pytest_cache/`, `*.db`.
  - Create local `.venv` with `python -m venv .venv` and install `.\.venv\Scripts\pip install -e ".[dev]"`.

- [ ] **Step 2: Write failing tests in `tests/conftest.py` and `tests/test_config_and_db.py`**

```python
def test_config_roundtrip_and_default_bridges(tmp_path):
    cfg = load_config(tmp_path)
    assert cfg.playlist_size == 25
    assert cfg.max_daily_mixes == 3
    assert cfg.novelty_window_days == 30
    assert "v-ballad" in cfg.bridge_genres["v-pop"]
    cfg.blocked_artists.append("Spam Artist")
    save_config(tmp_path, cfg)
    reloaded = load_config(tmp_path)
    assert reloaded.blocked_artists == ["Spam Artist"]

def test_song_item_mochy_dict_nullable_and_required_fields():
    s = SongItem(id="abcdefghijk", title="Test", artists=[ArtistRef("A", None)], album=None, duration=None, thumbnail="", explicit=False, music_video_type=None)
    d = s.to_mochy_dict()
    assert d["thumbnail"] == ""
    assert d["album"] is None
    assert "source" not in d
    assert SongItem.from_mochy_dict(d) == s

def test_state_store_cache_novelty_staged_and_injected(tmp_path):
    store = StateStore(tmp_path / "state.db")
    now = 1_797_300_000_000
    store.set_cache("k1", {"a": 1}, ttl_secs=60, now_ms=now)
    assert store.get_cache("k1", now_ms=now + 30_000) == {"a": 1}
    assert store.get_cache("k1", now_ms=now + 61_000) is None
    store.record_injected_songs(["vid11111111"], now_ms=now)
    assert store.all_injected_song_ids() == {"vid11111111"}
    store.remove_injected_songs(["vid11111111"])
    assert store.all_injected_song_ids() == set()
```

- [ ] **Step 3: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_config_and_db.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.models'`).

- [ ] **Step 4: Implement `src/mochy_discover/__init__.py`, `models.py`, `config.py`, `db.py`**
  - `models.py`: Dataclasses matching Mochy's `camelCase` JSON contract (`to_mochy_dict` omits `source` when `None`, forces `thumbnail` to `str`, defaults `explicit=False`).
  - `config.py`: `AppConfig` with exact spec defaults (`playlist_size=25`, `max_daily_mixes=3`, `mix_novelty_ratio=0.70`, `novelty_window_days=30`, `layer_weights={"same_eco": 0.60, "bridge": 0.30, "fresh": 0.10}`, `DEFAULT_BRIDGE_GENRES` covering `v-pop`, `rap viet`, `c-pop`, `k-pop`, `intl`, default `exclude_keywords` matching Section 5.3.2); auto-resolves `%APPDATA%\Mochy\Library.json` and `%LOCALAPPDATA%\mochy-discover`.
  - `db.py`: SQLite schema creating all 6 tables (`api_cache`, `track_matches`, `recommended_history`, `bandit_arms`, `staged_playlists`, `injected_songs`) plus `meta` table (for last bandit decay timestamp and last refresh local date), with WAL mode enabled.

- [ ] **Step 5: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_config_and_db.py -v`
  - Expected: All tests PASS.

- [ ] **Step 6: Commit**
  - Run: `git add pyproject.toml .gitignore src/mochy_discover/__init__.py src/mochy_discover/models.py src/mochy_discover/config.py src/mochy_discover/db.py tests/conftest.py tests/test_config_and_db.py docs/ && git commit -m "feat: scaffold project with models, config, and SQLite StateStore"`

---

### Task 2: Safe `Library.json` I/O, OS Lock Probe, Reference-Safe GC & Graceful Restart

**Files:**
- Create: `src/mochy_discover/mochy_io.py`
- Test: `tests/test_mochy_io.py`

**Interfaces:**
- Consumes: `models.py` (`SongItem`, `LibrarySong`, `PlayEvent`, `SkipEvent`, `LocalPlaylist`, `ManagedPlaylist`), `config.py` (`MANAGED_PLAYLIST_IDS`), `db.py` (`StateStore`).
- Produces:
  - `MochyStatus(running: bool, pid: int | None, exe_path: Path | None, lock_held: bool)`
  - `LibraryData(raw: dict, songs: dict[str, LibrarySong], events: list[PlayEvent], skips: list[SkipEvent], playlists: list[LocalPlaylist])`
  - `probe_mochy_status(mochy_dir: Path, saved_exe: Path | None = None) -> MochyStatus`
  - `load_library(library_path: Path) -> LibraryData`
  - `write_managed_playlists(library_path: Path, backup_dir: Path, store: StateStore, playlists: list[ManagedPlaylist], max_backups: int = 10) -> dict[str, int]` (returns counts: `written_playlists`, `added_songs`, `pruned_songs`, `removed_playlists`)
  - `graceful_restart_apply(mochy_dir: Path, library_path: Path, backup_dir: Path, store: StateStore, playlists: list[ManagedPlaylist], saved_exe: Path | None, force: bool = False, wait_secs: float = 4.0) -> tuple[bool, str]`

- [ ] **Step 1: Write failing tests in `tests/test_mochy_io.py`**
  - Cover all Review Focus #1 and #2 conditions:

```python
def test_write_preserves_unknown_keys_and_user_playlists_and_runs_gc(tmp_path):
    # Library with unknown top-level key "futureField", user playlist "user-pl-1",
    # previously injected unplayed orphan "orphan11111" (should be pruned),
    # previously injected played song "played11111" (playCount=1 -> must NOT be pruned),
    # and a song referenced in session.queue "queued11111" (must NOT be pruned).
    # Also include events missing playTime and song with album=None & artist.id=None.
    ...
    stats = write_managed_playlists(lib_path, backup_dir, store, [daily_pl, mix1_pl])
    raw_after = json.loads(lib_path.read_text(encoding="utf-8"))
    assert raw_after["futureField"] == {"v": 9}
    assert any(p["id"] == "user-pl-1" for p in raw_after["playlists"])
    assert "mochy-discover-mix-3" not in [p["id"] for p in raw_after["playlists"]]
    assert "orphan11111" not in raw_after["songs"]
    assert "played11111" in raw_after["songs"]
    assert "queued11111" in raw_after["songs"]
    assert raw_after["songs"]["newvid11111"]["playCount"] == 0
    assert raw_after["songs"]["newvid11111"]["likedAt"] is None
    assert len(list(backup_dir.glob("Library-*.json"))) == 1

def test_lock_probe_does_not_false_positive_on_unlocked_existing_lockfile(tmp_path):
    (tmp_path / "instance.lock").write_bytes(b"")
    (tmp_path / "instance.addr").write_text("9999\nstale\n999999\n")  # stale crashed addr
    status = probe_mochy_status(tmp_path)
    assert status.lock_held is False
    assert status.running is False

def test_lock_probe_detects_active_win32_exclusive_lock(tmp_path):
    lock_file = tmp_path / "instance.lock"
    # Hold Win32 LockFileEx exclusive lock from a handle in test, verify probe_mochy_status returns lock_held=True
    ...

def test_graceful_restart_refuses_force_kill_when_close_to_tray_holds_lock(tmp_path, monkeypatch):
    # Mock probe_mochy_status always locked after WM_CLOSE; verify graceful_restart_apply(..., force=False)
    # returns (False, msg) mentioning Close-to-Tray without terminating process or modifying Library.json.
    ...
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_mochy_io.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.mochy_io'`).

- [ ] **Step 3: Implement `src/mochy_discover/mochy_io.py`**
  - Win32 lock probe via `ctypes` `kernel32.CreateFileW` + `LockFileEx(LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY)` + `UnlockFileEx` (with safe fallback on non-Windows for portability); read PID from line 3 of `instance.addr` and resolve executable via `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `QueryFullProcessImageNameW`.
  - `write_managed_playlists`: copy backup (rotate keeping newest `max_backups=10`), deep-preserve `raw`, replace managed IDs in `raw["playlists"]` (removing retired `mochy-discover-mix-*` IDs when cluster count shrinks), insert missing `songs` with zeroed stats, run reference-safe GC across `playlists`, `mirrored`, `events`, `journal`, and `session.queue`, validate JSON round-trip, write `.tmp` → `os.replace`.
  - `graceful_restart_apply`: post `WM_CLOSE` to top-level windows belonging to Mochy's PID via `user32.EnumWindows` + `PostMessageW`, poll `probe_mochy_status` up to `wait_secs`; if still locked and `not force`, return `(False, clear Vietnamese Close-to-Tray message)`; if `force`, terminate PID and wait for lock release; re-read fresh `Library.json`, call `write_managed_playlists`, relaunch `exe_path` detached via `subprocess.Popen(..., creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)`.

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_mochy_io.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/mochy_io.py tests/test_mochy_io.py && git commit -m "feat: add safe Library.json I/O, Win32 lock probe, GC, and graceful restart"`

---

### Task 3: Mochy MCP Local TCP Client

**Files:**
- Create: `src/mochy_discover/mcp_client.py`
- Test: `tests/test_mcp_client.py`

**Interfaces:**
- Consumes: None (reads `%LOCALAPPDATA%\mochy\mcp-endpoint.json`).
- Produces:
  - `McpError(Exception)`, `McpUnavailableError(McpError)`
  - `McpEndpoint(host: str, port: int, token: str, pid: int)`
  - `MochyMcpClient(endpoint_path: Path | None = None, timeout_secs: float = 30.0)`:
    - `is_available() -> bool`
    - `call(name: str, arguments: dict | None = None) -> dict`
    - `now_playing() -> dict`
    - `queue_list(offset: int = 0, limit: int = 50) -> dict`
    - `queue_add_batch(video_ids: list[str], position: Literal["next", "end"] = "next", batch_size: int = 5) -> list[dict]`
    - `play_tracks(video_ids: list[str], replace: bool = False) -> dict`

- [ ] **Step 1: Write failing tests in `tests/test_mcp_client.py`**
  - Spin up a lightweight local `asyncio` / `socketserver` TCP mock mirroring `serve_ipc_conn` (token validation, newline JSON, recording received calls).
  - Pin all Review Focus #3 behaviors:

```python
def test_queue_add_next_submits_batches_of_5_in_reverse_chunk_order(mock_mcp_server):
    ids = [f"vid000000{i:02d}" for i in range(1, 13)]  # 12 tracks -> chunks [1..5], [6..10], [11..12]
    client.queue_add_batch(ids, position="next")
    calls = [c["arguments"]["video_ids"] for c in mock_mcp_server.calls]
    assert calls == [ids[10:12], ids[5:10], ids[0:5]]

def test_play_tracks_replace_calls_play_now_then_queue_clear_then_end_batches(mock_mcp_server):
    ids = [f"vid000000{i:02d}" for i in range(1, 8)]
    client.play_tracks(ids, replace=True)
    assert [c["name"] for c in mock_mcp_server.calls] == ["play_now", "queue_clear", "queue_add", "queue_add"]
    assert mock_mcp_server.calls[1]["arguments"] == {"confirm": True}
    assert mock_mcp_server.calls[2]["arguments"] == {"video_ids": ids[1:6], "position": "end"}
    assert mock_mcp_server.calls[3]["arguments"] == {"video_ids": ids[6:7], "position": "end"}

def test_remote_phone_queue_clear_error_raises_clear_mcp_error(mock_mcp_server):
    mock_mcp_server.fail_tool("queue_clear", "cannot clear a remote phone queue")
    with pytest.raises(McpError, match="cannot clear a remote phone queue"):
        client.play_tracks(["vid00000001", "vid00000002"], replace=True)

def test_missing_endpoint_file_raises_mcp_unavailable(tmp_path):
    client = MochyMcpClient(endpoint_path=tmp_path / "missing.json")
    assert client.is_available() is False
    with pytest.raises(McpUnavailableError):
        client.now_playing()
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_mcp_client.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.mcp_client'`).

- [ ] **Step 3: Implement `src/mochy_discover/mcp_client.py`**
  - Reads `mcp-endpoint.json`, validates `host`/`port`/`token`, opens one TCP socket per request, sends `json.dumps({"name": name, "arguments": arguments or {}, "token": ep.token}) + "\n"`, reads response line, raises `McpError` on `error` field.
  - Enforces `batch_size = min(batch_size, 10)` (default `5`), reverses chunks when `position == "next"`, preserves forward chunks when `position == "end"`, validates 11-char `[A-Za-z0-9_-]{11}` video IDs before sending.

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_mcp_client.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/mcp_client.py tests/test_mcp_client.py && git commit -m "feat: add Mochy local TCP MCP client with reverse-chunk batching"`

---

### Task 4: Deezer Public API & YouTube Music InnerTube Clients

**Files:**
- Create: `src/mochy_discover/clients/__init__.py`, `src/mochy_discover/clients/deezer.py`, `src/mochy_discover/clients/innertube.py`
- Test: `tests/test_clients.py`

**Interfaces:**
- Consumes: `models.py` (`SongItem`, `ArtistRef`, `AlbumRef`), `db.py` (`StateStore`).
- Produces:
  - `deezer.py`: `DeezerClient(store: StateStore, http: httpx.AsyncClient | None = None, rps: float = 4.0)` with async methods:
    - `search_artist(name: str) -> dict | None` (TTL 14d)
    - `artist_related(artist_id: int, limit: int = 15) -> list[dict]` (TTL 14d)
    - `artist_radio(artist_id: int, limit: int = 25) -> list[dict]` (TTL 3d)
    - `artist_top(artist_id: int, limit: int = 15) -> list[dict]` (TTL 14d)
    - `artist_albums(artist_id: int, limit: int = 10) -> list[dict]` (TTL 3d)
    - `album_details(album_id: int) -> dict | None` (TTL 30d — returns `genre_id`, `genres`, `release_date`, `tracks`)
    - `track_details(track_id: int) -> dict | None` (TTL 30d — returns `bpm`, `rank`, `release_date`, `duration`, `explicit_lyrics`)
  - `innertube.py`: `InnerTubeClient(store: StateStore, http: httpx.AsyncClient | None = None, max_concurrency: int = 4)` using `WEB_REMIX` (`clientVersion="1.20260707.12.00"`, `X-YouTube-Client-Name="67"`, `Origin="https://music.youtube.com"`):
    - `search_songs(query: str, limit: int = 10) -> list[SongItem]` (params `"EgWKAQIIAWoKEAkQBRAKEAMQBA=="`, TTL 30d for exact match queries, 3d for genre queries)
    - `search_playlists(query: str, limit: int = 5) -> list[dict]` (params `"EgeKAQQoAEABagoQAxAEEAoQCRAF"`, TTL 3d)
    - `playlist_songs(playlist_id: str, limit: int = 30) -> list[SongItem]` (TTL 3d)
    - `watch_next(video_id: str) -> tuple[list[SongItem], str | None]` (returns `(radio_songs, related_browse_id)`, TTL 3d)
    - `related_songs(related_browse_id: str) -> list[SongItem]` (TTL 3d)
    - `artist_page(channel_id: str) -> dict` (returns `{"name": str, "songs": list[SongItem], "albums": list[dict], "similar_artists": list[ArtistRef]}`, TTL 7d)

- [ ] **Step 1: Write failing tests in `tests/test_clients.py`**
  - Use `httpx.MockTransport` for deterministic zero-network unit tests.
  - Pin Review Focus #5 (Deezer quota error code `4` backoff & graceful empty fallback on failure) + InnerTube `musicResponsiveListItemRenderer` / `musicTwoRowItemRenderer` parsing:

```python
@pytest.mark.asyncio
async def test_deezer_retries_on_quota_code_4_and_caches_result(tmp_path):
    # First response returns {"error": {"type": "Exception", "code": 4, "message": "Quota limit exceeded"}}
    # Second response returns {"data": [{"id": 77668902, "name": "Wren Evans"}]}
    # Third call hits SQLite cache without invoking transport again.
    ...
    assert artist["id"] == 77668902
    assert call_count == 2

@pytest.mark.asyncio
async def test_deezer_returns_none_gracefully_after_exhausted_retries(tmp_path):
    # Transport raises httpx.ConnectError -> returns None / [] instead of crashing pipeline
    ...

@pytest.mark.asyncio
async def test_innertube_parses_search_songs_next_related_and_artist_similar(tmp_path):
    # Realistic minimal WEB_REMIX JSON fixtures for search, next (RDAMVM + related browseId), and artist browse ("Fans might also like" + albums)
    ...
    assert songs[0].id == "XsdoVvSMzD0"
    assert songs[0].music_video_type == "MUSIC_VIDEO_TYPE_ATV"
    assert related_id == "MPTRt_abc123"
    assert artist_info["similar_artists"][0].id == "UCsimilar123"
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_clients.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.clients'`).

- [ ] **Step 3: Implement `src/mochy_discover/clients/deezer.py` and `innertube.py`**
  - `deezer.py`: Token-bucket / interval async rate limiter (`1 / rps`), retries up to 2 times with exponential backoff on HTTP 429/5xx or JSON `error.code == 4`, caches successful payloads in `StateStore`, catches network errors cleanly returning `None`/`[]`.
  - `innertube.py`: `asyncio.Semaphore(max_concurrency)` gating POST requests to `https://music.youtube.com/youtubei/v1/{endpoint}?prettyPrint=false`, attaches `WEB_REMIX` context & headers, extracts `SongItem` from `musicResponsiveListItemRenderer` / `playlistPanelVideoRenderer` (preserving `musicVideoType`, `artists[{name, id}]`, `album{name, id}`, `duration` parsed from `mm:ss`, highest-res thumbnail), extracts similar artists from artist carousel shelves whose items carry `UC...` browseIds, and extracts albums/singles with release year.

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_clients.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/clients tests/test_clients.py && git commit -m "feat: add async Deezer and YouTube Music InnerTube clients with SQLite caching"`

---

### Task 5: Stage 1 — Taste Profile, Android/Desktop Skip Inference & Taste Clustering

**Files:**
- Create: `src/mochy_discover/engine/__init__.py`, `src/mochy_discover/engine/taste.py`
- Test: `tests/test_taste_and_clustering.py`

**Interfaces:**
- Consumes: `models.py`, `mochy_io.py` (`LibraryData`), `config.py` (`AppConfig`), `clients/deezer.py` (`DeezerClient`), `clients/innertube.py` (`InnerTubeClient`).
- Produces:
  - `TasteProfile(song_scores: dict[str, float], artist_scores: dict[str, float], artist_penalties: dict[str, float], heard_song_ids: set[str], hard_skip_song_ids: set[str], hard_ban_artists: set[str], clusters: list[TasteCluster], top_artist_names: set[str])`
  - `detect_script_language(titles: list[str], artist_name: str) -> str` (returns `"vi" | "zh" | "ko" | "en"`)
  - `infer_all_skips(library: LibraryData, now_ms: int, window_days: int = 30) -> tuple[set[str], dict[str, int]]` (combines Desktop `skips` + Android/Desktop short `events` where `0 < playTime < 30_000` and `playTime < duration*500` and `duration >= 40`)
  - `build_taste_profile(library: LibraryData, cfg: AppConfig, deezer: DeezerClient, innertube: InnerTubeClient, now_ms: int) -> TasteProfile` (async)

- [ ] **Step 1: Write failing tests in `tests/test_taste_and_clustering.py`**
  - Pin Review Focus #4 (Latin-named Vietnamese artist script detection via titles) & #5 (cold-start `<10` artists) plus exact Spec Section 5.1 math:

```python
def test_completion_weight_and_android_inferred_skip():
    # Song A played 90% today scores higher than Song B played 20% today (1.2 vs 0.25)
    # Event from Android with playTime=12000ms on a 200s track is inferred as a skip
    # Event on a 35s intro track (<40s) is NOT inferred as a skip
    # Artist with 4 skips and 0 completed plays -> hard banned; artist with 2 skips and 4 completed plays -> soft penalty only
    ...

def test_latin_named_vietnamese_artist_detected_from_song_titles():
    assert detect_script_language(["Tình Yêu Vĩ Mô", "Cơn Đau"], "Wren Evans") == "vi"
    assert detect_script_language(["从前怕", "示弱"], "Du Xuanda") == "zh"
    assert detect_script_language(["봄날"], "BTS") == "ko"
    assert detect_script_language(["Fly Me to the Moon"], "Joytastic Sarah") == "en"

@pytest.mark.asyncio
async def test_graph_clustering_separates_vpop_rap_and_cpop_deterministically(tmp_path):
    # Synthetic library with V-Pop artists, Rap Viet artists, and C-Pop artists + co-play sessions + mock Deezer related & album genre_id
    # Assert 2..3 distinct clusters, deterministic across repeated calls, mapped to correct bridge_genres keys
    ...

@pytest.mark.asyncio
async def test_cold_start_library_with_3_artists_falls_back_to_single_cluster(tmp_path):
    # Library with only 3 artists still returns valid TasteProfile with 1 cluster
    ...
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_taste_and_clustering.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.engine'`).

- [ ] **Step 3: Implement `src/mochy_discover/engine/taste.py`**
  - Implements exact Section 5.1 completion curve (`<0.15 → 0.0`, `0.15..0.35 → 0.25`, `0.35..0.75 → linear 0.25..1.0`, `>=0.75 → 1.20`), `exp(-age_days / 21.0)` over 90d (+ `0.15` long-tail floor for `90..365d` if `playCount >= 5`), recency-decayed likes `max(0.6, 1.5 * exp(-like_age_days / 120.0))`, Desktop+Android skip inference, soft penalty `max(0.15, 1.0 - 0.30 * net_skips)` / hard ban (`skips >= 4 and completed == 0`).
  - Fetches Deezer `artist_related` + representative `album_details.genre_id` (mapped via Deezer's standard coarse genre IDs: `132=Pop`, `116=Rap/Hip Hop`, `165=R&B`, `85=Alternative`, `129=Jazz`, `16=Asian`, etc.) and YTM `artist_page.similar_artists` for up to top 40 artists; builds weighted undirected graph (`+3.0` related, `+1.0` co-played `<=30min` capped at `+3.0`, `+1.5` same lang+genre); runs deterministic seeded label propagation; merges clusters `<3` artists or `<10%` weight; caps at `cfg.max_daily_mixes`; maps each cluster to its `bridge_genres` key (`v-pop`, `rap viet`, `c-pop`, `k-pop`, `intl`).

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_taste_and_clustering.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/engine/__init__.py src/mochy_discover/engine/taste.py tests/test_taste_and_clustering.py && git commit -m "feat: implement Stage 1 taste profile, Android skip inference, and graph clustering"`

---

### Task 6: Track Matcher, Quality Filter & Thompson Sampling Bandit

**Files:**
- Create: `src/mochy_discover/engine/matcher.py`, `src/mochy_discover/engine/bandit.py`
- Test: `tests/test_matcher_and_bandit.py`

**Interfaces:**
- Consumes: `models.py`, `config.py` (`AppConfig`), `db.py` (`StateStore`), `clients/innertube.py` (`InnerTubeClient`), `mochy_io.py` (`LibraryData`).
- Produces:
  - `matcher.py`:
    - `normalize_text(s: str, strip_diacritics: bool = False) -> str`
    - `canonical_track_key(title: str, primary_artist: str) -> str`
    - `is_junk_track(title: str, music_video_type: str | None, exclude_keywords: list[str], seed_title: str | None = None) -> bool`
    - `score_match(query_title: str, query_artist: str, query_duration: int | None, candidate: SongItem) -> float`
    - `resolve_to_ytm(candidate: CandidateTrack, innertube: InnerTubeClient, store: StateStore, cfg: AppConfig, now_ms: int) -> SongItem | None` (async, requires `score >= 0.72` and duration diff `<=5s` or `<=8s` if missing)
  - `bandit.py`:
    - `evaluate_feedback(library: LibraryData, store: StateStore, now_ms: int) -> dict[str, int]` (idempotent 14d evaluation: completed `>=60%` or `>=90s` → `α += 1.0`, liked → `α += 1.5`, Desktop/Android skip `<30s` → `β += 1.0`; weekly decay `2 + (x - 2) * 0.95`)
    - `sample_arm(store: StateStore, arm_id: str, rng: random.Random) -> float` (draws `Beta(α, β)`, default prior `2.0, 2.0`)

- [ ] **Step 1: Write failing tests in `tests/test_matcher_and_bandit.py`**
  - Pin Review Focus #4 (benign `(Official Audio)` accepted, junk editions rejected, same track different `videoId` dedup key) + Bandit feedback idempotency:

```python
def test_junk_filter_accepts_official_audio_and_rejects_sped_up_remix_live_and_ugc():
    kw = AppConfig().exclude_keywords
    assert is_junk_track("Đôi Mình (Official Audio)", "MUSIC_VIDEO_TYPE_ATV", kw) is False
    assert is_junk_track("Đôi Mình (Sped Up)", "MUSIC_VIDEO_TYPE_ATV", kw) is True
    assert is_junk_track("Đôi Mình (Live at Show)", "MUSIC_VIDEO_TYPE_ATV", kw) is True
    assert is_junk_track("Đôi Mình", "MUSIC_VIDEO_TYPE_UGC", kw) is True
    # Allowed only if seed itself was a remix
    assert is_junk_track("Song (Remix)", "MUSIC_VIDEO_TYPE_ATV", kw, seed_title="Seed (Remix)") is False

def test_canonical_track_key_matches_accented_and_edition_cleaned_variants():
    assert canonical_track_key("Nến Và Hoa (Official Audio)", "Rhymastic") == canonical_track_key("Nến và Hoa", "rhymastic")

def test_score_match_enforces_duration_tolerance_and_threshold():
    good = SongItem(id="12345678901", title="Đôi Mình", artists=[ArtistRef("Chuột Sấm Sét", None)], album=None, duration=212, thumbnail="", explicit=False, music_video_type="MUSIC_VIDEO_TYPE_ATV")
    wrong_dur = SongItem(id="12345678902", title="Đôi Mình", artists=[ArtistRef("Chuột Sấm Sét", None)], album=None, duration=260, thumbnail="", explicit=False, music_video_type="MUSIC_VIDEO_TYPE_ATV")
    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, good) >= 0.72
    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, wrong_dur) < 0.72

def test_bandit_feedback_updates_arms_once_and_handles_likes_completes_and_android_skips(tmp_path):
    # Record 3 recommendations in StateStore; simulate 1 liked, 1 completed (>=90s), 1 Android short playTime skip (<30s)
    # Call evaluate_feedback twice -> second call must be a no-op (evaluated_at prevents double counting)
    ...
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_matcher_and_bandit.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.engine.matcher'`).

- [ ] **Step 3: Implement `src/mochy_discover/engine/matcher.py` and `bandit.py`**
  - `matcher.py`: NFKD cleanup stripping benign parentheticals (`official audio`, `official music video`, `audio`, `remastered`), token F1 + `difflib.SequenceMatcher` blend on title & lead artist, strict `±5s` duration guard, caches resolved matches in `StateStore.track_matches` (30d TTL).
  - `bandit.py`: Evaluates unevaluated `recommended_history` rows within 14 days against `LibraryData` (`songs.likedAt`, `events` completion `>=60%` or `>=90s`, Desktop `skips`, Android short `events` skip); applies weekly `0.95` decay toward prior `(2.0, 2.0)`.

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_matcher_and_bandit.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/engine/matcher.py src/mochy_discover/engine/bandit.py tests/test_matcher_and_bandit.py && git commit -m "feat: add track matcher, quality filter, and Thompson Sampling bandit"`

---

### Task 7: Stage 2–4 — 3-Layer Retrieval, Multi-Signal Ranking & Playlist/Radio Assembly

**Files:**
- Create: `src/mochy_discover/engine/retrieval.py`, `src/mochy_discover/engine/ranker.py`
- Test: `tests/test_retrieval_and_ranker.py`

**Interfaces:**
- Consumes: `models.py`, `config.py` (`AppConfig`), `db.py` (`StateStore`), `clients/deezer.py`, `clients/innertube.py`, `engine/taste.py` (`TasteProfile`), `engine/matcher.py`, `engine/bandit.py`.
- Produces:
  - `retrieval.py`:
    - `weighted_sample(items: list[tuple[T, float]], k: int, rng: random.Random) -> list[T]` (Efraimidis–Spirakis)
    - `retrieve_candidates(taste: TasteProfile, library: LibraryData, cfg: AppConfig, deezer: DeezerClient, innertube: InnerTubeClient, store: StateStore, now_ms: int, rng: random.Random) -> list[CandidateTrack]` (async: Layer A 60% 2-hop Deezer+YTM, Layer B 30% Adjacent Genre Bridges selected via Bandit, Layer C 10% Fresh Releases `<=180d`)
    - `retrieve_radio_candidates(seed_song: SongItem, taste: TasteProfile, cfg: AppConfig, deezer: DeezerClient, innertube: InnerTubeClient, store: StateStore, now_ms: int) -> list[CandidateTrack]` (async)
  - `ranker.py`:
    - `rank_candidates(candidates: list[CandidateTrack], taste: TasteProfile, store: StateStore, cfg: AppConfig, now_ms: int, rng: random.Random) -> list[RankedTrack]` (exact formula `0.30*Consensus + 0.25*SeedAffinity + 0.15*PopSweetSpot + 0.10*Freshness + 0.20*BanditSample - Penalties`, deduplicating by `video_id` AND `canonical_track_key`, generating human-readable `reason`)
    - `assemble_daily_playlists(ranked: list[RankedTrack], taste: TasteProfile, library: LibraryData, cfg: AppConfig, now_ms: int, rng: random.Random) -> list[ManagedPlaylist]` (`Discover Daily`: 25 tracks, 100% unheard, max 1/artist, min 4/active cluster, BPM-smoothed; `Daily Mix 1..K`: 25 tracks each, ~70% unheard + ~30% familiar anchors interleaved every 2–3 tracks, max 2/artist, no consecutive same artist, cross-playlist dedup for new tracks)
    - `assemble_smart_radio(ranked: list[RankedTrack], seed: SongItem, taste: TasteProfile, library: LibraryData, existing_queue_ids: set[str], count: int = 15) -> list[RankedTrack]` (80% unheard / 20% familiar, excludes seed & existing queue & skips)

- [ ] **Step 1: Write failing tests in `tests/test_retrieval_and_ranker.py`**
  - Pin consensus boost, popularity sweet-spot, artist cap, no consecutive same-artist, cross-playlist dedup, 100%-unheard guarantee for `Discover Daily`, and Review Focus #5 (Deezer-offline YTM-only graceful degradation):

```python
def test_ranker_boosts_multi_source_consensus_and_populates_reason(tmp_path):
    # Candidate nominated by both Deezer 2-hop and YTM related outscores single-source candidate
    # Reason string includes seed/source/consensus metadata
    ...

def test_assemble_daily_playlists_enforces_novelty_artist_caps_and_cross_playlist_dedup(tmp_path):
    # Verify Discover Daily has 0 heard/skipped/30d-history songs and max 1 track per artist
    # Verify Daily Mix has ~70% unheard + ~30% familiar anchors, max 2/artist, no adjacent same artist
    # Verify no newly discovered video_id appears in both Discover Daily and Daily Mix
    ...

@pytest.mark.asyncio
async def test_retrieval_degrades_gracefully_when_deezer_is_down(tmp_path):
    # Mock Deezer returning None/[] for every call while YTM returns related/artist/bridge songs
    # Assert retrieve_candidates still yields non-empty YTM candidates without raising
    ...
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_retrieval_and_ranker.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.engine.retrieval'`).

- [ ] **Step 3: Implement `src/mochy_discover/engine/retrieval.py` and `ranker.py`**
  - `retrieval.py`: Concurrently runs Layer A (2-hop Deezer related → deep cuts #3..#15 + radio + YTM similar artists & seed song `related`/`RDAMVM`), Layer B (top 2 Bandit-scored bridge genres per cluster via YTM song & community playlist search), Layer C (Deezer/YTM artist albums released within 180 days from top artists + 1-hop related artists). Resolves Deezer candidates to YTM `SongItem` via `matcher.resolve_to_ytm`, annotates `bpm`/`deezer_rank`/`release_date` when available, and silently degrades if one client returns empty.
  - `ranker.py`: Merges duplicate nominations (same `video_id` or `canonical_track_key`) to accumulate `distinct_sources_and_seeds` for `Consensus`; computes `PopSweetSpot` bell curve centered on Deezer rank `[150k..650k]` (`0.65` neutral fallback); sequences tracks by greedy nearest-BPM walk while enforcing artist-spacing constraints.

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_retrieval_and_ranker.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/engine/retrieval.py src/mochy_discover/engine/ranker.py tests/test_retrieval_and_ranker.py && git commit -m "feat: implement 3-layer retrieval, multi-signal ranker, and playlist/radio assembly"`

---

### Task 8: Pipeline Orchestrator & Windows Task Scheduler

**Files:**
- Create: `src/mochy_discover/engine/pipeline.py`, `src/mochy_discover/scheduler.py`
- Test: `tests/test_pipeline_and_scheduler.py`

**Interfaces:**
- Consumes: `config.py`, `db.py`, `mochy_io.py`, `mcp_client.py`, `clients/*`, `engine/{taste,bandit,retrieval,ranker}.py`.
- Produces:
  - `pipeline.py`:
    - `RefreshResult(playlists: list[ManagedPlaylist], applied: bool, staged: bool, skipped_already_ran: bool, feedback_counts: dict[str, int], message: str)`
    - `run_refresh(data_dir: Path, dry_run: bool = False, apply_restart: bool = False, no_apply: bool = False, force: bool = False, only_if_due_today: bool = False) -> RefreshResult` (async)
    - `run_apply_staged(data_dir: Path, restart: bool = False, force: bool = False, if_staged_only: bool = False) -> tuple[bool, str]`
    - `run_smart_radio(data_dir: Path, seed_query: str | None = None, count: int = 15, position: Literal["next", "end"] = "next") -> tuple[list[RankedTrack], str]` (async)
    - `run_play_playlist(data_dir: Path, target: str, replace: bool = False) -> tuple[ManagedPlaylist, str]`
  - `scheduler.py`:
    - `TASK_DAILY = "MochyDiscoverDaily"`
    - `TASK_APPLY = "MochyDiscoverApplyStaged"`
    - `build_daily_task_xml(pythonw_path: Path, data_dir: Path, daily_time: str = "07:30") -> str`
    - `build_apply_task_xml(pythonw_path: Path, data_dir: Path) -> str`
    - `install_tasks(data_dir: Path, daily_time: str = "07:30") -> tuple[bool, str]`
    - `remove_tasks() -> tuple[bool, str]`
    - `tasks_status() -> dict[str, dict]`

- [ ] **Step 1: Write failing tests in `tests/test_pipeline_and_scheduler.py`**
  - Pin Review Focus #5 (zero candidates must NOT wipe existing playlists) + idempotent `only_if_due_today` + fast `<20ms` `if_staged_only` exit + Task Scheduler XML validation:

```python
@pytest.mark.asyncio
async def test_refresh_stages_when_mochy_running_and_applies_when_stopped(tmp_path, monkeypatch):
    # Case 1: probe_mochy_status returns running=True -> staged=True, applied=False, Library.json untouched
    # Case 2: probe_mochy_status returns running=False -> applied=True, Library.json updated with managed playlists
    ...

@pytest.mark.asyncio
async def test_refresh_does_not_wipe_existing_playlists_on_total_api_outage(tmp_path, monkeypatch):
    # Both Deezer and InnerTube return empty -> run_refresh aborts write, leaves existing managed playlists intact
    ...

def test_apply_if_staged_exits_immediately_when_nothing_pending(tmp_path):
    ok, msg = run_apply_staged(tmp_path, if_staged_only=True)
    assert ok is True
    assert "no staged" in msg.lower()

def test_scheduler_xml_contains_atlogon_30s_daily_0730_and_30min_apply(tmp_path):
    xml_daily = build_daily_task_xml(Path(r"C:\Python\pythonw.exe"), tmp_path)
    xml_apply = build_apply_task_xml(Path(r"C:\Python\pythonw.exe"), tmp_path)
    assert "PT30S" in xml_daily and "07:30:00" in xml_daily
    assert "PT30M" in xml_apply and "--if-staged" in xml_apply
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_pipeline_and_scheduler.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.engine.pipeline'`).

- [ ] **Step 3: Implement `src/mochy_discover/engine/pipeline.py` and `scheduler.py`**
  - `pipeline.py`: Ties together `load_config` → `StateStore` → `load_library` → `evaluate_feedback` → `build_taste_profile` → `retrieve_candidates` → `rank_candidates` → `assemble_daily_playlists` → `save_staged_playlists` + `record_recommendations` → apply or stage based on `probe_mochy_status`; aborts without modifying `Library.json` if `Discover Daily` has `<4` tracks; writes rotating run log to `%LOCALAPPDATA%\mochy-discover\logs\mochy-discover.log`.
  - `run_smart_radio`: Queries `MochyMcpClient.now_playing()` when `seed_query is None` (if `track.video_id == ""`, returns clear error prompting user to start a track or pass `--seed`), queries `queue_list()` to exclude existing queue IDs, retrieves & ranks `count` tracks, submits via `queue_add_batch(..., position=position)`.
  - `scheduler.py`: Generates UTF-16 Windows Task Scheduler XML for `MochyDiscoverDaily` (`LogonTrigger` with `Delay=PT30S` + `CalendarTrigger` at `07:30:00`, executing `pythonw.exe -m mochy_discover.cli refresh --if-due`) and `MochyDiscoverApplyStaged` (`Repetition Interval=PT30M`, executing `pythonw.exe -m mochy_discover.cli apply --if-staged`); installs/removes/queries via `schtasks.exe`.

- [ ] **Step 4: Run tests to verify pass**
  - Run: `.\.venv\Scripts\pytest tests/test_pipeline_and_scheduler.py -v`
  - Expected: All tests PASS.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/engine/pipeline.py src/mochy_discover/scheduler.py tests/test_pipeline_and_scheduler.py && git commit -m "feat: add pipeline orchestrator and Windows Task Scheduler integration"`

---

### Task 9: CLI Entrypoint, Lightweight Interactive ASCII TUI & End-to-End Dry-Run Verification

**Files:**
- Create: `src/mochy_discover/cli.py`, `src/mochy_discover/tui.py`
- Test: `tests/test_cli_and_tui.py`

**Interfaces:**
- Consumes: `config.py`, `db.py`, `mochy_io.py`, `mcp_client.py`, `engine/pipeline.py`, `scheduler.py`.
- Produces:
  - `cli.py`: `build_parser() -> argparse.ArgumentParser`, `main(argv: list[str] | None = None) -> int` supporting subcommands:
    - *(no args)* / `ui`
    - `refresh [--apply-restart] [--dry-run] [--no-apply] [--if-due] [--force]`
    - `apply [--restart] [--force] [--if-staged]`
    - `radio [--seed QUERY] [--count 15] [--position next|end]`
    - `play <daily|mix1|mix2|mix3> [--replace]`
    - `explain [daily|mix1|mix2|mix3]`
    - `status`
    - `config [show | set KEY VALUE | bridge add/remove GENRE BRIDGE | block-artist NAME]`
    - `schedule [install [--time HH:MM] | remove | status]`
  - `tui.py`: `render_dashboard(state: TuiState, width: int = 80, ascii_only: bool = False) -> str`, `run_tui(data_dir: Path) -> int` (4 tabs `[1] Playlists`, `[2] Clusters & Bandit`, `[3] Explain`, `[4] Bridges & Config`; hotkeys `↑/↓`/`j/k`, `r`, `a`, `p`, `m`, `q`; uses `rich.console.Console` + `msvcrt.getwch()` on Windows, respects `80x24` minimum width, supports pure ASCII box fallback).

- [ ] **Step 1: Write failing tests in `tests/test_cli_and_tui.py`**

```python
def test_cli_status_explain_and_config_commands(tmp_path, capsys):
    # Run main(["--data-dir", str(tmp_path), "config", "bridge", "add", "v-pop", "city pop viet"])
    # Run main(["--data-dir", str(tmp_path), "config", "show"]) -> assert "city pop viet" in stdout
    # Run main(["--data-dir", str(tmp_path), "status"]) -> exit code 0, prints Mochy & MCP status
    ...

def test_tui_renders_all_4_tabs_within_80_columns_in_ascii_mode(tmp_path):
    # Build sample TuiState with staged Discover Daily + clusters + bandit arms + track reasons
    for tab in (1, 2, 3, 4):
        out = render_dashboard(state_with_tab(tab), width=80, ascii_only=True)
        assert "MOCHY DISCOVER" in out
        assert max(len(line) for line in out.splitlines()) <= 80
```

- [ ] **Step 2: Run tests to verify failure**
  - Run: `.\.venv\Scripts\pytest tests/test_cli_and_tui.py -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'mochy_discover.cli'`).

- [ ] **Step 3: Implement `src/mochy_discover/cli.py` and `src/mochy_discover/tui.py`**
  - `cli.py`: Clean `argparse` dispatch supporting global `--data-dir` and `--ascii` flags, rich tabular output for `status`/`explain`/`config`, exit code `0` on success / `1` on user/runtime error.
  - `tui.py`: Pure terminal state machine rendering the 4 views (`Playlists`, `Clusters & Bandit`, `Explain`, `Bridges & Config`) with header status bar (`Mochy: RUNNING/STOPPED`, `MCP: CONNECTED/OFF`, `Sync: SYNCED/STAGED`) and footer hotkey bar (`[r] Refresh [a] Apply+Restart [p] Play(MCP) [m] Smart Radio [q] Quit`), executing actions cleanly with inline status toast and refreshing state from `StateStore`.

- [ ] **Step 4: Run full test suite and live read-only dry-run verification**
  - Run: `.\.venv\Scripts\pytest -v`
  - Expected: 100% of unit & integration tests PASS.
  - Run read-only smoke test against the user's real `Library.json` (zero mutations to `Library.json`):
    `.\.venv\Scripts\mochy-discover --data-dir "$env:TEMP\mochy-discover-smoke" refresh --dry-run`
  - Expected: Exit code 0; detects real clusters from `C:\Users\Admin\AppData\Roaming\Mochy\Library.json`, retrieves live Deezer + YTM candidates, prints `Discover Daily` (25 unheard tracks) + `Daily Mix 1..3` with reasons, and leaves `C:\Users\Admin\AppData\Roaming\Mochy\Library.json` byte-for-byte untouched.

- [ ] **Step 5: Commit**
  - Run: `git add src/mochy_discover/cli.py src/mochy_discover/tui.py tests/test_cli_and_tui.py && git commit -m "feat: add CLI commands and lightweight interactive ASCII TUI"`

---

## Self-Review Checklist (Completed)

- **Spec coverage:** Every requirement in `docs/superpowers/specs/2026-12-15-mochy-discover-design.md` maps cleanly to Tasks 1–9 (data models & SQLite tables → T1; `Library.json` contract, `LockFileEx`, reference-safe GC, Close-to-Tray restart → T2; MCP TCP JSON-line & reverse-chunk `next` → T3; Deezer & InnerTube `WEB_REMIX` clients → T4; completion decay, Android/Desktop skip inference, graph clustering without MusicBrainz → T5; track matcher, junk filter, Thompson Sampling Bandit → T6; 3-layer retrieval, multi-signal ranker, BPM sequencing, Smart Radio → T7; pipeline orchestrator & 2-task Windows Task Scheduler → T8; CLI & 4-tab ASCII TUI → T9).
- **Type consistency:** Every `Produces` signature matches downstream `Consumes` (`ManagedPlaylist`, `CandidateTrack`, `RankedTrack`, `TasteProfile`, `LibraryData`, `StateStore`, `MochyMcpClient`, `DeezerClient`, `InnerTubeClient`).
- **Review Focus:** All 5 high-risk failure modes have dedicated failing-first tests pinned in Tasks 2, 3, 4, 5, 6, 7, and 8.
- **Proportion:** Concise task plan (~330 lines vs ~280-line spec) with exact signatures, constants, assertions, and verification commands — zero code transcripts or vague placeholders.
