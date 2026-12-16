from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _run_ps(
    script: Path, *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
        cwd=str(cwd or _repo_root()),
        env=env,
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

    # Executed CLI works end-to-end with isolated data dir from foreign_cwd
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
    assert proc.returncode == 1
    assert ".venv" in (proc.stderr + proc.stdout)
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
    assert (b"#!" + expected_py in raw) or (b'#!"' + expected_py + b'"' in raw)

    # Strip Python directories from PATH so only the embedded .venv interpreter can succeed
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
    assert proc.returncode == 1
    assert "Target directory does not exist" in (proc.stderr + proc.stdout)


def test_install_script_autodetects_user_path_scripts_and_fails_when_absent(tmp_path: Path):
    script = _repo_root() / "scripts" / "install-global.ps1"
    py_root = tmp_path / "CustomPython314"
    fallback_scripts = py_root / "Scripts"
    fallback_scripts.mkdir(parents=True)
    (py_root / "python.exe").write_text("", encoding="utf-8")

    # Decoy *Python*\Scripts without a sibling python.exe must be ignored
    decoy_scripts = tmp_path / "DecoyPython" / "Scripts"
    decoy_scripts.mkdir(parents=True)

    # Fails cleanly when User PATH has no Python Scripts candidate
    empty_proc = _run_ps(script, "-UserPathOverride", "")
    assert empty_proc.returncode == 1
    assert "Python Scripts" in (empty_proc.stderr + empty_proc.stdout)

    unrelated_dir = tmp_path / "other" / "bin"
    unrelated_dir.mkdir(parents=True)
    miss_proc = _run_ps(script, "-UserPathOverride", f"{unrelated_dir};{decoy_scripts}")
    assert miss_proc.returncode == 1

    # Auto-detects matching *Python*\Scripts entry via %ENV_VAR% expansion when sibling python.exe exists
    custom_env = {**os.environ, "MOCHY_TEST_CUSTOM": str(tmp_path)}
    env_entry = r"%MOCHY_TEST_CUSTOM%\CustomPython314\Scripts"
    install_proc = _run_ps(
        script,
        "-UserPathOverride",
        f"{unrelated_dir};{decoy_scripts};{env_entry}",
        env=custom_env,
    )
    assert install_proc.returncode == 0, install_proc.stderr + install_proc.stdout
    installed = fallback_scripts / "mochy-discover.exe"
    assert installed.exists()
    assert not (decoy_scripts / "mochy-discover.exe").exists()

    uninstall_proc = _run_ps(script, "-Uninstall", "-UserPathOverride", env_entry, env=custom_env)
    assert uninstall_proc.returncode == 0, uninstall_proc.stderr + uninstall_proc.stdout
    assert not installed.exists()


def test_copied_launcher_runtime_sys_executable_and_scheduler_pythonw_stay_in_venv(tmp_path: Path):
    import json

    venv_exe = _repo_root() / ".venv" / "Scripts" / "mochy-discover.exe"
    if not venv_exe.exists():
        pytest.skip(".venv launcher not present")
    target_dir = tmp_path / "bin"
    target_dir.mkdir()
    copied = target_dir / "mochy-discover.exe"
    shutil.copy2(venv_exe, copied)

    probe_dir = tmp_path / "probe_site"
    probe_dir.mkdir()
    probe_out = tmp_path / "probe.json"
    (probe_dir / "sitecustomize.py").write_text(
        "import json, os, pathlib, sys\n"
        "from mochy_discover.scheduler import _resolve_pythonw_path\n"
        "out = os.environ.get('MOCHY_LAUNCHER_PROBE_OUT')\n"
        "if out:\n"
        "    pathlib.Path(out).write_text(\n"
        "        json.dumps({'exe': sys.executable, 'pythonw': str(_resolve_pythonw_path())}),\n"
        "        encoding='utf-8',\n"
        "    )\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "PYTHONPATH": str(probe_dir),
        "MOCHY_LAUNCHER_PROBE_OUT": str(probe_out),
    }
    proc = subprocess.run(
        [str(copied), "--version"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(probe_out.read_text(encoding="utf-8"))
    expected_scripts = (_repo_root() / ".venv" / "Scripts").resolve()
    assert Path(data["exe"]).resolve() == expected_scripts / "python.exe"
    assert Path(data["pythonw"]).resolve() == expected_scripts / "pythonw.exe"


def test_install_script_resolves_relative_target_dir_against_powershell_pwd(tmp_path: Path):
    script = _repo_root() / "scripts" / "install-global.ps1"
    subdir = tmp_path / "ps-cwd"
    rel_target = subdir / "rel-bin"
    rel_target.mkdir(parents=True)

    # Start powershell in tmp_path (.NET CurrentDirectory == tmp_path), then Set-Location into subdir
    ps_cmd = (
        f"Set-Location -LiteralPath '{subdir}'; "
        f"& '{script}' -TargetDir '.\\rel-bin'; "
        "exit $LASTEXITCODE"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert (rel_target / "mochy-discover.exe").exists()
    assert not (tmp_path / "rel-bin" / "mochy-discover.exe").exists()
