# Mochy Discover

Spotify-style local music discovery engine, CLI, and lightweight ASCII/Unicode TUI for Mochy Desktop (`Library.json` + MCP) and Mochy Link.

- **Repository:** `C:\Users\Admin\mochy-discover`
- **Runtime data & backups:** `%LOCALAPPDATA%\mochy-discover\`

## Global CLI Install (`mochy-discover` from any directory)

Install the isolated `.venv` launcher into your Python `Scripts` directory (already on Windows User `PATH`) without adding packages to global Python (uses `-ExecutionPolicy Bypass` so Windows default PowerShell policy does not block the script):

```powershell
cd C:\Users\Admin\mochy-discover
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1
```

To remove the global launcher later:

```powershell
cd C:\Users\Admin\mochy-discover
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-global.ps1 -Uninstall
```

## Everyday Commands

Run from any directory after global install:

```powershell
mochy-discover status
mochy-discover refresh --dry-run
mochy-discover refresh --apply-restart
mochy-discover                       # Open 4-tab interactive TUI
mochy-discover --ascii               # Pure ASCII box mode
mochy-discover radio                 # Queue Smart Radio via Mochy MCP
mochy-discover play daily --replace  # Play Discover Daily immediately via MCP
mochy-discover explain daily         # Show track scores & recommendation reasons
mochy-discover schedule install --time 07:30
```
