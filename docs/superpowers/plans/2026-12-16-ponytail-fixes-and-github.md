# Ponytail Fixes & Public GitHub Publish Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix all verified behavioral bugs and edge cases from the Ponytail audit cleanly (`1–6`, `8–9`, plus shared `load_active_playlists`), package `mochy-discover` with MIT `LICENSE`, public `README.md`, and `pyproject.toml` GitHub metadata, and publish it as a public repository at `https://github.com/4npg/mochy-discover`.

**Architecture:** Apply minimal, targeted fixes to existing modules without refactoring `retrieval.py` or `clients/innertube.py`: pass `AppConfig` into `assemble_smart_radio` and add a 15% genre share guard in `taste.py`; introduce a single read-only SQLite snapshot/loader (`read_state_snapshot` in `db.py` + `load_active_playlists` in `pipeline.py`) consumed by `cli.py`, `tui.py`, and `run_play_playlist`; fix `tui.py` wide-char `chop_cells` wrapping, `OSError`/`sqlite3.Error` handling on `[p]`, and Windows keyboard buffer flushing after slow actions; polish `scripts/install-global.ps1`; then prepare public GitHub metadata and push `main` via `gh repo create`.

**Tech Stack:** Python 3.14, SQLite (`?mode=ro` URI), `rich.cells.chop_cells`, Windows `msvcrt`, PowerShell 5.1, `pytest`, GitHub CLI (`gh`).

**Spec:** `docs/superpowers/specs/2026-12-16-ponytail-fixes-and-github-design.md`

## Global Constraints

- Keep edits minimal and local (Ponytail `full` discipline): do NOT refactor `engine/retrieval.py` or `clients/innertube.py`, and keep existing git commit history + `docs/superpowers/` intact.
- Read-only commands (`status`, `explain`, `mochy-discover` / `load_tui_state`) and `run_play_playlist` MUST NOT create directories or `state.db` / WAL files when `state.db` does not exist yet.
- Do NOT mutate `C:\Users\Admin\AppData\Roaming\Mochy\Library.json` or Windows Task Scheduler during tests or verification; run all tests in isolated `tmp_path` dirs.
- All PowerShell commands & scripts use Windows PowerShell 5.1 syntax (`;` + `$LASTEXITCODE`, never `&&`/`||`).

## Review Focus

1. Running `assemble_smart_radio` when a familiar track in `Library.json` belongs to an artist in `cfg.blocked_artists` or matches a custom keyword in `cfg.exclude_keywords` excludes that track from the 20% familiar radio slots.
2. When `staged_playlists` contains `Discover Daily` but not `Daily Mix 2` while `Library.json` contains `Daily Mix 2`, `run_play_playlist(data_dir, "mix2")` plays `Daily Mix 2` from `Library.json`, whereas `load_active_playlists(data_dir, cfg)` keeps only the active `staged_playlists` (`Discover Daily`).
3. Running `mochy-discover --data-dir <empty_dir> status` or `load_tui_state(<empty_dir>)` creates zero files (`state.db`, `.db-shm`, `.db-wal`) on disk, and opening an existing corrupt/unreadable `state.db` degrades cleanly to empty defaults instead of crashing.
4. Wrapping an unspaced CJK/wide-character word across an odd `line_width` (e.g. `37` in Tab 1) preserves every character without losing one to trailing padding, and `[p]` in `run_tui` displays `Error: ...` instead of crashing on `OSError` / `sqlite3.Error`.
5. Running `scripts/install-global.ps1` with `%LOCALAPPDATA%`-style unexpanded variables in `UserPathOverride` resolves and installs cleanly, and non-Python `*\CustomPython\Scripts` dirs without a parent `python.exe` are skipped.

---

### Task 1: Engine Fixes — Smart Radio Config Filtering & Cluster Label Threshold

**Files:**
- Modify: `src/mochy_discover/engine/ranker.py:905-907, 1010-1091`
- Modify: `src/mochy_discover/engine/pipeline.py:591-598`
- Modify: `src/mochy_discover/engine/taste.py:881-890`
- Test: `tests/test_retrieval_and_ranker.py`
- Test: `tests/test_taste_and_clustering.py`

