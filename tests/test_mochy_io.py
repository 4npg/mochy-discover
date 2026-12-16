"""Tests for safe Library.json I/O, OS lock probe, reference-safe GC, and graceful restart (Task 2)."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import pytest

from mochy_discover.db import StateStore
from mochy_discover.mochy_io import (
    ARCHIVE_DAILY_PREFIX,
    MochyStatus,
    graceful_restart_apply,
    load_library,
    probe_mochy_status,
    write_managed_playlists,
)
from mochy_discover.models import ArtistRef, ManagedPlaylist, RankedTrack, SongItem


def _make_song_dict(
    video_id: str,
    title: str = "Track",
    artist_name: str = "Artist",
    *,
    play_count: int = 0,
    liked_at: int | None = None,
    last_played_at: int | None = None,
    listened_ms: int = 0,
) -> dict:
    return {
        "id": video_id,
        "item": {
            "id": video_id,
            "title": title,
            "artists": [{"name": artist_name, "id": None}],
            "album": None,
            "duration": 210,
            "thumbnail": f"https://img/{video_id}.jpg",
            "explicit": False,
            "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
        },
        "likedAt": liked_at,
        "lastPlayedAt": last_played_at,
        "playCount": play_count,
        "listenedMs": listened_ms,
    }


def _make_ranked(
    video_id: str,
    title: str = "New Track",
    artist_name: str = "New Artist",
    *,
    artist_id: str | None = None,
    album_null: bool = True,
) -> RankedTrack:
    from mochy_discover.models import AlbumRef

    song = SongItem(
        id=video_id,
        title=title,
        artists=[ArtistRef(name=artist_name, id=artist_id)],
        album=None if album_null else AlbumRef("Album", "MPREb_1"),
        duration=205,
        thumbnail=f"https://img/{video_id}.jpg",
        explicit=False,
        music_video_type="MUSIC_VIDEO_TYPE_ATV",
    )
    return RankedTrack(
        song=song,
        score=0.88,
        arm_id="cluster_1:2hop_deezer",
        layer="same_eco",
        cluster_id="cluster_1",
        reason="2-hop via seed",
        bpm=104.0,
        is_familiar=False,
    )


def test_load_library_parses_nullable_fields_and_missing_playtime(tmp_path: Path) -> None:
    lib_path = tmp_path / "Library.json"
    payload = {
        "songs": {
            "nullsong111": {
                "id": "nullsong111",
                "item": {
                    "id": "nullsong111",
                    "title": "Nullable Song",
                    "artists": [{"name": "Indie Artist", "id": None}],
                    "album": None,
                    "duration": None,
                    "thumbnail": "",
                    "explicit": False,
                    "musicVideoType": None,
                },
                "likedAt": None,
                "lastPlayedAt": None,
                "playCount": 0,
                "listenedMs": 0,
            }
        },
        "events": [
            {"songId": "nullsong111", "playedAt": 1797000001000},
            {"songId": "nullsong111", "playedAt": 1797000002000, "playTime": 140000},
        ],
        "skips": [
            {"songId": "nullsong111", "artists": ["Indie Artist"], "at": 1797000003000}
        ],
        "playlists": [
            {
                "id": "user-pl-1",
                "name": "My Mix",
                "createdAt": 1797000000000,
                "songIds": ["nullsong111"],
                "isPinned": False,
                "cover": "bl",
                "description": "Custom",
            }
        ],
        "futureField": {"v": 9},
    }
    lib_path.write_text(json.dumps(payload), encoding="utf-8")

    data = load_library(lib_path)

    assert data.raw["futureField"] == {"v": 9}
    assert "nullsong111" in data.songs
    song = data.songs["nullsong111"]
    assert song.item.album is None
    assert song.item.artists[0].id is None
    assert song.item.duration is None
    assert len(data.events) == 2
    assert data.events[0].play_time is None
    assert data.events[1].play_time == 140000
    assert len(data.skips) == 1
    assert data.skips[0].artists == ["Indie Artist"]
    assert len(data.playlists) == 1
    assert data.playlists[0].id == "user-pl-1"


def test_write_preserves_unknown_keys_and_user_playlists_and_runs_gc(tmp_path: Path) -> None:
    lib_path = tmp_path / "Mochy" / "Library.json"
    lib_path.parent.mkdir(parents=True, exist_ok=True)
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    now = 1_797_300_000_000
    # Mark previously injected songs in StateStore
    store.record_injected_songs(
        [
            "orphan11111",
            "played11111",
            "liked111111",
            "queued11111",
            "mirror11111",
            "event111111",
            "journl11111",
        ],
        now_ms=now - 86_400_000,
    )

    initial_raw = {
        "songs": {
            "dQw4w9WgXcQ": _make_song_dict("dQw4w9WgXcQ", "Familiar Hit", play_count=3, liked_at=1797200000000, last_played_at=1797250000000, listened_ms=600000),
            "usersong111": _make_song_dict("usersong111", "User Unplayed"),  # NOT in injected_songs
            "orphan11111": _make_song_dict("orphan11111", "Orphan Injected"),
            "played11111": _make_song_dict("played11111", "Played Injected", play_count=1, last_played_at=1797290000000, listened_ms=120000),
            "liked111111": _make_song_dict("liked111111", "Liked Injected", liked_at=1797290000000),
            "queued11111": _make_song_dict("queued11111", "Queued Injected"),
            "mirror11111": _make_song_dict("mirror11111", "Mirrored Injected"),
            "event111111": _make_song_dict("event111111", "Event Injected"),
            "journl11111": _make_song_dict("journl11111", "Journal Injected"),
        },
        "events": [
            {"songId": "dQw4w9WgXcQ", "playedAt": 1797250000000},  # missing playTime
            {"songId": "event111111", "playedAt": 1797251000000, "playTime": 50000},
        ],
        "skips": [{"songId": "skip1111111", "artists": ["A"], "at": 1797240000000}],
        "playlists": [
            {
                "id": "user-pl-1",
                "name": "My Favorites",
                "createdAt": 1797000000000,
                "songIds": ["dQw4w9WgXcQ"],
                "isPinned": False,
                "cover": "bl",
                "description": "Personal",
                "extraPlaylistKey": "keep-me",
            },
            {
                "id": "mochy-discover-daily",
                "name": "Old Discover Daily",
                "createdAt": 1797100000000,
                "songIds": ["orphan11111"],
                "isPinned": True,
                "cover": "bl",
                "description": "Old",
            },
            {
                "id": "mochy-discover-mix-3",
                "name": "Old Mix 3",
                "createdAt": 1797100000000,
                "songIds": ["orphan11111"],
                "isPinned": True,
                "cover": "bd",
                "description": "Retired mix",
            },
        ],
        "session": {
            "queue": [
                {"id": "queued11111", "title": "Queued Injected", "artists": [], "album": None, "duration": 200, "thumbnail": "", "explicit": False, "musicVideoType": None}
            ],
            "index": 0,
            "position": 12.5,
            "title": "Queue",
        },
        "settings": {"theme": "dark", "closeToTray": True},
        "journal": [{"seq": 1, "kind": "play", "songId": "journl11111", "at": 1797250000000}],
        "journalSeq": 42,
        "mirrored": [
            {
                "id": "link:phone:pl1",
                "deviceId": "phone",
                "deviceName": "Redmi Note 13 Pro",
                "name": "Phone Mix",
                "songIds": ["mirror11111"],
                "cover": "https://img/cover.jpg",
            }
        ],
        "shownMirrored": ["link:phone:pl1"],
        "lyricsOffsets": {"dQw4w9WgXcQ": -250},
        "futureField": {"v": 9},
    }
    original_text = json.dumps(initial_raw, ensure_ascii=False, indent=2)
    lib_path.write_text(original_text, encoding="utf-8")

    daily_pl = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new tracks",
        cover="bl",
        tracks=[_make_ranked("newvid11111", title="Đêm Nay", artist_name="Indie VN", artist_id=None, album_null=True)],
        generated_at_ms=now,
    )
    mix1_pl = ManagedPlaylist(
        id="mochy-discover-mix-1",
        name="Daily Mix 1 · V-Pop",
        description="V-Pop & Indie",
        cover="gt",
        tracks=[_make_ranked("dQw4w9WgXcQ", title="Familiar Hit", artist_name="Wren Evans")],
        generated_at_ms=now,
    )

    stats = write_managed_playlists(
        lib_path, backup_dir, store, [daily_pl, mix1_pl], daily_archive_keep=0
    )

    assert stats == {
        "written_playlists": 2,
        "added_songs": 1,
        "pruned_songs": 1,
        "removed_playlists": 1,
        "archived_playlists": 0,
    }

    raw_after = json.loads(lib_path.read_text(encoding="utf-8"))
    # Preserved unknown & Mochy internal top-level fields
    assert raw_after["futureField"] == {"v": 9}
    assert raw_after["events"] == initial_raw["events"]
    assert raw_after["skips"] == initial_raw["skips"]
    assert raw_after["settings"] == initial_raw["settings"]
    assert raw_after["session"] == initial_raw["session"]
    assert raw_after["journal"] == initial_raw["journal"]
    assert raw_after["journalSeq"] == 42
    assert raw_after["mirrored"] == initial_raw["mirrored"]
    assert raw_after["shownMirrored"] == initial_raw["shownMirrored"]
    assert raw_after["lyricsOffsets"] == initial_raw["lyricsOffsets"]

    # User playlist untouched; retired mix-3 removed; daily & mix-1 written pinned
    pl_ids = [p["id"] for p in raw_after["playlists"]]
    assert "user-pl-1" in pl_ids
    user_pl = next(p for p in raw_after["playlists"] if p["id"] == "user-pl-1")
    assert user_pl["extraPlaylistKey"] == "keep-me"
    assert "mochy-discover-mix-3" not in pl_ids
    assert "mochy-discover-daily" in pl_ids
    assert "mochy-discover-mix-1" in pl_ids
    daily_out = next(p for p in raw_after["playlists"] if p["id"] == "mochy-discover-daily")
    assert daily_out["isPinned"] is True
    assert daily_out["songIds"] == ["newvid11111"]

    # GC invariants
    assert "orphan11111" not in raw_after["songs"]
    assert "orphan11111" not in store.all_injected_song_ids()
    for must_keep in (
        "dQw4w9WgXcQ",
        "usersong111",
        "played11111",
        "liked111111",
        "queued11111",
        "mirror11111",
        "event111111",
        "journl11111",
    ):
        assert must_keep in raw_after["songs"]

    # Existing familiar song stats are never overwritten
    assert raw_after["songs"]["dQw4w9WgXcQ"]["playCount"] == 3
    assert raw_after["songs"]["dQw4w9WgXcQ"]["likedAt"] == 1797200000000
    assert "dQw4w9WgXcQ" not in store.all_injected_song_ids()

    # Newly inserted song has zeroed stats and nullable fields serialized properly
    new_song = raw_after["songs"]["newvid11111"]
    assert new_song["playCount"] == 0
    assert new_song["listenedMs"] == 0
    assert new_song["likedAt"] is None
    assert new_song["lastPlayedAt"] is None
    assert new_song["item"]["album"] is None
    assert new_song["item"]["artists"] == [{"name": "Indie VN", "id": None}]
    assert "newvid11111" in store.all_injected_song_ids()

    # Backup created with original content & no stray tmp file
    backups = list(backup_dir.glob("Library-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == original_text
    assert not lib_path.with_name("Library.json.tmp").exists()
    store.close()


def test_backup_rotation_keeps_at_most_max_backups(tmp_path: Path) -> None:
    lib_path = tmp_path / "Library.json"
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    lib_path.write_text(
        json.dumps({"songs": {}, "events": [], "skips": [], "playlists": []}),
        encoding="utf-8",
    )

    for i in range(12):
        pl = ManagedPlaylist(
            id="mochy-discover-daily",
            name=f"Discover Daily #{i}",
            description="25 new tracks",
            cover="bl",
            tracks=[_make_ranked(f"vid000000{i:02d}")],
            generated_at_ms=1_797_300_000_000 + i,
        )
        write_managed_playlists(lib_path, backup_dir, store, [pl], max_backups=10)

    backups = list(backup_dir.glob("Library-*.json"))
    assert len(backups) == 10
    contents = [b.read_text(encoding="utf-8") for b in backups]
    assert not any("Discover Daily #0\"" in c for c in contents)
    assert any("Discover Daily #10\"" in c for c in contents)
    store.close()


def test_lock_probe_does_not_false_positive_on_unlocked_existing_lockfile(tmp_path: Path) -> None:
    (tmp_path / "instance.lock").write_bytes(b"")
    (tmp_path / "instance.addr").write_text("9999\nstale\n999999\n", encoding="utf-8")

    status = probe_mochy_status(tmp_path)
    assert status.lock_held is False
    assert status.running is False
    assert status.pid is None
    assert status.exe_path is None

    saved = Path(r"C:\Apps\Mochy\Mochy.exe")
    status_with_saved = probe_mochy_status(tmp_path, saved_exe=saved)
    assert status_with_saved.lock_held is False
    assert status_with_saved.running is False
    assert status_with_saved.exe_path == saved


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 LockFileEx probe test requires Windows")
def test_lock_probe_detects_active_win32_exclusive_lock_and_resolves_pid_exe(tmp_path: Path) -> None:
    lock_file = tmp_path / "instance.lock"
    lock_file.write_bytes(b"")
    (tmp_path / "instance.addr").write_text(
        f"60278\ntokenhex\n{os.getpid()}\n", encoding="utf-8"
    )

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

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

    handle = k32.CreateFileW(
        str(lock_file),
        0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
        0x1 | 0x2 | 0x4,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        None,
        3,  # OPEN_EXISTING
        0x80,  # FILE_ATTRIBUTE_NORMAL
        None,
    )
    assert handle != wintypes.HANDLE(-1).value
    ov = _Overlapped()
    locked = k32.LockFileEx(handle, 0x1 | 0x2, 0, 1, 0, ctypes.byref(ov))
    assert locked

    try:
        status = probe_mochy_status(tmp_path)
        assert status.lock_held is True
        assert status.running is True
        assert status.pid == os.getpid()
        assert status.exe_path is not None
        expected_exes = {
            Path(sys.executable).resolve(),
            Path(getattr(sys, "_base_executable", sys.executable)).resolve(),
        }
        assert status.exe_path.resolve() in expected_exes
        assert status.exe_path.exists()
    finally:
        k32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
        k32.CloseHandle(handle)

    status_after = probe_mochy_status(tmp_path)
    assert status_after.lock_held is False
    assert status_after.running is False


def test_graceful_restart_refuses_force_kill_when_close_to_tray_holds_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mochy_dir = tmp_path / "Mochy"
    mochy_dir.mkdir()
    lib_path = mochy_dir / "Library.json"
    original_content = json.dumps({"songs": {}, "events": [], "skips": [], "playlists": []})
    lib_path.write_text(original_content, encoding="utf-8")
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    exe = Path(r"C:\Apps\Mochy\Mochy.exe")
    monkeypatch.setattr(
        "mochy_discover.mochy_io.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=True, pid=424242, exe_path=exe, lock_held=True
        ),
    )

    wm_close_pids: list[int] = []
    terminated_pids: list[int] = []
    popen_calls: list[list[str]] = []

    monkeypatch.setattr(
        "mochy_discover.mochy_io._post_wm_close_to_pid",
        lambda pid: wm_close_pids.append(pid) or True,
    )
    monkeypatch.setattr(
        "mochy_discover.mochy_io._terminate_pid",
        lambda pid: terminated_pids.append(pid) or True,
    )
    monkeypatch.setattr(
        "mochy_discover.mochy_io.subprocess.Popen",
        lambda cmd, **kw: popen_calls.append(list(cmd)),
    )

    daily = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new",
        cover="bl",
        tracks=[_make_ranked("newvid11111")],
        generated_at_ms=1_797_300_000_000,
    )

    ok, msg = graceful_restart_apply(
        mochy_dir,
        lib_path,
        backup_dir,
        store,
        [daily],
        saved_exe=None,
        force=False,
        wait_secs=0.05,
    )

    assert ok is False
    assert "Close-to-Tray" in msg
    assert wm_close_pids == [424242]
    assert terminated_pids == []
    assert popen_calls == []
    assert lib_path.read_text(encoding="utf-8") == original_content
    assert not backup_dir.exists() or list(backup_dir.glob("Library-*.json")) == []
    store.close()


def test_graceful_restart_applies_fresh_library_and_relaunches_detached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mochy_dir = tmp_path / "Mochy"
    mochy_dir.mkdir()
    lib_path = mochy_dir / "Library.json"
    lib_path.write_text(
        json.dumps({"songs": {}, "events": [], "skips": [], "playlists": []}),
        encoding="utf-8",
    )
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    exe = Path(r"C:\Apps\Mochy\Mochy.exe")
    probe_count = 0

    def fake_probe(_dir: Path, saved_exe: Path | None = None) -> MochyStatus:
        nonlocal probe_count
        probe_count += 1
        if probe_count <= 2:
            return MochyStatus(running=True, pid=5555, exe_path=exe, lock_held=True)
        return MochyStatus(running=False, pid=None, exe_path=saved_exe, lock_held=False)

    def fake_wm_close(pid: int) -> bool:
        assert pid == 5555
        # Simulate Mochy flushing a new play event to Library.json while exiting
        lib_path.write_text(
            json.dumps(
                {
                    "songs": {},
                    "events": [{"songId": "flushed1111", "playedAt": 1797300001000, "playTime": 90000}],
                    "skips": [],
                    "playlists": [],
                }
            ),
            encoding="utf-8",
        )
        return True

    popen_calls: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kwargs):
        popen_calls.append((list(cmd), kwargs))
        return object()

    monkeypatch.setattr("mochy_discover.mochy_io.probe_mochy_status", fake_probe)
    monkeypatch.setattr("mochy_discover.mochy_io._post_wm_close_to_pid", fake_wm_close)
    monkeypatch.setattr("mochy_discover.mochy_io.subprocess.Popen", fake_popen)

    daily = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new",
        cover="bl",
        tracks=[_make_ranked("newvid22222")],
        generated_at_ms=1_797_300_000_000,
    )

    ok, msg = graceful_restart_apply(
        mochy_dir,
        lib_path,
        backup_dir,
        store,
        [daily],
        saved_exe=None,
        force=False,
        wait_secs=0.5,
    )

    assert ok is True
    assert "Discover Daily" in msg or "mochy" in msg.lower()
    raw_after = json.loads(lib_path.read_text(encoding="utf-8"))
    # Fresh event flushed during Mochy shutdown is preserved
    assert raw_after["events"] == [
        {"songId": "flushed1111", "playedAt": 1797300001000, "playTime": 90000}
    ]
    assert [p["id"] for p in raw_after["playlists"]] == ["mochy-discover-daily"]
    assert "newvid22222" in raw_after["songs"]

    assert len(popen_calls) == 1
    cmd, kwargs = popen_calls[0]
    assert cmd == [str(exe)]
    if sys.platform == "win32":
        expected_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        assert (kwargs["creationflags"] & expected_flags) == expected_flags
    store.close()


def test_graceful_restart_force_terminates_only_when_force_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mochy_dir = tmp_path / "Mochy"
    mochy_dir.mkdir()
    lib_path = mochy_dir / "Library.json"
    lib_path.write_text(
        json.dumps({"songs": {}, "events": [], "skips": [], "playlists": []}),
        encoding="utf-8",
    )
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    exe = Path(r"C:\Apps\Mochy\Mochy.exe")
    terminated = False

    def fake_probe(_dir: Path, saved_exe: Path | None = None) -> MochyStatus:
        if not terminated:
            return MochyStatus(running=True, pid=7777, exe_path=exe, lock_held=True)
        return MochyStatus(running=False, pid=None, exe_path=saved_exe, lock_held=False)

    def fake_terminate(pid: int) -> bool:
        nonlocal terminated
        assert pid == 7777
        terminated = True
        return True

    popen_calls: list[list[str]] = []
    monkeypatch.setattr("mochy_discover.mochy_io.probe_mochy_status", fake_probe)
    monkeypatch.setattr("mochy_discover.mochy_io._post_wm_close_to_pid", lambda _pid: True)
    monkeypatch.setattr("mochy_discover.mochy_io._terminate_pid", fake_terminate)
    monkeypatch.setattr(
        "mochy_discover.mochy_io.subprocess.Popen",
        lambda cmd, **kw: popen_calls.append(list(cmd)),
    )

    daily = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new",
        cover="bl",
        tracks=[_make_ranked("newvid33333")],
        generated_at_ms=1_797_300_000_000,
    )

    ok, _ = graceful_restart_apply(
        mochy_dir,
        lib_path,
        backup_dir,
        store,
        [daily],
        saved_exe=None,
        force=True,
        wait_secs=0.05,
    )

    assert ok is True
    assert terminated is True
    assert popen_calls == [[str(exe)]]
    assert "newvid33333" in json.loads(lib_path.read_text(encoding="utf-8"))["songs"]
    store.close()


def test_graceful_restart_when_already_stopped_writes_without_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mochy_dir = tmp_path / "Mochy"
    mochy_dir.mkdir()
    lib_path = mochy_dir / "Library.json"
    lib_path.write_text(
        json.dumps({"songs": {}, "events": [], "skips": [], "playlists": []}),
        encoding="utf-8",
    )
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    monkeypatch.setattr(
        "mochy_discover.mochy_io.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    def fail_popen(*_args, **_kwargs):
        raise AssertionError("Popen must not be called when Mochy was not running")

    monkeypatch.setattr("mochy_discover.mochy_io.subprocess.Popen", fail_popen)

    daily = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new",
        cover="bl",
        tracks=[_make_ranked("newvid44444")],
        generated_at_ms=1_797_300_000_000,
    )

    ok, _ = graceful_restart_apply(
        mochy_dir,
        lib_path,
        backup_dir,
        store,
        [daily],
        saved_exe=Path(r"C:\Apps\Mochy\Mochy.exe"),
        force=False,
        wait_secs=0.05,
    )

    assert ok is True
    assert "newvid44444" in json.loads(lib_path.read_text(encoding="utf-8"))["songs"]
    store.close()


def test_write_managed_playlists_archives_old_daily_unpinned_and_skips_identical_reapply(
    tmp_path: Path,
) -> None:
    lib_path = tmp_path / "Library.json"
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    ts_morning = int(datetime(2026, 12, 16, 8, 30, 0).timestamp() * 1000)
    ts_noon = int(datetime(2026, 12, 16, 12, 45, 0).timestamp() * 1000)
    ts_afternoon = int(datetime(2026, 12, 16, 16, 0, 0).timestamp() * 1000)

    store.record_injected_songs(
        ["olddaily001", "olddaily002", "oldmix00001"],
        now_ms=ts_morning,
    )

    initial_raw = {
        "songs": {
            "olddaily001": _make_song_dict("olddaily001", "Old Daily 1"),
            "olddaily002": _make_song_dict("olddaily002", "Old Daily 2"),
            "oldmix00001": _make_song_dict("oldmix00001", "Old Mix 1"),
        },
        "events": [],
        "skips": [],
        "playlists": [
            {
                "id": "user-pl-1",
                "name": "User Favorites",
                "createdAt": ts_morning - 100_000,
                "songIds": [],
                "isPinned": False,
                "cover": "bl",
                "description": "User kept",
            },
            {
                "id": "mochy-discover-daily",
                "name": "Discover Daily",
                "createdAt": ts_morning,
                "songIds": ["olddaily001", "olddaily002"],
                "isPinned": True,
                "cover": "bl",
                "description": "Morning batch",
            },
            {
                "id": "mochy-discover-mix-1",
                "name": "Daily Mix 1",
                "createdAt": ts_morning,
                "songIds": ["oldmix00001"],
                "isPinned": True,
                "cover": "gt",
                "description": "Morning mix",
            },
        ],
    }
    lib_path.write_text(json.dumps(initial_raw, ensure_ascii=False, indent=2), encoding="utf-8")

    daily_noon = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="Noon batch",
        cover="bl",
        tracks=[_make_ranked("newdaily001", title="New Daily 1")],
        generated_at_ms=ts_noon,
    )
    mix1_noon = ManagedPlaylist(
        id="mochy-discover-mix-1",
        name="Daily Mix 1",
        description="Noon mix",
        cover="gt",
        tracks=[_make_ranked("newmix00001", title="New Mix 1")],
        generated_at_ms=ts_noon,
    )

    stats1 = write_managed_playlists(lib_path, backup_dir, store, [daily_noon, mix1_noon])
    assert stats1 == {
        "written_playlists": 2,
        "added_songs": 2,
        "pruned_songs": 1,
        "removed_playlists": 0,
        "archived_playlists": 1,
    }

    raw1 = json.loads(lib_path.read_text(encoding="utf-8"))
    archives1 = [p for p in raw1["playlists"] if p["id"].startswith(ARCHIVE_DAILY_PREFIX)]
    assert len(archives1) == 1
    assert not any("mix" in p["id"] and "archive" in p["id"] for p in raw1["playlists"])
    arch1 = archives1[0]
    assert arch1["isPinned"] is False
    assert arch1["songIds"] == ["olddaily001", "olddaily002"]
    assert arch1["name"] == "Discover Daily (16/12)"
    assert arch1["createdAt"] == ts_morning
    assert arch1["cover"] == "bl"
    assert arch1["description"] == "Morning batch"
    assert "olddaily001" in raw1["songs"]
    assert "olddaily002" in raw1["songs"]
    assert "oldmix00001" not in raw1["songs"]
    assert [p["id"] for p in raw1["playlists"] if not p["id"].startswith(ARCHIVE_DAILY_PREFIX)] == [
        "user-pl-1",
        "mochy-discover-daily",
        "mochy-discover-mix-1",
    ]

    # Re-applying identical Discover Daily songIds does NOT create a duplicate archive
    stats_same = write_managed_playlists(lib_path, backup_dir, store, [daily_noon, mix1_noon])
    assert stats_same["archived_playlists"] == 0
    raw_same = json.loads(lib_path.read_text(encoding="utf-8"))
    archives_same = [p for p in raw_same["playlists"] if p["id"].startswith(ARCHIVE_DAILY_PREFIX)]
    assert len(archives_same) == 1

    # Second refresh on the same calendar day disambiguates ID and display name (includes HH:MM)
    daily_afternoon = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="Afternoon batch",
        cover="bl",
        tracks=[_make_ranked("newdaily002", title="New Daily 2")],
        generated_at_ms=ts_afternoon,
    )
    stats2 = write_managed_playlists(lib_path, backup_dir, store, [daily_afternoon, mix1_noon])
    assert stats2["archived_playlists"] == 1
    raw2 = json.loads(lib_path.read_text(encoding="utf-8"))
    archives2 = [p for p in raw2["playlists"] if p["id"].startswith(ARCHIVE_DAILY_PREFIX)]
    assert len(archives2) == 2
    assert len({p["id"] for p in archives2}) == 2
    assert {p["name"] for p in archives2} == {
        "Discover Daily (16/12)",
        "Discover Daily (16/12 12:45)",
    }

    # Third refresh with exact same createdAt timestamp on mochy-discover-daily disambiguates ID (-001) & #2
    raw2_copy = dict(raw2)
    for p in raw2_copy["playlists"]:
        if p["id"] == "mochy-discover-daily":
            p["createdAt"] = ts_noon
    lib_path.write_text(json.dumps(raw2_copy, ensure_ascii=False, indent=2), encoding="utf-8")

    daily_evening = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="Evening batch",
        cover="bl",
        tracks=[_make_ranked("newdaily003", title="New Daily 3")],
        generated_at_ms=ts_afternoon + 3_600_000,
    )
    stats3 = write_managed_playlists(lib_path, backup_dir, store, [daily_evening, mix1_noon])
    assert stats3["archived_playlists"] == 1
    raw3 = json.loads(lib_path.read_text(encoding="utf-8"))
    archives3 = [p for p in raw3["playlists"] if p["id"].startswith(ARCHIVE_DAILY_PREFIX)]
    assert len(archives3) == 3
    assert len({p["id"] for p in archives3}) == 3
    assert any(p["id"].endswith("-001") for p in archives3)
    assert {p["name"] for p in archives3} == {
        "Discover Daily (16/12)",
        "Discover Daily (16/12 12:45)",
        "Discover Daily (16/12 12:45) #2",
    }
    store.close()


def test_write_managed_playlists_rotates_daily_archives_and_gc_prunes_evicted_songs(
    tmp_path: Path,
) -> None:
    lib_path = tmp_path / "Library.json"
    backup_dir = tmp_path / "backups"
    store = StateStore(tmp_path / "state.db")

    base_ts = int(datetime(2026, 12, 10, 9, 0, 0).timestamp() * 1000)
    day_ms = 86_400_000

    lib_path.write_text(
        json.dumps({"songs": {}, "events": [], "skips": [], "playlists": []}),
        encoding="utf-8",
    )

    # Initial Discover Daily (day 0) with one unplayed, one liked, and one played track
    day0 = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="Day 0",
        cover="bl",
        tracks=[
            _make_ranked("day0unplay0"),
            _make_ranked("day0liked00"),
            _make_ranked("day0played0"),
        ],
        generated_at_ms=base_ts,
    )
    write_managed_playlists(lib_path, backup_dir, store, [day0], daily_archive_keep=2)

    # Simulate user liking day0liked00 and playing day0played0 inside Library.json
    raw_mid = json.loads(lib_path.read_text(encoding="utf-8"))
    raw_mid["songs"]["day0liked00"]["likedAt"] = base_ts + 1000
    raw_mid["songs"]["day0played0"]["playCount"] = 1
    raw_mid["songs"]["day0played0"]["lastPlayedAt"] = base_ts + 2000
    raw_mid["songs"]["day0played0"]["listenedMs"] = 90_000
    lib_path.write_text(json.dumps(raw_mid, ensure_ascii=False, indent=2), encoding="utf-8")

    # Apply 4 distinct Discover Daily rotations (archiving day 0, day 1, day 2, day 3)
    for idx in range(1, 5):
        pl = ManagedPlaylist(
            id="mochy-discover-daily",
            name="Discover Daily",
            description=f"Day {idx}",
            cover="bl",
            tracks=[_make_ranked(f"day{idx}unplay0")],
            generated_at_ms=base_ts + idx * day_ms,
        )
        write_managed_playlists(lib_path, backup_dir, store, [pl], daily_archive_keep=2)

    raw_final = json.loads(lib_path.read_text(encoding="utf-8"))
    archives = [p for p in raw_final["playlists"] if p["id"].startswith(ARCHIVE_DAILY_PREFIX)]
    # Only the 2 newest archives (day 3 and day 2) are retained, ordered newest-first
    assert len(archives) == 2
    assert [a["songIds"] for a in archives] == [["day3unplay0"], ["day2unplay0"]]
    assert archives[0]["createdAt"] > archives[1]["createdAt"]

    # Active daily + retained archives' unplayed songs remain
    assert "day4unplay0" in raw_final["songs"]
    assert "day3unplay0" in raw_final["songs"]
    assert "day2unplay0" in raw_final["songs"]

    # Unplayed songs belonging only to evicted archives (day 0, day 1) are GC-pruned
    assert "day0unplay0" not in raw_final["songs"]
    assert "day1unplay0" not in raw_final["songs"]
    assert "day0unplay0" not in store.all_injected_song_ids()
    assert "day1unplay0" not in store.all_injected_song_ids()

    # Liked and played songs from evicted day 0 archive are still preserved
    assert "day0liked00" in raw_final["songs"]
    assert "day0played0" in raw_final["songs"]
    store.close()


def test_graceful_restart_apply_forwards_daily_archive_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mochy_dir = tmp_path / "Mochy"
    mochy_dir.mkdir()
    lib_path = mochy_dir / "Library.json"
    store = StateStore(tmp_path / "state.db")
    backup_dir = tmp_path / "backups"

    store.record_injected_songs(["olddaily999"], now_ms=1_797_000_000_000)
    lib_path.write_text(
        json.dumps(
            {
                "songs": {"olddaily999": _make_song_dict("olddaily999")},
                "events": [],
                "skips": [],
                "playlists": [
                    {
                        "id": "mochy-discover-daily",
                        "name": "Discover Daily",
                        "createdAt": 1_797_000_000_000,
                        "songIds": ["olddaily999"],
                        "isPinned": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "mochy_discover.mochy_io.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    daily = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="Fresh",
        cover="bl",
        tracks=[_make_ranked("newdaily999")],
        generated_at_ms=1_797_300_000_000,
    )
    ok, _ = graceful_restart_apply(
        mochy_dir,
        lib_path,
        backup_dir,
        store,
        [daily],
        saved_exe=None,
        daily_archive_keep=0,
    )

    assert ok is True
    raw_after = json.loads(lib_path.read_text(encoding="utf-8"))
    assert not any(p["id"].startswith(ARCHIVE_DAILY_PREFIX) for p in raw_after["playlists"])
    assert "olddaily999" not in raw_after["songs"]
    store.close()
