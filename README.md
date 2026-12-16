# Mochy Discover

Spotify-style local music discovery engine, CLI, and lightweight 4-tab ASCII/Unicode terminal dashboard for Mochy Desktop (`Library.json` + Local MCP server).

## Features

- **Taste Clustering & Bilingual Genre Tagging:** Models your Mochy play history, completions, likes, and implicit skips with decay weighting and builds taste clusters without external user accounts.
- **3-Layer Discovery Retrieval:** Combines **Deezer** (related artists, artist radio, charts/search) and **YouTube Music InnerTube** across same-ecosystem 2-hop picks, configurable bridge genres, and recent releases (`<=180d`).
- **Contextual Thompson Sampling Bandit:** Learns which discovery arms work best per taste cluster from subsequent plays, completions, likes, and skips.
- **Safe `Library.json` Integration:** Stages **Discover Daily** and **Daily Mix 1–3** into `%LOCALAPPDATA%\mochy-discover\state.db` while Mochy holds `instance.lock`, creates rotating backups, performs reference-safe garbage collection of older auto-injected songs, and writes atomically when Mochy exits (or via `apply --restart`).
- **Smart Radio & Live Playback via Mochy MCP:** Queues continuous radio mixes (`radio`) or pushes generated playlists (`play`) directly into a running Mochy Desktop instance.
- **4-Tab Terminal UI & Windows Task Scheduler:** Browse playlists, clusters, Bandit stats, per-track scoring explanations (`explain`), and bridge/config settings interactively, or schedule automated daily refreshes (`07:30`) and background applies.

## Requirements

- Windows 10 / 11
- Python 3.12 or later
- Mochy Desktop (reads `%APPDATA%\Mochy\Library.json` by default; runtime state, SQLite cache, and backups live under `%LOCALAPPDATA%\mochy-discover\`)

## Installation

```powershell
git clone https://github.com/4npg/mochy-discover.git
cd mochy-discover
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

### Global CLI Shim (`mochy-discover` from any directory)

Install the isolated `.venv` launcher into your User PATH Python `Scripts` directory without adding dependencies to global Python:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1
```

Remove the global launcher later:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1 -Uninstall
```

## Enabling Mochy Local MCP Server (Optional Live Playback)

`status`, `refresh`, `apply`, and `explain` work strictly via `Library.json` and SQLite. To use live queue injection (`mochy-discover radio`, `mochy-discover play`, or `[p]` / `[m]` inside the TUI):

1. Open **Mochy Desktop**.
2. Go to **Settings -> Integrations -> Local MCP server**.
3. Turn on **Allow AI control**.

## Commands

```powershell
mochy-discover status                        # Inspect Mochy lock/MCP status, staged state, clusters & Bandit arms
mochy-discover refresh --dry-run             # Preview discovery mixes without writing state.db or Library.json
mochy-discover refresh --apply-restart       # Generate playlists and safely apply via WM_CLOSE + relaunch if running
mochy-discover apply --restart               # Apply previously staged playlists into Library.json
mochy-discover                               # Launch the 4-tab interactive TUI
mochy-discover --ascii                       # Launch the TUI in pure ASCII box mode
mochy-discover radio --seed "Artist Song"    # Queue Smart Radio tracks via Mochy MCP
mochy-discover play daily --replace          # Push Discover Daily to Mochy MCP and start playing
mochy-discover explain daily                 # Show per-track scores, layer tags, and reasons
mochy-discover config show                   # View active configuration (TOML under --data-dir)
mochy-discover schedule install --time 07:30 # Register Windows Task Scheduler automation
```

## Development & Tests

```powershell
.\.venv\Scripts\pytest -v -W error::RuntimeWarning
```

## License

[MIT](LICENSE)