**Interfaces:**
- Produces:
  - `assemble_smart_radio(ranked: list[RankedTrack], seed: SongItem, taste: TasteProfile, library: LibraryData, cfg: AppConfig, existing_queue_ids: set[str], count: int = 15) -> list[RankedTrack]` in `src/mochy_discover/engine/ranker.py`.
  - Helper `_combined_blocked(taste: TasteProfile, cfg: AppConfig) -> set[str]` shared between `assemble_daily_playlists` and `assemble_smart_radio` in `src/mochy_discover/engine/ranker.py`.

- [ ] **Step 1: Write failing tests in `tests/test_retrieval_and_ranker.py` and `tests/test_taste_and_clustering.py`**

In `tests/test_retrieval_and_ranker.py` (update line 728 call to pass `cfg` after fixing signature or add targeted test calling `assemble_smart_radio(..., cfg=cfg, ...)`):
```python
def test_assemble_smart_radio_respects_cfg_blocked_artists_and_exclude_keywords() -> None:
    seed = _make_song("seed_vid_01", "Seed Song", "Wren Evans", artist_id="UCwren")
    songs = {
        "seed_vid_01": _make_lib_song("seed_vid_01", "Seed Song", "Wren Evans"),
        "fam_blocked": _make_lib_song("fam_blocked", "Hit Song", "Custom Blocked Artist"),
        "fam_custom_kw": _make_lib_song("fam_custom_kw", "Acoustic (Fanmade Demo)", "GREY D"),
        "fam_ok_0001": _make_lib_song("fam_ok_0001", "Clean Familiar", "VSTRA"),
    }
    taste = TasteProfile(
        song_scores={"fam_blocked": 5.0, "fam_custom_kw": 4.9, "fam_ok_0001": 1.0},
        artist_scores={"wren evans": 5.0, "grey d": 3.0, "vstra": 2.0},
        artist_penalties={},
        heard_song_ids=set(songs.keys()),
        hard_skip_song_ids=set(),
        hard_ban_artists=set(),
        clusters=[],
        top_artist_names={"wren evans", "grey d", "vstra"},
    )
    library = LibraryData(raw={}, songs=songs, events=[], skips=[], playlists=[])
    cfg = AppConfig(blocked_artists=["Custom Blocked Artist"], exclude_keywords=["fanmade"])
    radio = assemble_smart_radio([], seed, taste, library, cfg, set(), count=5)
    radio_ids = {t.song.id for t in radio}
    assert "fam_blocked" not in radio_ids
    assert "fam_custom_kw" not in radio_ids
    assert "fam_ok_0001" in radio_ids
```

In `tests/test_taste_and_clustering.py`:
```python
def test_vpop_cluster_requires_15pct_weight_for_indie_or_rnb_label() -> None:
    from mochy_discover.engine.taste import _ArtistMeta, _RawCluster, _map_cluster_fields

    cfg = AppConfig()
    # 10% alternative weight -> stays "V-Pop"
    metas_10 = {
        "pop star": _ArtistMeta("pop star", "Pop Star", 90.0, "vi", "pop", None),
        "indie kid": _ArtistMeta("indie kid", "Indie Kid", 10.0, "vi", "alternative", None),
    }
    raw_10 = _RawCluster(artists=["pop star", "indie kid"], raw_weight=100.0)
    cl_10 = _map_cluster_fields(1, raw_10, 100.0, metas_10, {}, cfg)
    assert cl_10.name == "V-Pop"

    # 20% alternative weight (>= 15%) -> "V-Pop & Indie"
    metas_20 = {
        "pop star": _ArtistMeta("pop star", "Pop Star", 80.0, "vi", "pop", None),
        "indie kid": _ArtistMeta("indie kid", "Indie Kid", 20.0, "vi", "alternative", None),
    }
    raw_20 = _RawCluster(artists=["pop star", "indie kid"], raw_weight=100.0)
    cl_20 = _map_cluster_fields(1, raw_20, 100.0, metas_20, {}, cfg)
    assert cl_20.name == "V-Pop & Indie"

    # 20% r&b weight (>= 15%) without >= 15% alternative -> "V-Pop & R&B"
    metas_rnb = {
        "pop star": _ArtistMeta("pop star", "Pop Star", 80.0, "vi", "pop", None),
        "rnb kid": _ArtistMeta("rnb kid", "RnB Kid", 20.0, "vi", "r&b", None),
    }
    raw_rnb = _RawCluster(artists=["pop star", "rnb kid"], raw_weight=100.0)
    cl_rnb = _map_cluster_fields(1, raw_rnb, 100.0, metas_rnb, {}, cfg)
    assert cl_rnb.name == "V-Pop & R&B"
```

