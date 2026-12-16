"""Safe Library.json I/O, Win32 instance.lock probe, reference-safe GC, and graceful restart."""

from __future__ import annotations

import ctypes
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mochy_discover.config import MANAGED_PLAYLIST_IDS
from mochy_discover.db import StateStore
from mochy_discover.models import (
    LibrarySong,
    LocalPlaylist,
    ManagedPlaylist,
    PlayEvent,
    SkipEvent,
)

# Win32 constants
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33
_ERROR_INSUFFICIENT_BUFFER = 122
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_WM_CLOSE = 0x0010
_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
_IME_WINDOW_TITLES = frozenset({"MSCTFIME UI", "Default IME"})
_IME_WINDOW_CLASSES = frozenset({"IME", "MSCTFIME UI"})

_BACKUP_NAME_RE = re.compile(r"^Library-(\d{8})-(\d{6})(?:-(\d+))?\.json$")
ARCHIVE_DAILY_PREFIX = "mochy-discover-archive-daily-"


@dataclass(slots=True)
class MochyStatus:
    """Observed runtime status of Mochy Desktop."""

    running: bool
    pid: int | None
    exe_path: Path | None
    lock_held: bool


@dataclass(slots=True)
class LibraryData:
    """Parsed Library.json snapshot alongside its preserved raw dictionary."""

    raw: dict[str, Any]
    songs: dict[str, LibrarySong]
    events: list[PlayEvent]
    skips: list[SkipEvent]
    playlists: list[LocalPlaylist]


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


@functools.lru_cache(maxsize=1)
def _win32_apis() -> tuple[Any, Any, Any]:
    """Lazily bind private kernel32/user32 handles with explicit argtypes."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    k32.LockFileEx.restype = wintypes.BOOL
    k32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    k32.UnlockFileEx.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    wndenumproc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u32.EnumWindows.argtypes = [wndenumproc, wintypes.LPARAM]
    u32.EnumWindows.restype = wintypes.BOOL
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowThreadProcessId.restype = wintypes.DWORD
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.PostMessageW.restype = wintypes.BOOL
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.IsWindowVisible.restype = wintypes.BOOL
    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetClassNameW.restype = ctypes.c_int

    return k32, u32, wndenumproc


def _probe_lock_held(lock_path: Path) -> bool:
    """Return True if an active OS exclusive lock is held on instance.lock."""
    if not lock_path.exists():
        return False

    if sys.platform == "win32":
        k32, _, _ = _win32_apis()
        share_all = _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
        handle = k32.CreateFileW(
            str(lock_path),
            _GENERIC_READ,
            share_all,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            return err == _ERROR_SHARING_VIOLATION
        try:
            ov = _Overlapped()
            flags = _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY
            # Probe full 64-bit range so locks on byte 0 or any subrange collide.
            acquired = k32.LockFileEx(
                handle, flags, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(ov)
            )
            if acquired:
                k32.UnlockFileEx(handle, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(ov))
                return False
            return ctypes.get_last_error() == _ERROR_LOCK_VIOLATION
        finally:
            k32.CloseHandle(handle)

    import fcntl

    with lock_path.open("rb") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return False


def _read_pid_from_addr(addr_path: Path) -> int | None:
    """Read Mochy PID from line 3 of instance.addr if present and valid."""
    if not addr_path.exists():
        return None
    try:
        lines = addr_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if len(lines) < 3:
        return None
    raw_pid = lines[2].strip()
    if not raw_pid.isdigit():
        return None
    pid = int(raw_pid)
    return pid if pid > 0 else None


def _resolve_pid_exe(pid: int) -> Path | None:
    """Resolve the executable path of a running Windows process PID."""
    if sys.platform != "win32":
        return None
    k32, _, _ = _win32_apis()
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf_size = 1024
        while buf_size <= 32768:
            buf = ctypes.create_unicode_buffer(buf_size)
            length = wintypes.DWORD(buf_size)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(length)):
                return Path(buf.value) if buf.value else None
            if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER:
                return None
            buf_size *= 2
        return None
    finally:
        k32.CloseHandle(handle)


def _post_wm_close_to_pid(pid: int) -> bool:
    """Post WM_CLOSE to top-level windows belonging to pid."""
    if sys.platform != "win32":
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            return False

    _, u32, wndenumproc = _win32_apis()
    candidates: list[tuple[int, bool, str]] = []

    def _collect_window(hwnd: int, _lparam: int) -> bool:
        win_pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if int(win_pid.value) != pid:
            return True
        title_buf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(hwnd, title_buf, 256)
        class_buf = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(hwnd, class_buf, 128)
        title = title_buf.value
        class_name = class_buf.value
        if title in _IME_WINDOW_TITLES or class_name in _IME_WINDOW_CLASSES:
            return True
        candidates.append((hwnd, bool(u32.IsWindowVisible(hwnd)), title))
        return True

    callback = wndenumproc(_collect_window)
    u32.EnumWindows(callback, 0)
    if not candidates:
        return False

    preferred = [
        hwnd for hwnd, visible, title in candidates if visible or "mochy" in title.lower()
    ]
    targets = preferred if preferred else [hwnd for hwnd, _, _ in candidates]
    posted = False
    for hwnd in targets:
        if u32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
            posted = True
    return posted


def _terminate_pid(pid: int) -> bool:
    """Forcefully terminate pid (used only when --force is explicitly requested)."""
    if sys.platform != "win32":
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except OSError:
            return False

    k32, _, _ = _win32_apis()
    handle = k32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
    if not handle:
        handle = k32.OpenProcess(_PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        if not k32.TerminateProcess(handle, 1):
            return False
        k32.WaitForSingleObject(handle, 3000)
        return True
    finally:
        k32.CloseHandle(handle)


def probe_mochy_status(mochy_dir: Path, saved_exe: Path | None = None) -> MochyStatus:
    """Probe Mochy Desktop's OS lock, PID, and executable path safely."""
    base_dir = Path(mochy_dir)
    lock_held = _probe_lock_held(base_dir / "instance.lock")
    if not lock_held:
        # Ignore stale instance.addr left behind after an unclean exit.
        return MochyStatus(
            running=False,
            pid=None,
            exe_path=saved_exe,
            lock_held=False,
        )

    pid = _read_pid_from_addr(base_dir / "instance.addr")
    resolved_exe = _resolve_pid_exe(pid) if pid is not None else None
    return MochyStatus(
        running=True,
        pid=pid,
        exe_path=resolved_exe if resolved_exe is not None else saved_exe,
        lock_held=True,
    )


