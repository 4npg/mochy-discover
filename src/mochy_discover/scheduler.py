"""Windows Task Scheduler XML generation and schtasks.exe integration."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

TASK_DAILY = "MochyDiscoverDaily"
TASK_APPLY = "MochyDiscoverApplyStaged"
_TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def _normalize_daily_time(daily_time: str) -> str:
    """Validate and normalize HH:MM or HH:MM:SS into strict HH:MM:SS."""
    cleaned = daily_time.strip()
    parts = cleaned.split(":")
    if len(parts) == 2:
        hh_s, mm_s = parts
        ss_s = "00"
    elif len(parts) == 3:
        hh_s, mm_s, ss_s = parts
    else:
        raise ValueError(f"Invalid daily_time {daily_time!r}; expected HH:MM or HH:MM:SS.")

    if not all(p.isascii() and p.isdigit() for p in (hh_s, mm_s, ss_s)):
        raise ValueError(f"Invalid daily_time {daily_time!r}; expected numeric time parts.")

    hh, mm, ss = int(hh_s), int(mm_s), int(ss_s)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ValueError(f"Invalid daily_time {daily_time!r}; out-of-range hour/minute/second.")
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _resolve_pythonw_path() -> Path:
    """Locate pythonw.exe sibling of current Python executable, falling back to sys.executable."""
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.exists():
        return candidate
    return exe


def _build_task_xml(
    *,
    description: str,
    triggers_xml: str,
    pythonw_path: Path,
    arguments: str,
    execution_time_limit: str,
) -> str:
    """Render a UTF-16 Windows Task Scheduler 1.2 XML definition."""
    cmd_escaped = escape(str(Path(pythonw_path)))
    args_escaped = escape(arguments)
    desc_escaped = escape(description)

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{_TASK_XML_NS}">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{desc_escaped}</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        f"{triggers_xml}"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        f"    <ExecutionTimeLimit>{execution_time_limit}</ExecutionTimeLimit>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{cmd_escaped}</Command>\n"
        f"      <Arguments>{args_escaped}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def build_daily_task_xml(
    pythonw_path: Path, data_dir: Path, daily_time: str = "07:30"
) -> str:
    """Build Task Scheduler XML for MochyDiscoverDaily (AtLogOn +30s and daily calendar trigger)."""
    norm_time = _normalize_daily_time(daily_time)
    start_boundary = f"{date.today().isoformat()}T{norm_time}"
    triggers_xml = (
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Delay>PT30S</Delay>\n"
        "    </LogonTrigger>\n"
        "    <CalendarTrigger>\n"
        f"      <StartBoundary>{start_boundary}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "      <ScheduleByDay>\n"
        "        <DaysInterval>1</DaysInterval>\n"
        "      </ScheduleByDay>\n"
        "    </CalendarTrigger>\n"
    )
    arguments = f'-m mochy_discover.cli --data-dir "{Path(data_dir)}" refresh --if-due'
    return _build_task_xml(
        description="Run mochy-discover daily playlist refresh (idempotent).",
        triggers_xml=triggers_xml,
        pythonw_path=pythonw_path,
        arguments=arguments,
        execution_time_limit="PT10M",
    )


def build_apply_task_xml(pythonw_path: Path, data_dir: Path) -> str:
    """Build Task Scheduler XML for MochyDiscoverApplyStaged (every 30 minutes)."""
    start_boundary = f"{date.today().isoformat()}T00:00:00"
    triggers_xml = (
        "    <TimeTrigger>\n"
        f"      <StartBoundary>{start_boundary}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Repetition>\n"
        "        <Interval>PT30M</Interval>\n"
        "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
        "      </Repetition>\n"
        "    </TimeTrigger>\n"
    )
    arguments = f'-m mochy_discover.cli --data-dir "{Path(data_dir)}" apply --if-staged'
    return _build_task_xml(
        description="Apply staged mochy-discover playlists once Mochy Desktop closes.",
        triggers_xml=triggers_xml,
        pythonw_path=pythonw_path,
        arguments=arguments,
        execution_time_limit="PT5M",
    )


def _run_schtasks(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Execute schtasks.exe with captured text output."""
    return subprocess.run(
        ["schtasks.exe", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _format_proc_error(proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    return detail or f"schtasks.exe exited with code {proc.returncode}"


def install_tasks(data_dir: Path, daily_time: str = "07:30") -> tuple[bool, str]:
    """Register or update MochyDiscoverDaily and MochyDiscoverApplyStaged in Task Scheduler."""
    norm_time = _normalize_daily_time(daily_time)
    base_dir = Path(data_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    pythonw = _resolve_pythonw_path()

    task_specs = [
        (TASK_DAILY, build_daily_task_xml(pythonw, base_dir, daily_time=norm_time)),
        (TASK_APPLY, build_apply_task_xml(pythonw, base_dir)),
    ]

    created_tasks: list[str] = []
    for task_name, xml_content in task_specs:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-16",
                suffix=".xml",
                delete=False,
            ) as fh:
                fh.write(xml_content)
                tmp_path = Path(fh.name)
            proc = _run_schtasks(["/Create", "/TN", task_name, "/XML", str(tmp_path), "/F"])
            if proc.returncode != 0:
                err_msg = _format_proc_error(proc)
                rollback_failures: list[str] = []
                for prev_name in reversed(created_tasks):
                    rb_proc = _run_schtasks(["/Delete", "/TN", prev_name, "/F"])
                    if rb_proc.returncode != 0:
                        rollback_failures.append(
                            f"{prev_name}: {_format_proc_error(rb_proc)}"
                        )
                if rollback_failures:
                    return (
                        False,
                        f"Failed to install task {task_name}: {err_msg}. "
                        f"Rollback failed for {', '.join(rollback_failures)}.",
                    )
                if created_tasks:
                    return (
                        False,
                        f"Failed to install task {task_name}: {err_msg}. "
                        f"Rolled back {', '.join(created_tasks)}.",
                    )
                return (False, f"Failed to install task {task_name}: {err_msg}")
            created_tasks.append(task_name)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    return (
        True,
        f"Installed scheduled tasks {TASK_DAILY} (AtLogOn +30s & daily {norm_time}) "
        f"and {TASK_APPLY} (every 30 minutes).",
    )


def remove_tasks() -> tuple[bool, str]:
    """Remove MochyDiscoverDaily and MochyDiscoverApplyStaged from Task Scheduler."""
    removed: list[str] = []
    absent: list[str] = []
    errors: list[str] = []

    for task_name in (TASK_DAILY, TASK_APPLY):
        proc = _run_schtasks(["/Delete", "/TN", task_name, "/F"])
        if proc.returncode == 0:
            removed.append(task_name)
        else:
            err = _format_proc_error(proc)
            lowered = err.lower()
            if "cannot find" in lowered or "does not exist" in lowered:
                absent.append(task_name)
            else:
                errors.append(f"{task_name}: {err}")

    if errors:
        return (False, "Failed to remove scheduled task(s): " + "; ".join(errors))
    if removed:
        msg = f"Removed scheduled task(s): {', '.join(removed)}."
        if absent:
            msg += f" Already absent: {', '.join(absent)}."
        return (True, msg)
    return (True, "Scheduled tasks were already absent.")


def _parse_schtasks_list_output(stdout: str) -> dict[str, str]:
    """Parse `schtasks.exe /Query /FO LIST /V` key-value lines cleanly."""
    fields: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        if ":" not in raw_line:
            continue
        key, _, val = raw_line.partition(":")
        clean_key = key.strip().lower()
        if clean_key:
            fields[clean_key] = val.strip()
    return fields


def tasks_status() -> dict[str, dict[str, Any]]:
    """Query status of MochyDiscoverDaily and MochyDiscoverApplyStaged."""
    statuses: dict[str, dict[str, Any]] = {}
    for task_name in (TASK_DAILY, TASK_APPLY):
        proc = _run_schtasks(["/Query", "/TN", task_name, "/FO", "LIST", "/V"])
        if proc.returncode != 0:
            statuses[task_name] = {
                "installed": False,
                "status": "Not Installed",
                "next_run": None,
                "last_run": None,
                "last_result": None,
                "raw": _format_proc_error(proc),
            }
            continue

        fields = _parse_schtasks_list_output(proc.stdout or "")
        statuses[task_name] = {
            "installed": True,
            "status": fields.get("status") or "Installed",
            "next_run": fields.get("next run time"),
            "last_run": fields.get("last run time"),
            "last_result": fields.get("last result"),
            "raw": (proc.stdout or "").strip(),
        }
    return statuses