- [ ] **Step 2: Run tests to verify failure**

Run: `.\.venv\Scripts\pytest tests/test_retrieval_and_ranker.py -k "assemble_smart_radio" tests/test_taste_and_clustering.py -k "15pct" -v`
Expected: FAIL (`TypeError` on unexpected `cfg` argument to `assemble_smart_radio`, and `"V-Pop & Indie" == "V-Pop"` assertion failure on `taste.py`).

- [ ] **Step 3: Implement fixes in `ranker.py`, `pipeline.py`, and `taste.py`**

- `src/mochy_discover/engine/ranker.py`:
  - Extract `_combined_blocked(taste: TasteProfile, cfg: AppConfig) -> set[str]`.
  - Update `assemble_smart_radio` signature to accept `cfg: AppConfig` right after `library: LibraryData`.
  - Replace `blocked = set(taste.hard_ban_artists)` with `blocked = _combined_blocked(taste, cfg)` and `DEFAULT_EXCLUDE_KEYWORDS` at line 1084 with `cfg.exclude_keywords` (also remove unused `DEFAULT_EXCLUDE_KEYWORDS` import if unreferenced elsewhere in `ranker.py`).
- `src/mochy_discover/engine/pipeline.py`: update `assemble_smart_radio(ranked, seed_song, taste, library, cfg, existing_queue_ids, count=count)` at line 591; update existing call in `tests/test_retrieval_and_ranker.py:728`.
- `src/mochy_discover/engine/taste.py:884-890`: require `(genre_weights.get("alternative", 0.0) / raw.raw_weight) >= 0.15` for `"V-Pop & Indie"` and `(genre_weights.get("r&b", 0.0) / raw.raw_weight) >= 0.15` for `"V-Pop & R&B"` when `raw.raw_weight > 0.0`.

- [ ] **Step 4: Run Task 1 tests to verify GREEN**

Run: `.\.venv\Scripts\pytest tests/test_retrieval_and_ranker.py tests/test_taste_and_clustering.py -v`
Expected: PASS cleanly with 0 warnings.

- [ ] **Step 5: Commit Task 1**

```powershell
git add src/mochy_discover/engine/ranker.py src/mochy_discover/engine/pipeline.py src/mochy_discover/engine/taste.py tests/test_retrieval_and_ranker.py tests/test_taste_and_clustering.py
git commit -m "fix: enforce blocked/exclude config in Smart Radio and 15% genre share in cluster labels"
```

---

### Task 2: Read-Only State Helpers, Safe `[p]` Play, TUI Polish & Installer Edge Cases

**Files:**
- Modify: `src/mochy_discover/db.py`
- Modify: `src/mochy_discover/engine/pipeline.py`
- Modify: `src/mochy_discover/cli.py`
- Modify: `src/mochy_discover/tui.py`
- Modify: `scripts/install-global.ps1`
- Test: `tests/test_cli_and_tui.py`, `tests/test_pipeline_and_scheduler.py`, `tests/test_global_launcher.py`

**Interfaces:**
- Produces:
  - `read_state_snapshot(db_path: Path, novelty_window_days: int, now_ms: int) -> dict[str, Any]` in `src/mochy_discover/db.py` returning keys `staged` (`list[ManagedPlaylist]`), `pending_staged` (`bool`), `last_refresh_date` (`str | None`), `arms` (`list[dict[str, Any]]` with `arm_id`, `alpha`, `beta`, `updated_at`), `arm_outcomes` (`dict[str, dict[str, int]]`), `novelty_count` (`int`), and `injected_count` (`int`) via read-only `?mode=ro` URI (never creating `db_path` if absent, and catching `sqlite3.Error` cleanly).
  - `load_active_playlists(data_dir: Path, cfg: AppConfig, *, library: LibraryData | None = None, snapshot: dict[str, Any] | None = None) -> list[ManagedPlaylist]` in `src/mochy_discover/engine/pipeline.py`.
  - `_flush_pending_keys() -> None` in `src/mochy_discover/tui.py` draining buffered `msvcrt.getwch()` keys on `win32`.

- [ ] **Step 1: Write failing tests across `tests/test_pipeline_and_scheduler.py`, `tests/test_cli_and_tui.py`, and `tests/test_global_launcher.py`**