def load_library(library_path: Path) -> LibraryData:
    """Read and parse Mochy's Library.json into typed models plus preserved raw dict."""
    path = Path(library_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(raw).__name__}")

    songs = {
        str(k): LibrarySong.from_mochy_dict(v)
        for k, v in (raw.get("songs") or {}).items()
    }
    events = [PlayEvent.from_mochy_dict(ev) for ev in (raw.get("events") or [])]
    skips = [SkipEvent.from_mochy_dict(sk) for sk in (raw.get("skips") or [])]
    playlists = [LocalPlaylist.from_mochy_dict(pl) for pl in (raw.get("playlists") or [])]
    return LibraryData(
        raw=raw,
        songs=songs,
        events=events,
        skips=skips,
        playlists=playlists,
    )


def _backup_sort_key(path: Path) -> tuple[int, str, str, int, int, str]:
    """Order backups chronologically so oldest backups are rotated out first."""
    match = _BACKUP_NAME_RE.match(path.name)
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    if match:
        date_part, time_part, seq_part = match.groups()
        seq = int(seq_part) if seq_part is not None else 0
        return (1, date_part, time_part, seq, mtime_ns, path.name)
    return (0, "", "", 0, mtime_ns, path.name)


def _backup_and_rotate(library_path: Path, backup_dir: Path, max_backups: int) -> Path:
    """Copy Library.json into backup_dir and retain only the newest max_backups files."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    existing_for_stamp = list(backup_dir.glob(f"Library-{stamp}*.json"))
    if not existing_for_stamp:
        backup_path = backup_dir / f"Library-{stamp}.json"
    else:
        max_seq = 0
        for candidate in existing_for_stamp:
            m = _BACKUP_NAME_RE.match(candidate.name)
            if m and m.group(3) is not None:
                max_seq = max(max_seq, int(m.group(3)))
        seq = max_seq + 1
        while (backup_dir / f"Library-{stamp}-{seq:03d}.json").exists():
            seq += 1
        backup_path = backup_dir / f"Library-{stamp}-{seq:03d}.json"

    # copyfile preserves fresh backup creation mtime rather than copying source mtime.
    shutil.copyfile(library_path, backup_path)

    backups = sorted(backup_dir.glob("Library-*.json"), key=_backup_sort_key)
    keep = max(0, max_backups)
    excess = len(backups) - keep
    if excess > 0:
        for old_backup in backups[:excess]:
            old_backup.unlink(missing_ok=True)
    return backup_path


def _extract_song_ids_from_playlist_collection(collection: Any) -> set[str]:
    """Extract referenced song IDs from playlists or mirrored playlist collections."""
    refs: set[str] = set()
    if isinstance(collection, list):
        for entry in collection:
            if isinstance(entry, dict):
                for sid in entry.get("songIds") or []:
                    refs.add(str(sid))
                if entry.get("songId"):
                    refs.add(str(entry["songId"]))
            elif isinstance(entry, str):
                refs.add(entry)
    elif isinstance(collection, dict):
        for value in collection.values():
            if isinstance(value, dict) and "songIds" in value:
                for sid in value.get("songIds") or []:
                    refs.add(str(sid))
            elif isinstance(value, list):
                refs.update(str(item) for item in value if isinstance(item, str))
    return refs


def _collect_referenced_song_ids(raw: dict[str, Any]) -> set[str]:
    """Collect all song IDs referenced anywhere in playlists, mirrored, events, journal, or queue."""
    refs: set[str] = set()
    refs.update(_extract_song_ids_from_playlist_collection(raw.get("playlists")))
    refs.update(_extract_song_ids_from_playlist_collection(raw.get("mirrored")))

    for ev in raw.get("events") or []:
        if isinstance(ev, dict) and ev.get("songId"):
            refs.add(str(ev["songId"]))

    for entry in raw.get("journal") or []:
        if isinstance(entry, dict) and entry.get("songId"):
            refs.add(str(entry["songId"]))

    session = raw.get("session")
    if isinstance(session, dict):
        for q_item in session.get("queue") or []:
            if isinstance(q_item, dict):
                sid = q_item.get("id") or q_item.get("songId")
                if sid:
                    refs.add(str(sid))
            elif isinstance(q_item, str):
                refs.add(q_item)

    return refs


def _is_uninteracted_song(entry: Any) -> bool:
    """Return True only if a Library.json song entry has zero recorded user engagement."""
    if not isinstance(entry, dict):
        return False
    return (
        int(entry.get("playCount") or 0) == 0
        and entry.get("likedAt") is None
        and entry.get("lastPlayedAt") is None
        and int(entry.get("listenedMs") or 0) == 0
    )


def _replace_managed_playlists(
    existing_playlists: list[Any],
    incoming_playlists: list[ManagedPlaylist],
    now_ms: int,
) -> tuple[list[Any], int]:
    """Replace managed playlist slots in place while preserving all user playlists."""
    managed_slot_ids = set(MANAGED_PLAYLIST_IDS) | {pl.id for pl in incoming_playlists}
    incoming_dicts = {
        pl.id: LocalPlaylist(
            id=pl.id,
            name=pl.name,
            created_at=int(pl.generated_at_ms) or now_ms,
            song_ids=[track.song.id for track in pl.tracks],
            is_pinned=True,
            cover=pl.cover,
            description=pl.description,
        ).to_mochy_dict()
        for pl in incoming_playlists
    }

    updated: list[Any] = []
    emitted_ids: set[str] = set()
    removed_count = 0

    for entry in existing_playlists:
        pid = str(entry.get("id")) if isinstance(entry, dict) and "id" in entry else None
        if pid is None or pid not in managed_slot_ids:
            updated.append(entry)
            continue
        if pid in incoming_dicts:
            if pid not in emitted_ids:
                updated.append(incoming_dicts[pid])
                emitted_ids.add(pid)
        else:
            removed_count += 1

    for pl in incoming_playlists:
        if pl.id not in emitted_ids:
            updated.append(incoming_dicts[pl.id])
            emitted_ids.add(pl.id)

    return updated, removed_count


def _archive_previous_daily_if_changed(
    existing_playlists: list[Any],
    incoming_playlists: list[ManagedPlaylist],
    now_ms: int,
    daily_archive_keep: int,
) -> tuple[dict[str, Any] | None, int]:
    """Snapshot the outgoing Discover Daily playlist as an unpinned archive if tracks changed."""
    if daily_archive_keep <= 0:
        return None, 0

    daily_id = MANAGED_PLAYLIST_IDS[0]
    incoming_daily = next((pl for pl in incoming_playlists if pl.id == daily_id), None)
    if incoming_daily is None:
        return None, 0

    old_entry = next(
        (
            entry
            for entry in existing_playlists
            if isinstance(entry, dict) and str(entry.get("id") or "") == daily_id
        ),
        None,
    )
    if old_entry is None:
        return None, 0

    old_song_ids = old_entry.get("songIds")
    if not isinstance(old_song_ids, list) or not old_song_ids:
        return None, 0

    old_ids_str = [str(s) for s in old_song_ids]
    new_ids_str = [track.song.id for track in incoming_daily.tracks]
    if old_ids_str == new_ids_str:
        return None, 0

    ts_ms = int(old_entry.get("createdAt") or 0) or now_ms
    dt = datetime.fromtimestamp(ts_ms / 1000)

    existing_ids = {
        str(entry.get("id"))
        for entry in existing_playlists
        if isinstance(entry, dict) and entry.get("id") is not None
    }
    base_id = f"{ARCHIVE_DAILY_PREFIX}{dt.strftime('%Y%m%d-%H%M%S')}"
    archive_id = base_id
    if archive_id in existing_ids:
        seq = 1
        while f"{base_id}-{seq:03d}" in existing_ids:
            seq += 1
        archive_id = f"{base_id}-{seq:03d}"

    existing_archive_names = {
        str(entry.get("name") or "")
        for entry in existing_playlists
        if isinstance(entry, dict)
        and str(entry.get("id") or "").startswith(ARCHIVE_DAILY_PREFIX)
    }
    base_name = f"Discover Daily ({dt.strftime('%d/%m')})"
    if base_name not in existing_archive_names:
        archive_name = base_name
    else:
        time_name = f"Discover Daily ({dt.strftime('%d/%m %H:%M')})"
        if time_name not in existing_archive_names:
            archive_name = time_name
        else:
            suffix = 2
            while f"{time_name} #{suffix}" in existing_archive_names:
                suffix += 1
            archive_name = f"{time_name} #{suffix}"

    archived = LocalPlaylist(
        id=archive_id,
        name=archive_name,
        created_at=ts_ms,
        song_ids=old_ids_str,
        is_pinned=False,
        cover=old_entry.get("cover") or "bl",
        description=old_entry.get("description") or "Lưu trữ từ Discover Daily",
    ).to_mochy_dict()
    return archived, 1


def _rotate_daily_archives(playlists: list[Any], daily_archive_keep: int) -> list[Any]:
    """Keep active/user playlists first and retain only the newest daily_archive_keep archives."""
    non_archives: list[Any] = []
    archives: list[dict[str, Any]] = []
    for entry in playlists:
        if isinstance(entry, dict) and str(entry.get("id") or "").startswith(
            ARCHIVE_DAILY_PREFIX
        ):
            archives.append(entry)
        else:
            non_archives.append(entry)

    archives.sort(
        key=lambda e: (int(e.get("createdAt") or 0), str(e.get("id") or "")),
        reverse=True,
    )
    keep = max(0, int(daily_archive_keep))
    return non_archives + archives[:keep]


def write_managed_playlists(
    library_path: Path,
    backup_dir: Path,
    store: StateStore,
    playlists: list[ManagedPlaylist],
    max_backups: int = 10,
    *,
    daily_archive_keep: int = 14,
) -> dict[str, int]:
    """Safely update managed playlists in Library.json with backup rotation and reference-safe GC."""
    lib_path = Path(library_path)
    raw = json.loads(lib_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {lib_path}, got {type(raw).__name__}")

    _backup_and_rotate(lib_path, Path(backup_dir), max_backups)

    now_ms = int(time.time() * 1000)
    existing_playlists = list(raw.get("playlists") or [])
    archived_entry, archived_playlists = _archive_previous_daily_if_changed(
        existing_playlists, playlists, now_ms, daily_archive_keep
    )
    updated_playlists, removed_playlists = _replace_managed_playlists(
        existing_playlists, playlists, now_ms
    )
    if archived_entry is not None:
        updated_playlists.append(archived_entry)
    raw["playlists"] = _rotate_daily_archives(updated_playlists, daily_archive_keep)

    raw_songs = raw.get("songs")
    if not isinstance(raw_songs, dict):
        raw_songs = {}
        raw["songs"] = raw_songs

    known_injected = store.all_injected_song_ids()
    newly_injected: list[str] = []
    newly_injected_set: set[str] = set()
    kept_injected: list[str] = []
    kept_injected_set: set[str] = set()

    for pl in playlists:
        for ranked_track in pl.tracks:
            song_item = ranked_track.song
            vid = song_item.id
            if vid not in raw_songs:
                raw_songs[vid] = LibrarySong(
                    id=vid,
                    item=song_item,
                    liked_at=None,
                    last_played_at=None,
                    play_count=0,
                    listened_ms=0,
                ).to_mochy_dict()
                if vid not in newly_injected_set:
                    newly_injected.append(vid)
                    newly_injected_set.add(vid)
            elif vid in known_injected and vid not in kept_injected_set:
                kept_injected.append(vid)
                kept_injected_set.add(vid)

    referenced_ids = _collect_referenced_song_ids(raw)
    pruned_ids: list[str] = []
    for vid in sorted(known_injected):
        if vid in raw_songs and vid not in referenced_ids and _is_uninteracted_song(raw_songs[vid]):
            del raw_songs[vid]
            pruned_ids.append(vid)

    serialized = json.dumps(raw, ensure_ascii=False, indent=2)
    roundtrip = json.loads(serialized)
    if (
        not isinstance(roundtrip, dict)
        or "songs" not in roundtrip
        or "playlists" not in roundtrip
    ):
        raise ValueError("Serialized Library.json failed round-trip validation")

    tmp_path = lib_path.with_name(f"{lib_path.name}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, lib_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if newly_injected or kept_injected:
        store.record_injected_songs(newly_injected + kept_injected, now_ms)
    if pruned_ids:
        store.remove_injected_songs(pruned_ids)

    return {
        "written_playlists": len(playlists),
        "added_songs": len(newly_injected),
        "pruned_songs": len(pruned_ids),
        "removed_playlists": removed_playlists,
        "archived_playlists": archived_playlists,
    }


def _poll_until_unlocked(
    mochy_dir: Path,
    saved_exe: Path | None,
    wait_secs: float,
    *,
    initial_status: MochyStatus | None = None,
) -> MochyStatus:
    """Poll probe_mochy_status until instance.lock is released or wait_secs expires."""
    status = (
        initial_status
        if initial_status is not None
        else probe_mochy_status(mochy_dir, saved_exe=saved_exe)
    )
    deadline = time.monotonic() + max(0.0, wait_secs)
    while status.lock_held:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
        status = probe_mochy_status(mochy_dir, saved_exe=saved_exe)
    return status


def _launch_detached(exe_path: Path) -> None:
    """Start Mochy Desktop detached from the current console process."""
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [str(exe_path)],
        creationflags=creationflags,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def graceful_restart_apply(
    mochy_dir: Path,
    library_path: Path,
    backup_dir: Path,
    store: StateStore,
    playlists: list[ManagedPlaylist],
    saved_exe: Path | None,
    force: bool = False,
    wait_secs: float = 4.0,
    *,
    daily_archive_keep: int = 14,
) -> tuple[bool, str]:
    """Gracefully close Mochy (refusing force-kill on Close-to-Tray unless forced), write, and relaunch."""
    mochy_path = Path(mochy_dir)
    status = probe_mochy_status(mochy_path, saved_exe=saved_exe)
    was_running = status.lock_held
    exe_path = status.exe_path if status.exe_path is not None else saved_exe

    if was_running:
        pid = status.pid
        if pid is not None:
            _post_wm_close_to_pid(pid)

        status = _poll_until_unlocked(
            mochy_path, exe_path, wait_secs, initial_status=status
        )
        if status.exe_path is not None:
            exe_path = status.exe_path

        if status.lock_held:
            if not force:
                return (
                    False,
                    "Mochy vẫn đang giữ instance.lock sau khi gửi WM_CLOSE "
                    "(có thể do bật Close-to-Tray ẩn xuống khay hệ thống). "
                    "Không tự ý ép đóng tiến trình: hãy bấm chuột phải vào icon Mochy ở khay "
                    "hệ thống chọn Quit rồi chạy 'mochy-discover apply', hoặc tạm dừng nhạc "
                    "rồi chạy lại với '--restart --force'.",
                )

            if pid is not None:
                _terminate_pid(pid)
            status = _poll_until_unlocked(mochy_path, exe_path, max(2.0, wait_secs))
            if status.lock_held:
                return (
                    False,
                    "Không thể giải phóng instance.lock của Mochy ngay cả khi đã --force; "
                    "đã hủy ghi Library.json để bảo vệ dữ liệu.",
                )

    stats = write_managed_playlists(
        library_path,
        backup_dir,
        store,
        playlists,
        daily_archive_keep=daily_archive_keep,
    )
    summary = (
        f"Đã cập nhật {stats['written_playlists']} playlist "
        f"(+{stats['added_songs']} bài mới, -{stats['pruned_songs']} bài dọn rác)"
    )

    if was_running:
        if exe_path is not None:
            _launch_detached(exe_path)
            return (True, f"{summary} và đã mở lại Mochy ({exe_path.name}).")
        return (
            True,
            f"{summary}, nhưng không tìm thấy đường dẫn Mochy.exe để tự mở lại.",
        )

    return (True, f"{summary}.")
