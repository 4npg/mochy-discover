# Global CLI Launcher Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `mochy-discover` runnable from any directory in Windows terminals (like `agy-theme`) via a reproducible native `.exe` launcher installed into the user's global `Python314\Scripts` directory while keeping dependencies isolated inside `C:\Users\Admin\mochy-discover\.venv`.

**Architecture:** Provide a PowerShell 5.1 install/uninstall script (`scripts/install-global.ps1`) that resolves the repo's `.venv\Scripts\mochy-discover.exe` and installs a copy into the user's `Scripts` folder already on Windows `USER_PATH` (or an explicit `-TargetDir` for tests). Copying pip's native distlib `.exe` preserves the embedded `#!<repo>\.venv\Scripts\python.exe` shebang, avoids `cmd.exe` Ctrl+C batch prompts, preserves UTF-8/TUI console I/O and Task Scheduler `pythonw.exe` resolution, and adds zero global Python packages.

**Tech Stack:** Windows PowerShell 5.1, Python 3.14 (`venv` editable install), `pytest`, Markdown (`README.md`).

**Spec:** `docs/superpowers/specs/2026-12-16-global-cli-launcher-design.md`

## Global Constraints

- Target directory defaults strictly to a `Scripts` directory already present on Windows `USER_PATH` matching the `.venv`'s base Python installation (`sys.base_prefix\Scripts`, i.e., `C:\Users\Admin\AppData\Local\Programs\Python\Python314\Scripts`), with `-TargetDir` override for isolated tests.
- Never install dependencies into global `Python314\Lib\site-packages`, never modify Windows Registry `PATH` or `$PROFILE`, and never add `.venv\Scripts` to `PATH`.
- Never use `&&` or `||` in PowerShell 5.1 scripts; use `;` and explicit exit code checks (`$LASTEXITCODE`) / `$ErrorActionPreference = "Stop"`.
- Keep tests 100% isolated from real user files (`tmp_path` only for `pytest`, read-only `--data-dir` temp dirs for CLI checks; never mutate `C:\Users\Admin\AppData\Roaming\Mochy\Library.json` or system `Python314\Scripts` inside `pytest`).

## Review Focus