- In `tests/test_pipeline_and_scheduler.py`:
  - Extend or add `test_run_play_playlist_falls_back_to_library_when_staged_is_partial`: save ONLY `mochy-discover-daily` in `staged_playlists` while `Library.json` holds `mochy-discover-mix-1`, call `run_play_playlist(data_dir, "mix1")` -> verifies `mix1` plays from `Library.json`; also test when `state.db` does not exist on disk and `Library.json` holds `daily`, assert `not (data_dir / "state.db").exists()` after `run_play_playlist`.
- In `tests/test_cli_and_tui.py`:
  - `test_readonly_commands_do_not_create_state_db_and_handle_p_oserror`:
    - Call `main(["--data-dir", str(fresh_dir), "--ascii", "status"])`, `main(["--data-dir", str(fresh_dir), "explain"])`, and `load_tui_state(fresh_dir)` on an empty `fresh_dir` -> assert `not (fresh_dir / "state.db").exists()`.
    - Test `run_tui` pressing `"p"` when `run_play_playlist` raises `OSError("disk locked")` or `sqlite3.Error("corrupt")` -> catches cleanly and displays `"Error: ..."` without crashing; test `_flush_pending_keys` is invoked after `[r]`, `[a]`, `[p]`, `[m]`.
  - `test_wrap_cell_preserves_every_wide_cjk_char_on_odd_width`:
    - Wrap `"日本語テスト文字列二十文字以上"` with `line_width=11, max_lines=3` (odd width + 2-cell chars) -> assert joining stripped lines recovers the exact full input string with zero dropped characters and every line has `cell_len(line) == 11`.
- In `tests/test_global_launcher.py`:
  - Test `-UserPathOverride "%MOCHY_TEST_CUSTOM%\Python314\Scripts"` with `monkeypatch.setenv("MOCHY_TEST_CUSTOM", ...)` expands `%VAR%`, and a decoy `tmp_path / "CustomPython" / "Scripts"` lacking a parent `python.exe` is skipped.
  - Test `test_copied_launcher_runs_without_global_python_on_path_and_keeps_venv_shebang` handles `#!"..."` quoted paths cleanly.

- [ ] **Step 2: Run new tests to verify RED**

Run: `.\.venv\Scripts\pytest tests/test_cli_and_tui.py -k "readonly_commands or wrap_cell_preserves" tests/test_pipeline_and_scheduler.py -k "staged_is_partial" tests/test_global_launcher.py -k "autodetect" -v`
Expected: FAIL on missing read-only non-creation behavior, `[p]` unhandled `OSError`, `_wrap_cell` dropped CJK char, partial-staged `Library.json` miss, and unexpanded `%VAR%`.

- [ ] **Step 3: Implement fixes in `db.py`, `pipeline.py`, `cli.py`, `tui.py`, and `scripts/install-global.ps1`**

- `src/mochy_discover/db.py`: extract shared `_decode_staged_rows(rows)` helper used by both `StateStore.load_staged_playlists` and `read_state_snapshot`; implement `read_state_snapshot(db_path, novelty_window_days, now_ms)` opening `?mode=ro` only when `db_path.exists()`.
- `src/mochy_discover/engine/pipeline.py`: implement `load_active_playlists(...)` using `read_state_snapshot` + `Library.json` fallback when `staged` is empty; update `run_play_playlist` to use `read_state_snapshot` (zero `state.db` creation) and fall back to `Library.json` whenever `selected is None`.
- `src/mochy_discover/cli.py`:
  - Replace `_load_explain_playlists` body with `load_active_playlists(data_dir, cfg)` and catch `(OSError, sqlite3.Error, FileNotFoundError, ValueError, RuntimeError)` in `_cmd_explain` / `_cmd_play` / `_cmd_radio`.
  - Update `_cmd_status` to call `read_state_snapshot(db_path, cfg.novelty_window_days, now_ms)` instead of `StateStore(db_path)`.
- `src/mochy_discover/tui.py`:
  - Update `_wrap_cell` line 191 to `chunk = chop_cells(word, line_width)[0]` (from `rich.cells import cell_len, chop_cells, set_cell_size`).
  - Update `load_tui_state` to use `read_state_snapshot` + `load_active_playlists` (reusing `read_arm_outcome_counts` or `snapshot["arm_outcomes"]`).
  - Add `_flush_pending_keys()` draining `msvcrt.kbhit()` on `win32` after `[r]`, `[a]`, `[p]`, `[m]` in `run_tui`, and catch `OSError, sqlite3.Error` on `[p]`.
- `scripts/install-global.ps1`: expand `[Environment]::ExpandEnvironmentVariables($entry)` before `Normalize-DirPath` for `USER_PATH` entries, and verify `Test-Path -LiteralPath (Join-Path (Split-Path -Parent $candidate) "python.exe") -PathType Leaf` in the `*Python*\Scripts` fallback.
- `tests/test_global_launcher.py`: support quoted `#!"..."` shebang matching.

- [ ] **Step 4: Run focused & full tests to verify GREEN**

Run:
- `.\.venv\Scripts\pytest tests/test_cli_and_tui.py tests/test_pipeline_and_scheduler.py tests/test_global_launcher.py -v`
- `.\.venv\Scripts\pytest -v -W error::RuntimeWarning`
Expected: 100% PASS, 0 warnings.

- [ ] **Step 5: Commit Task 2**

```powershell
git add src/mochy_discover/db.py src/mochy_discover/engine/pipeline.py src/mochy_discover/cli.py src/mochy_discover/tui.py scripts/install-global.ps1 tests/test_cli_and_tui.py tests/test_pipeline_and_scheduler.py tests/test_global_launcher.py
git commit -m "fix: make status/explain/tui read-only, unify playlist fallback, and harden TUI/launcher"
```

---

### Task 3: Public GitHub Packaging, Final Checks, Re-Install Launcher & Publish `4npg/mochy-discover`

**Files:**
- Create: `LICENSE`
- Modify: `pyproject.toml`
- Modify: `README.md`

- [ ] **Step 1: Create `LICENSE` (MIT) and update `pyproject.toml`**

- Create `LICENSE` with standard MIT License text for `Copyright (c) 2026 4npg`.
- Update `pyproject.toml` to add `license = { text = "MIT" }`, `authors = [{ name = "4npg" }]`, and `[project.urls]` (`Homepage`, `Repository`, `Issues` = `https://github.com/4npg/mochy-discover`).

- [ ] **Step 2: Rewrite `README.md` cleanly for Public GitHub users**

- Remove all machine-specific `C:\Users\Admin\...` paths; include:
  - Feature summary (Deezer + YTM InnerTube discovery, 3-layer retrieval, Thompson Sampling Bandit, Mochy Desktop `Library.json` safe staging + MCP Smart Radio/Play, 4-tab TUI, Task Scheduler automation).
  - Requirements (Windows 10/11, Python 3.12+, Mochy Desktop).
  - Quickstart from GitHub clone (`git clone https://github.com/4npg/mochy-discover.git`, `cd mochy-discover`, `python -m venv .venv`, `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"`).
  - Global Windows CLI install/uninstall (`powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1` / `-Uninstall`).
  - Enabling Local MCP Server in Mochy Desktop (`Settings -> Integrations -> Local MCP server -> Allow AI control`) so `radio` / `play` / TUI `[p]` / `[m]` connect cleanly.
  - Everyday commands (`status`, `refresh --dry-run`, `refresh --apply-restart`, `mochy-discover`, `radio`, `play`, `explain`, `config`, `schedule install`) and testing (`.\.venv\Scripts\pytest -v`).

- [ ] **Step 3: Commit GitHub packaging files, refresh global launcher, and verify clean tree + full suite**

```powershell
git add LICENSE pyproject.toml README.md
git commit -m "docs: add MIT license, project URLs, and public GitHub README"
git status --short
.\.venv\Scripts\pytest -v -W error::RuntimeWarning
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1
```
Run external smoke test from `$env:TEMP`:
- `mochy-discover --version` -> `mochy-discover 0.1.0`
- `mochy-discover --data-dir "$env:TEMP\mochy-pub-smoke" --ascii status` -> exits `0`, confirms `!(Test-Path "$env:TEMP\mochy-pub-smoke\state.db")`, cleans up temp dir, and confirms `Library.json` SHA-256 unchanged.

- [ ] **Step 4: Create Public repo and push `main` via `gh`**

```powershell
gh repo create mochy-discover --public --description "Spotify-style local music discovery engine, CLI, and ASCII TUI for Mochy Desktop" --source=. --remote=origin --push
gh repo view 4npg/mochy-discover --json url,visibility,defaultBranchRef
```
Expected: `status` clean, repo created as `PUBLIC` at `https://github.com/4npg/mochy-discover`, `main` pushed cleanly.