1. Running the copied `mochy-discover.exe` from an unrelated working directory (`cwd=tmp_path`) loads the editable package cleanly and emits zero files into `cwd`.
2. Executing Python via the copied `mochy-discover.exe` resolves `sys.executable` strictly inside `.venv\Scripts\` (never global `Python314\python.exe`), preserving `_resolve_pythonw_path()` for Task Scheduler.
3. Invoking `scripts/install-global.ps1` with a missing `.venv\Scripts\mochy-discover.exe` fails fast with non-zero exit status and a clear diagnostic without writing an empty/broken destination file.
4. Auto-detecting target `Scripts` fails safely if no `USER_PATH` candidate exists, and `-Uninstall` is idempotent (`exit 0` both when the launcher exists and when it was already removed), removing only `mochy-discover.exe` inside target directory.
5. Host post-install verification runs `scripts/install-global.ps1` on the real machine and confirms `Get-Command mochy-discover` resolves to `Python314\Scripts\mochy-discover.exe` and `mochy-discover --version` succeeds from outside the repo.

---

### Task 1: Global CLI Installer Script, README, Verification Tests & Host Installation

**Files:**
- Create: `scripts/install-global.ps1`
- Create: `README.md`
- Test: `tests/test_global_launcher.py`

**Interfaces:**
- Consumes: `.venv/Scripts/mochy-discover.exe`, `.venv/Scripts/python.exe`, `mochy_discover.cli`
- Produces:
  - `scripts/install-global.ps1` accepting optional parameters:
    - `-Uninstall` (`switch`): removes `<TargetDir>\mochy-discover.exe` idempotently.
    - `-TargetDir <string>`: overrides auto-detected `Scripts` destination (used by tests and custom installs).
    - `-RepoRoot <string>`: overrides repository root (defaults to parent of `scripts/`, used by tests).
    - Outputs the resolved destination path cleanly on stdout and exits `0` on success, non-zero on validation/IO failure.
  - `README.md`: concise usage, commands (`status`, `refresh --dry-run`, `refresh --apply-restart`, `radio`, `schedule install`), global CLI install/uninstall instructions.

- [ ] **Step 1: Write failing tests in `tests/test_global_launcher.py`**

```python
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _run_ps(script: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
        cwd=str(cwd or _repo_root()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def test_install_script_copies_launcher_runs_from_arbitrary_cwd_and_uses_venv_python(tmp_path: Path):
    repo_root = _repo_root()
    script = repo_root / "scripts" / "install-global.ps1"
    target_dir = tmp_path / "global-scripts"
    target_dir.mkdir()
    foreign_cwd = tmp_path / "foreign-dir"
    foreign_cwd.mkdir()

    install_proc = _run_ps(script, "-TargetDir", str(target_dir))
    assert install_proc.returncode == 0, install_proc.stderr + install_proc.stdout
    installed_exe = target_dir / "mochy-discover.exe"
    assert installed_exe.exists()

    # Re-install is idempotent (overwrites cleanly)
    reinstall_proc = _run_ps(script, "-TargetDir", str(target_dir))
    assert reinstall_proc.returncode == 0, reinstall_proc.stderr + reinstall_proc.stdout

    # Calling from unrelated cwd works cleanly and writes nothing to foreign_cwd
    ver_proc = subprocess.run(
        [str(installed_exe), "--version"],
        cwd=str(foreign_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert ver_proc.returncode == 0, ver_proc.stderr
    assert "mochy-discover 0.1.0" in ver_proc.stdout
    assert list(foreign_cwd.iterdir()) == []

    # Executed CLI keeps sys.executable inside repo .venv\Scripts (preserves pythonw.exe lookup)
    data_dir = tmp_path / "isolated-data"
    status_proc = subprocess.run(
        [str(installed_exe), "--data-dir", str(data_dir), "--ascii", "status"],
        cwd=str(foreign_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert status_proc.returncode == 0, status_proc.stderr + status_proc.stdout
    assert "Mochy Discover Status" in status_proc.stdout

    # Uninstall removes only mochy-discover.exe and is idempotent
    sibling = target_dir / "keep-me.txt"
    sibling.write_text("ok", encoding="utf-8")
    uninstall_proc = _run_ps(script, "-Uninstall", "-TargetDir", str(target_dir))
    assert uninstall_proc.returncode == 0, uninstall_proc.stderr + uninstall_proc.stdout
    assert not installed_exe.exists()
    assert sibling.exists()
    uninstall_again = _run_ps(script, "-Uninstall", "-TargetDir", str(target_dir))
    assert uninstall_again.returncode == 0


def test_install_script_fails_cleanly_when_venv_launcher_missing(tmp_path: Path):
    script = _repo_root() / "scripts" / "install-global.ps1"
    fake_repo = tmp_path / "empty-repo"
    fake_repo.mkdir()
    target_dir = tmp_path / "scripts"
    target_dir.mkdir()

    proc = _run_ps(script, "-RepoRoot", str(fake_repo), "-TargetDir", str(target_dir))
    assert proc.returncode != 0
    assert not (target_dir / "mochy-discover.exe").exists()


def test_copied_launcher_runs_without_global_python_on_path_and_keeps_venv_shebang(tmp_path: Path):
    venv_exe = _repo_root() / ".venv" / "Scripts" / "mochy-discover.exe"
    if not venv_exe.exists():
        pytest.skip(".venv launcher not present")
    target_dir = tmp_path / "bin"
    target_dir.mkdir()
    copied = target_dir / "mochy-discover.exe"
    shutil.copy2(venv_exe, copied)

    expected_py = str((_repo_root() / ".venv" / "Scripts" / "python.exe").resolve()).encode("utf-8").lower()
    raw = copied.read_bytes().lower()
    assert b"#!" + expected_py in raw

    # Strip global Python directories from PATH so only the embedded .venv interpreter can succeed
    stripped_path = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if "python" not in p.lower()
    )
    clean_env = {**os.environ, "PATH": stripped_path}

    proc = subprocess.run(
        [str(copied), "--data-dir", str(tmp_path / "data"), "config", "show"],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "mochy_library_path" in proc.stdout


def test_install_script_fails_when_target_dir_missing(tmp_path: Path):
    script = _repo_root() / "scripts" / "install-global.ps1"
    missing_dir = tmp_path / "does-not-exist"
    proc = _run_ps(script, "-TargetDir", str(missing_dir))
    assert proc.returncode != 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\pytest tests/test_global_launcher.py -v`
Expected: FAIL because `scripts/install-global.ps1` does not exist yet.

- [ ] **Step 3: Implement `scripts/install-global.ps1` and `README.md`**

`scripts/install-global.ps1` behavior:
- Declare `param([switch]$Uninstall, [string]$TargetDir = "", [string]$RepoRoot = "")` and set `$ErrorActionPreference = "Stop"`.
- Resolve `$RepoRoot` (default: parent of `$PSScriptRoot`).
- Source launcher path: `Join-Path $RepoRoot ".venv\Scripts\mochy-discover.exe"`, `.venv` Python path: `Join-Path $RepoRoot ".venv\Scripts\python.exe"`.
- Target directory resolution when `-TargetDir` is empty:
  1. Query `[Environment]::GetEnvironmentVariable("Path", "User")` split on `;` and normalized (trimmed trailing `\`).
  2. If `.venv\Scripts\python.exe` exists, query `sys.base_prefix` (`& $venvPy -c "import sys, pathlib; print(pathlib.Path(sys.base_prefix) / 'Scripts')"`) and pick it if it exists on disk and appears in `USER_PATH`.
  3. Otherwise pick the first entry in `USER_PATH` matching `*Python*\Scripts` whose directory exists on disk.
  4. If still empty (or explicitly specified `-TargetDir` does not exist), write error to stderr (`Write-Error`) and `exit 1`.
- When `-Uninstall` is set: if `Join-Path $TargetDir "mochy-discover.exe"` exists, remove it and print confirmation; otherwise print already-absent message and `exit 0`.
- When installing: verify source `mochy-discover.exe` exists (`exit 1` with clear message pointing to `pip install -e ".[dev]"` if missing), copy with `Copy-Item -Path $sourceExe -Destination $destExe -Force`, verify `Test-Path $destExe`, and print clear installed path + quick command hint.

`README.md`:
- Document what `mochy-discover` does, repository location (`C:\Users\Admin\mochy-discover`), global CLI install/uninstall (`.\scripts\install-global.ps1` / `-Uninstall`), and everyday commands (`mochy-discover status`, `mochy-discover refresh --dry-run`, `mochy-discover refresh --apply-restart`, `mochy-discover`, `mochy-discover radio`, `mochy-discover schedule install --time 07:30`).

- [ ] **Step 4: Run tests to verify everything passes**

Run:
- `.\.venv\Scripts\pytest tests/test_global_launcher.py -v` -> Expected: all 4 tests PASS.
- `.\.venv\Scripts\pytest -v -W error::RuntimeWarning` -> Expected: full suite PASS (all existing 86 tests + 4 new tests = 90 passed, 0 failures, 0 warnings).

- [ ] **Step 5: Commit scripts, README, and tests, then run real host install & verify from outside repo**

- Commit `scripts/install-global.ps1`, `README.md`, and `tests/test_global_launcher.py`.
- Run `.\scripts\install-global.ps1` in `C:\Users\Admin\mochy-discover`.
- Verify from `$env:TEMP`:
  - `(Get-Command mochy-discover).Source` resolves to `C:\Users\Admin\AppData\Local\Programs\Python\Python314\Scripts\mochy-discover.exe`.
  - `mochy-discover --version` outputs `mochy-discover 0.1.0`.
  - `mochy-discover --data-dir "$env:TEMP\mochy-global-smoke" --ascii status` succeeds (exit `0`, then remove temp dir). Confirm `Library.json` untouched.
