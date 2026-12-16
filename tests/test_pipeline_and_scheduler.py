"""Tests for Stage 5 pipeline orchestrator and Windows Task Scheduler integration (Task 8)."""

from __future__ import annotations

import json
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from mochy_discover.clients.itunes import ITunesSearchResult
from mochy_discover.config import MANAGED_PLAYLIST_IDS, AppConfig, save_config
from mochy_discover.db import StateStore
from mochy_discover.engine.pipeline import (
    RefreshResult,
    run_apply_staged,
    run_play_playlist,
    run_refresh,
    run_smart_radio,
)
from mochy_discover.mochy_io import MochyStatus
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    ManagedPlaylist,
    RankedTrack,
    SongItem,
)
from mochy_discover.scheduler import (
    TASK_APPLY,
    TASK_DAILY,
    build_apply_task_xml,
    build_daily_task_xml,
    install_tasks,
    remove_tasks,
    tasks_status,
)


def _song(
    video_id: str,
    title: str,
    artist: str = "Indie Artist",
    *,
    artist_id: str | None = "UCindie1",
    duration: int | None = 205,
) -> SongItem:
    return SongItem(
        id=video_id,
        title=title,
        artists=[ArtistRef(name=artist, id=artist_id)] if artist else [],
        album=AlbumRef(name=f"{title} EP", id=f"MPREb_{video_id}"),
        duration=duration,
        thumbnail=f"https://img.example/{video_id}.jpg",
        explicit=False,
        music_video_type="MUSIC_VIDEO_TYPE_ATV",
    )


def _ranked(
    video_id: str,
    title: str,
    artist: str,
    *,
    score: float = 0.85,
    arm_id: str = "cluster_1:2hop_ytm",
    layer: str = "same_eco",
    cluster_id: str = "cluster_1",
    is_familiar: bool = False,
) -> RankedTrack:
    return RankedTrack(
        song=_song(video_id, title, artist, artist_id=f"UC{video_id[:6]}"),
        score=score,
        arm_id=arm_id,
        layer=layer,
        cluster_id=cluster_id,
        reason=f"2-hop via {artist} · source: ytm · consensus: 2x",
        bpm=108.0,
        is_familiar=is_familiar,
    )


def _write_sample_library(
    lib_path: Path,
    *,
    include_existing_managed: bool = False,
) -> dict[str, Any]:
    lib_path.parent.mkdir(parents=True, exist_ok=True)
    now_ms = int(time.time() * 1000)
    songs: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    seed_artists = [
        ("seedvid0001", "Tò Te", "Wren Evans", "UCwren01"),
        ("seedvid0002", "Đưa Em Về Nhà", "GREY D", "UCgreyd1"),
        ("seedvid0003", "Hà Nội", "Obito", "UCobito1"),
    ]
    for idx, (vid, title, artist, aid) in enumerate(seed_artists):
        songs[vid] = {
            "id": vid,
            "item": {
                "id": vid,
                "title": title,
                "artists": [{"name": artist, "id": aid}],
                "album": {"name": "Album", "id": f"MPREb_{vid}"},
                "duration": 210,
                "thumbnail": f"https://img.example/{vid}.jpg",
                "explicit": False,
                "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
            },
            "likedAt": now_ms - (idx + 2) * 86_400_000,
            "lastPlayedAt": now_ms - (idx + 1) * 3_600_000,
            "playCount": 4,
            "listenedMs": 800_000,
        }
        events.append(
            {
                "songId": vid,
                "playedAt": now_ms - (idx + 1) * 3_600_000,
                "playTime": 200_000,
            }
        )

    playlists: list[dict[str, Any]] = [
        {
            "id": "user-pl-1",
            "name": "My Favorites",
            "createdAt": 1_797_000_000_000,
            "songIds": ["seedvid0001"],
            "isPinned": False,
            "cover": "bl",
            "description": "User playlist",
        }
    ]
    if include_existing_managed:
        existing_daily_ids = [f"olddaily{i:03d}" for i in range(5)]
        for vid in existing_daily_ids:
            songs[vid] = {
                "id": vid,
                "item": {
                    "id": vid,
                    "title": f"Old Daily {vid}",
                    "artists": [{"name": "Old Artist", "id": None}],
                    "album": None,
                    "duration": 200,
                    "thumbnail": "",
                    "explicit": False,
                    "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
                },
                "likedAt": None,
                "lastPlayedAt": None,
                "playCount": 0,
                "listenedMs": 0,
            }
        playlists.append(
            {
                "id": MANAGED_PLAYLIST_IDS[0],
                "name": "Discover Daily",
                "createdAt": 1_797_100_000_000,
                "songIds": existing_daily_ids,
                "isPinned": True,
                "cover": "bl",
                "description": "Existing daily",
            }
        )

    payload = {
        "songs": songs,
        "events": events,
        "skips": [],
        "playlists": playlists,
        "futureField": {"keep": True},
    }
    lib_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


class _StubDeezerClient:
    closed_count = 0

    def __init__(self, store: StateStore, **_kwargs: Any) -> None:
        self.store = store

    async def __aenter__(self) -> _StubDeezerClient:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        type(self).closed_count += 1

    async def search_artist(self, name: str) -> dict[str, Any] | None:
        return {"id": 101, "name": name}

    async def artist_related(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
        return [
            {"id": 201 + i, "name": f"Related Artist {i}"}
            for i in range(min(limit, 5))
        ]

    async def artist_radio(self, artist_id: int, limit: int = 25) -> list[dict[str, Any]]:
        return []

    async def artist_top(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
        return []

    async def artist_albums(self, artist_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return []

    async def album_details(self, album_id: int) -> dict[str, Any] | None:
        return None

    async def track_details(self, track_id: int) -> dict[str, Any] | None:
        return None

    async def search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        words = query.strip().split()
        if len(words) < 2:
            return []
        return [
            {
                "id": 1000 + idx,
                "title": " ".join(words[idx:]),
                "artist": {"id": 101, "name": " ".join(words[:idx])},
            }
            for idx in range(1, min(len(words), limit + 1))
        ]

    async def artist_details(self, artist_id: int) -> dict[str, Any] | None:
        return {"id": 101, "name": "Stub Artist", "nb_fan": 250, "nb_album": 8}


class _StubITunesClient:
    closed_count = 0

    def __init__(self, store: StateStore, **_kwargs: Any) -> None:
        self.store = store

    async def __aenter__(self) -> _StubITunesClient:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        type(self).closed_count += 1

    async def search_songs(
        self,
        term: str,
        *,
        country: str = "VN",
        limit: int = 5,
        cache_only: bool = False,
    ) -> ITunesSearchResult:
        words = term.strip().split()
        if not words:
            return ITunesSearchResult(status="miss", results=[], country=country)
        if len(words) == 1:
            results = [{"trackName": words[0], "artistName": words[0]}]
        else:
            results = [
                {
                    "trackName": " ".join(words[idx:]),
                    "artistName": " ".join(words[:idx]),
                }
                for idx in range(1, len(words))
            ]
        return ITunesSearchResult(status="hit", results=results, country=country)


class _StubInnerTubeClient:
    closed_count = 0

    def __init__(self, store: StateStore, **_kwargs: Any) -> None:
        self.store = store

    async def __aenter__(self) -> _StubInnerTubeClient:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        type(self).closed_count += 1

    async def search_songs(
        self, query: str, limit: int = 10, **_kwargs: Any
    ) -> list[SongItem]:
        return [
            _song(
                f"ytmser{idx:05d}",
                f"Search Track {idx}",
                f"Search Artist {idx}",
            )
            for idx in range(1, min(limit, 8) + 1)
        ]

    async def search_playlists(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        return []

    async def playlist_songs(self, playlist_id: str, limit: int = 30) -> list[SongItem]:
        return []

    async def watch_next(self, video_id: str) -> tuple[list[SongItem], str | None]:
        songs = [
            _song(
                f"ytmrad{idx:05d}",
                f"Radio Discovery {idx}",
                f"Fresh Artist {idx}",
            )
            for idx in range(1, 12)
        ]
        return (songs, "MPTRt_rel1")

    async def related_songs(self, related_browse_id: str) -> list[SongItem]:
        return [
            _song(
                f"ytmrel{idx:05d}",
                f"Related Track {idx}",
                f"Related Singer {idx}",
            )
            for idx in range(1, 8)
        ]

    async def artist_page(self, channel_id: str) -> dict[str, Any]:
        return {
            "name": "Stub Artist",
            "songs": [
                _song(
                    f"arttop{channel_id[-3:]}{i:02d}",
                    f"Artist Song {i}",
                    f"Artist {channel_id}",
                )
                for i in range(1, 5)
            ],
            "albums": [],
            "similar_artists": [
                ArtistRef(name=f"Sim Artist {i}", id=f"UCsim{i:04d}")
                for i in range(1, 4)
            ],
        }


def _setup_workspace(
    tmp_path: Path, *, include_existing_managed: bool = False
) -> tuple[Path, Path]:
    data_dir = tmp_path / "data"
    lib_path = tmp_path / "Mochy" / "Library.json"
    _write_sample_library(lib_path, include_existing_managed=include_existing_managed)
    cfg = AppConfig(mochy_library_path=lib_path, playlist_size=10, max_daily_mixes=2)
    save_config(data_dir, cfg)
    return data_dir, lib_path


@pytest.mark.asyncio
async def test_refresh_stages_when_mochy_running_and_applies_when_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, lib_path = _setup_workspace(tmp_path)
    original_lib_bytes = lib_path.read_bytes()

    _StubDeezerClient.closed_count = 0
    _StubInnerTubeClient.closed_count = 0
    _StubITunesClient.closed_count = 0
    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _StubDeezerClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _StubInnerTubeClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _StubITunesClient)

    discovered_exe = Path(r"C:\Apps\Mochy\Mochy.exe")
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=True, pid=1234, exe_path=discovered_exe, lock_held=True
        ),
    )

    res_staged = await run_refresh(data_dir)
    assert isinstance(res_staged, RefreshResult)
    assert res_staged.staged is True
    assert res_staged.applied is False
    assert res_staged.skipped_already_ran is False
    assert lib_path.read_bytes() == original_lib_bytes

    with StateStore(data_dir / "state.db") as store:
        assert store.has_pending_staged() is True
        staged_pls = store.load_staged_playlists()
        assert staged_pls[0].id == MANAGED_PLAYLIST_IDS[0]
        assert len(staged_pls[0].tracks) >= 4
        assert store.last_refresh_date() == datetime.now().strftime("%Y-%m-%d")
        assert len(store.recent_recommended_ids(30, int(time.time() * 1000))) >= 4

    # Discovered mochy_exe_path is persisted into config.toml
    from mochy_discover.config import load_config

    assert load_config(data_dir).mochy_exe_path == discovered_exe
    assert (data_dir / "logs" / "mochy-discover.log").exists()
    assert _StubDeezerClient.closed_count == 1
    assert _StubInnerTubeClient.closed_count == 1
    assert _StubITunesClient.closed_count == 1

    # Case 2: fresh workspace where Mochy is stopped -> applies immediately
    data_dir_2, lib_path_2 = _setup_workspace(tmp_path / "stopped_case")
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    res_applied = await run_refresh(data_dir_2)
    assert res_applied.applied is True
    assert res_applied.staged is False
    raw_after = json.loads(lib_path_2.read_text(encoding="utf-8"))
    pl_ids = [pl["id"] for pl in raw_after["playlists"]]
    assert "user-pl-1" in pl_ids
    assert MANAGED_PLAYLIST_IDS[0] in pl_ids
    with StateStore(data_dir_2 / "state.db") as store2:
        assert store2.has_pending_staged() is False
        assert len(store2.load_staged_playlists()) >= 1


@pytest.mark.asyncio
async def test_refresh_does_not_wipe_existing_playlists_on_total_api_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, lib_path = _setup_workspace(tmp_path, include_existing_managed=True)
    original_lib_bytes = lib_path.read_bytes()

    # Pre-seed an existing pending staged playlist that must NOT be overwritten on outage
    prior_staged = ManagedPlaylist(
        id=MANAGED_PLAYLIST_IDS[0],
        name="Discover Daily",
        description="Previous valid batch",
        cover="bl",
        tracks=[_ranked(f"priordly{i:03d}", f"Prior {i}", f"Artist {i}") for i in range(6)],
        generated_at_ms=1_797_200_000_000,
    )
    with StateStore(data_dir / "state.db") as store:
        store.save_staged_playlists([prior_staged], now_ms=1_797_200_000_000)

    class _DownDeezer(_StubDeezerClient):
        async def search_artist(self, name: str) -> dict[str, Any] | None:
            return None

        async def artist_related(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
            return []

        async def search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
            return []

        async def artist_details(self, artist_id: int) -> dict[str, Any] | None:
            return None

    class _DownInnerTube(_StubInnerTubeClient):
        async def search_songs(self, query: str, limit: int = 10, **_kwargs: Any) -> list[SongItem]:
            return []

        async def watch_next(self, video_id: str) -> tuple[list[SongItem], str | None]:
            return ([], None)

        async def related_songs(self, related_browse_id: str) -> list[SongItem]:
            return []

        async def artist_page(self, channel_id: str) -> dict[str, Any]:
            return {"name": "", "songs": [], "albums": [], "similar_artists": []}

    class _DownITunes(_StubITunesClient):
        async def search_songs(
            self,
            term: str,
            *,
            country: str = "VN",
            limit: int = 5,
            cache_only: bool = False,
        ) -> ITunesSearchResult:
            return ITunesSearchResult(status="miss", results=[], country=country)

    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _DownDeezer)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _DownInnerTube)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _DownITunes)
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    res = await run_refresh(data_dir)
    assert res.applied is False
    assert res.staged is False
    assert "< 4" in res.message or "fewer" in res.message.lower() or "abort" in res.message.lower()
    assert lib_path.read_bytes() == original_lib_bytes

    with StateStore(data_dir / "state.db") as store:
        assert store.has_pending_staged() is True
        kept = store.load_staged_playlists()
        assert [t.song.id for t in kept[0].tracks] == [f"priordly{i:03d}" for i in range(6)]
        assert store.last_refresh_date() is None


@pytest.mark.asyncio
async def test_refresh_dry_run_and_only_if_due_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, lib_path = _setup_workspace(tmp_path)
    original_lib_bytes = lib_path.read_bytes()

    # Seed existing unevaluated recommendation, bandit arm, and staged playlist
    rec_ts = int(time.time() * 1000) - 60_000
    with StateStore(data_dir / "state.db") as store:
        store.record_recommendations(
            MANAGED_PLAYLIST_IDS[0],
            [_ranked("seedvid0001", "Tò Te", "Wren Evans", arm_id="cluster_1:2hop_ytm")],
            now_ms=rec_ts,
        )
        store.update_arm("cluster_1:2hop_ytm", 4.0, 2.0, now_ms=rec_ts)
        store.save_staged_playlists(
            [
                ManagedPlaylist(
                    id=MANAGED_PLAYLIST_IDS[0],
                    name="Discover Daily",
                    description="Pre-existing staged",
                    cover="bl",
                    tracks=[_ranked("prevstg0001", "Prev", "Artist")],
                    generated_at_ms=rec_ts,
                )
            ],
            now_ms=rec_ts,
        )

    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _StubDeezerClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _StubInnerTubeClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _StubITunesClient)
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    dry_res = await run_refresh(data_dir, dry_run=True)
    assert dry_res.applied is False
    assert dry_res.staged is False
    assert dry_res.skipped_already_ran is False
    assert len(dry_res.playlists) >= 1
    assert len(dry_res.playlists[0].tracks) >= 4
    assert lib_path.read_bytes() == original_lib_bytes

    with StateStore(data_dir / "state.db") as store:
        assert store.last_refresh_date() is None
        assert store.get_arm("cluster_1:2hop_ytm") == (4.0, 2.0)
        assert len(store.unevaluated_recommendations(14, int(time.time() * 1000))) == 1
        staged = store.load_staged_playlists()
        assert [t.song.id for t in staged[0].tracks] == ["prevstg0001"]

    # First due run proceeds and marks today's date
    first_res = await run_refresh(data_dir, only_if_due_today=True)
    assert first_res.skipped_already_ran is False
    assert first_res.applied is True

    # Second due run on same local date skips immediately without network or library read
    def _should_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Clients must not be instantiated when skipping already-ran refresh")

    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _should_not_run)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _should_not_run)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _should_not_run)
    second_res = await run_refresh(data_dir, only_if_due_today=True)
    assert second_res.skipped_already_ran is True
    assert second_res.applied is False
    assert second_res.staged is False
    assert second_res.playlists == []


def test_apply_if_staged_exits_immediately_when_nothing_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail_client(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Network clients must not be initialized in run_apply_staged")

    monkeypatch.setattr("mochy_discover.clients.deezer.DeezerClient", _fail_client)
    monkeypatch.setattr("mochy_discover.clients.innertube.InnerTubeClient", _fail_client)

    t0 = time.perf_counter()
    ok, msg = run_apply_staged(tmp_path, if_staged_only=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert ok is True
    assert "no staged" in msg.lower()
    assert elapsed_ms < 20.0

    # Steady-state idle: state.db exists with previously applied playlists (applied_at IS NOT NULL)
    idle_dir, _ = _setup_workspace(tmp_path / "steady_idle")
    with StateStore(idle_dir / "state.db") as idle_store:
        idle_store.save_staged_playlists(
            [
                ManagedPlaylist(
                    id=MANAGED_PLAYLIST_IDS[0],
                    name="Discover Daily",
                    description="Already applied",
                    cover="bl",
                    tracks=[_ranked(f"idle000{i:04d}", f"Track {i}", f"Artist {i}") for i in range(5)],
                    generated_at_ms=1_797_300_000_000,
                )
            ],
            now_ms=1_797_300_000_000,
        )
        idle_store.mark_staged_applied(1_797_300_010_000)

    def _fail_unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Steady-state idle fast check must not open StateStore/config/probe")

    with monkeypatch.context() as m:
        m.setattr("mochy_discover.engine.pipeline.StateStore", _fail_unexpected)
        m.setattr("mochy_discover.engine.pipeline.load_config", _fail_unexpected)
        m.setattr("mochy_discover.engine.pipeline.probe_mochy_status", _fail_unexpected)
        t_idle = time.perf_counter()
        ok_idle, msg_idle = run_apply_staged(idle_dir, if_staged_only=True)
        elapsed_idle_ms = (time.perf_counter() - t_idle) * 1000.0
        assert ok_idle is True
        assert "no staged" in msg_idle.lower()
        assert elapsed_idle_ms < 20.0

    # Pending staged + Mochy running -> exits via fast read-only check without opening StateStore
    data_dir, lib_path = _setup_workspace(tmp_path / "pending")
    original_bytes = lib_path.read_bytes()
    with StateStore(data_dir / "state.db") as store:
        store.save_staged_playlists(
            [
                ManagedPlaylist(
                    id=MANAGED_PLAYLIST_IDS[0],
                    name="Discover Daily",
                    description="Pending",
                    cover="bl",
                    tracks=[_ranked(f"pendvid{i:04d}", f"Track {i}", f"Artist {i}") for i in range(5)],
                    generated_at_ms=1_797_300_000_000,
                )
            ],
            now_ms=1_797_300_000_000,
        )

    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=True, pid=999, exe_path=Path(r"C:\Apps\Mochy\Mochy.exe"), lock_held=True
        ),
    )

    with monkeypatch.context() as m:
        m.setattr("mochy_discover.engine.pipeline.StateStore", _fail_unexpected)
        m.setattr("mochy_discover.engine.pipeline.write_managed_playlists", _fail_unexpected)
        # Warm filesystem read of freshly written config.toml before timing steady-state latency
        run_apply_staged(data_dir, if_staged_only=True)
        t1 = time.perf_counter()
        ok_busy, msg_busy = run_apply_staged(data_dir, if_staged_only=True)
        elapsed_busy_ms = (time.perf_counter() - t1) * 1000.0
        assert ok_busy is True
        assert "running" in msg_busy.lower()
        assert elapsed_busy_ms < 20.0
    assert lib_path.read_bytes() == original_bytes

    # Explicit apply without --restart while running reports failure
    ok_manual, _ = run_apply_staged(data_dir, restart=False, if_staged_only=False)
    assert ok_manual is False

    # Once Mochy stops, if_staged_only=True applies staged playlists cleanly
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )
    ok_done, msg_done = run_apply_staged(data_dir, if_staged_only=True)
    assert ok_done is True
    assert "applied" in msg_done.lower()
    raw_after = json.loads(lib_path.read_text(encoding="utf-8"))
    assert MANAGED_PLAYLIST_IDS[0] in [pl["id"] for pl in raw_after["playlists"]]
    with StateStore(data_dir / "state.db") as store:
        assert store.has_pending_staged() is False

    # Subsequent tick after apply hits steady-state idle fast exit (<20ms)
    t_post = time.perf_counter()
    ok_post, msg_post = run_apply_staged(data_dir, if_staged_only=True)
    elapsed_post_ms = (time.perf_counter() - t_post) * 1000.0
    assert ok_post is True
    assert "no staged" in msg_post.lower()
    assert elapsed_post_ms < 20.0


@pytest.mark.asyncio
async def test_run_smart_radio_idle_guard_and_queue_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, _ = _setup_workspace(tmp_path)

    class _FakeMcp:
        calls: list[tuple[str, Any]] = []
        now_playing_payload: dict[str, Any] = {
            "status": "stopped",
            "track": {"video_id": "", "title": "", "artists": []},
        }
        queue_pages: dict[int, dict[str, Any]] = {}

        def now_playing(self) -> dict[str, Any]:
            type(self).calls.append(("now_playing", {}))
            return type(self).now_playing_payload

        def queue_list(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
            type(self).calls.append(("queue_list", {"offset": offset, "limit": limit}))
            return type(self).queue_pages[offset]

        def queue_add_batch(
            self, video_ids: list[str], position: str = "next", batch_size: int = 5
        ) -> list[dict[str, Any]]:
            type(self).calls.append(
                ("queue_add_batch", {"video_ids": list(video_ids), "position": position})
            )
            return [{"added": len(video_ids)}]

    monkeypatch.setattr("mochy_discover.engine.pipeline.MochyMcpClient", _FakeMcp)
    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _StubDeezerClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _StubInnerTubeClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _StubITunesClient)

    # Idle playback with no --seed must raise clear error prompting user
    with pytest.raises((RuntimeError, ValueError), match="seed"):
        await run_smart_radio(data_dir, seed_query=None, count=10, position="next")

    # Active playback with >50 queue items tests pagination and exclusion
    _FakeMcp.calls.clear()
    _FakeMcp.now_playing_payload = {
        "status": "playing",
        "track": {
            "video_id": "seedvid0001",
            "title": "Tò Te",
            "artists": ["Wren Evans"],
        },
    }
    page0_items = [{"video_id": f"qitem0000{i:02d}"} for i in range(50)]
    # Exclude ytmrad00001 and ytmrad00002 via page 1 of queue_list
    page1_items = [
        {"video_id": "ytmrad00001"},
        {"video_id": "ytmrad00002"},
    ]
    _FakeMcp.queue_pages = {
        0: {"items": page0_items, "total": 52, "offset": 0},
        50: {"items": page1_items, "total": 52, "offset": 50},
    }

    tracks, msg = await run_smart_radio(data_dir, seed_query=None, count=10, position="next")
    assert len(tracks) > 0
    assert len(tracks) <= 10
    pushed_ids = [t.song.id for t in tracks]
    assert "seedvid0001" not in pushed_ids
    assert "ytmrad00001" not in pushed_ids
    assert "ytmrad00002" not in pushed_ids
    assert "queued" in msg.lower()

    ql_offsets = [c[1]["offset"] for c in _FakeMcp.calls if c[0] == "queue_list"]
    assert ql_offsets == [0, 50]
    add_calls = [c[1] for c in _FakeMcp.calls if c[0] == "queue_add_batch"]
    assert add_calls == [{"video_ids": pushed_ids, "position": "next"}]


def test_run_play_playlist_prefers_staged_and_falls_back_to_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, lib_path = _setup_workspace(tmp_path, include_existing_managed=True)

    play_calls: list[tuple[list[str], bool]] = []

    class _PlayMcp:
        def play_tracks(self, video_ids: list[str], replace: bool = False) -> dict[str, Any]:
            play_calls.append((list(video_ids), replace))
            return {"mode": "replace" if replace else "next", "queued": len(video_ids)}

    monkeypatch.setattr("mochy_discover.engine.pipeline.MochyMcpClient", _PlayMcp)

    # Fallback to Library.json when no staged playlists exist
    pl_from_lib, msg_lib = run_play_playlist(data_dir, "daily", replace=False)
    assert pl_from_lib.id == MANAGED_PLAYLIST_IDS[0]
    assert [t.song.id for t in pl_from_lib.tracks] == [f"olddaily{i:03d}" for i in range(5)]
    assert play_calls[-1] == ([f"olddaily{i:03d}" for i in range(5)], False)
    assert "Discover Daily" in msg_lib

    # Staged playlists take precedence over Library.json
    with StateStore(data_dir / "state.db") as store:
        store.save_staged_playlists(
            [
                ManagedPlaylist(
                    id=MANAGED_PLAYLIST_IDS[0],
                    name="Discover Daily",
                    description="Fresh staged",
                    cover="bl",
                    tracks=[_ranked(f"stgdaily{i:03d}", f"Staged {i}", f"Artist {i}") for i in range(4)],
                    generated_at_ms=1_797_300_000_000,
                )
            ],
            now_ms=1_797_300_000_000,
        )

    pl_from_staged, msg_staged = run_play_playlist(data_dir, "daily", replace=True)
    assert [t.song.id for t in pl_from_staged.tracks] == [f"stgdaily{i:03d}" for i in range(4)]
    assert play_calls[-1] == ([f"stgdaily{i:03d}" for i in range(4)], True)
    assert "Discover Daily" in msg_staged

    with pytest.raises(ValueError, match="Unknown playlist target"):
        run_play_playlist(data_dir, "invalid-slot")


def test_scheduler_xml_contains_atlogon_30s_daily_0730_and_30min_apply(tmp_path: Path) -> None:
    xml_daily = build_daily_task_xml(Path(r"C:\Python\pythonw.exe"), tmp_path)
    xml_apply = build_apply_task_xml(Path(r"C:\Python\pythonw.exe"), tmp_path)

    assert 'encoding="UTF-16"' in xml_daily
    assert 'encoding="UTF-16"' in xml_apply
    assert "PT30S" in xml_daily and "07:30:00" in xml_daily
    assert "refresh --if-due" in xml_daily
    assert "PT30M" in xml_apply and "--if-staged" in xml_apply

    # Both XML payloads must be structurally valid XML with strict Task Scheduler 1.2 XSD child order
    root_daily = ET.fromstring(xml_daily)
    root_apply = ET.fromstring(xml_apply)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    logon_trig = root_daily.find(".//t:LogonTrigger", ns)
    cal_trig = root_daily.find(".//t:CalendarTrigger", ns)
    time_trig = root_apply.find(".//t:TimeTrigger", ns)
    assert logon_trig is not None and cal_trig is not None and time_trig is not None
    assert [el.tag.rsplit("}", 1)[-1] for el in logon_trig] == ["Enabled", "Delay"]
    assert [el.tag.rsplit("}", 1)[-1] for el in cal_trig] == [
        "StartBoundary",
        "Enabled",
        "ScheduleByDay",
    ]
    assert [el.tag.rsplit("}", 1)[-1] for el in time_trig] == [
        "StartBoundary",
        "Enabled",
        "Repetition",
    ]
    assert root_daily.find(".//t:LogonTrigger/t:Delay", ns).text == "PT30S"
    assert root_daily.find(".//t:CalendarTrigger/t:StartBoundary", ns).text.endswith("T07:30:00")
    assert root_apply.find(".//t:Repetition/t:Interval", ns).text == "PT30M"

    with pytest.raises(ValueError):
        build_daily_task_xml(Path(r"C:\Python\pythonw.exe"), tmp_path, daily_time="25:99")


def test_scheduler_install_remove_and_status_drive_schtasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_cmds: list[list[str]] = []
    captured_xml_bytes: dict[str, bytes] = {}

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        action = cmd[1]
        tn = cmd[cmd.index("/TN") + 1]
        if action == "/Create":
            xml_path = Path(cmd[cmd.index("/XML") + 1])
            captured_xml_bytes[tn] = xml_path.read_bytes()
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS\n", stderr="")
        if action == "/Delete":
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS\n", stderr="")
        if action == "/Query":
            if tn == TASK_DAILY:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "TaskName: \\MochyDiscoverDaily\n"
                        "Status: Ready\n"
                        "Next Run Time: 12/16/2026 7:30:00 AM\n"
                        "Last Run Time: 12/15/2026 7:30:00 AM\n"
                        "Last Result: 0\n"
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="ERROR: The system cannot find the file specified.",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr("mochy_discover.scheduler.subprocess.run", fake_run)

    ok_inst, msg_inst = install_tasks(tmp_path, daily_time="08:15")
    assert ok_inst is True
    assert TASK_DAILY in msg_inst and TASK_APPLY in msg_inst
    assert set(captured_xml_bytes.keys()) == {TASK_DAILY, TASK_APPLY}
    # Temp XML files written for schtasks.exe must be UTF-16 encoded and cleaned up afterwards
    for raw_bytes in captured_xml_bytes.values():
        assert raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff"))
        decoded = raw_bytes.decode("utf-16")
        assert "-m mochy_discover.cli" in decoded
    assert "08:15:00" in captured_xml_bytes[TASK_DAILY].decode("utf-16")

    status = tasks_status()
    assert status[TASK_DAILY]["installed"] is True
    assert status[TASK_DAILY]["status"] == "Ready"
    assert status[TASK_DAILY]["next_run"] == "12/16/2026 7:30:00 AM"
    assert status[TASK_DAILY]["last_result"] == "0"
    assert status[TASK_APPLY]["installed"] is False

    ok_rem, _ = remove_tasks()
    assert ok_rem is True
    delete_tns = [c[c.index("/TN") + 1] for c in recorded_cmds if c[1] == "/Delete"]
    assert delete_tns == [TASK_DAILY, TASK_APPLY]

    # Permission / non-missing failure on remove returns False
    monkeypatch.setattr(
        "mochy_discover.scheduler.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="ERROR: Access is denied."
        ),
    )
    ok_fail, msg_fail = remove_tasks()
    assert ok_fail is False
    assert "access is denied" in msg_fail.lower()

    # Already-absent tasks on remove succeed cleanly
    monkeypatch.setattr(
        "mochy_discover.scheduler.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="ERROR: The system cannot find the file specified."
        ),
    )
    ok_absent, _ = remove_tasks()
    assert ok_absent is True

    # Failed schtasks /Create on first task returns (False, msg) with no rollback needed
    first_fail_cmds: list[list[str]] = []

    def _fail_first(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        first_fail_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: Invalid XML.")

    monkeypatch.setattr("mochy_discover.scheduler.subprocess.run", _fail_first)
    ok_create_fail, msg_create_fail = install_tasks(tmp_path)
    assert ok_create_fail is False
    assert "invalid xml" in msg_create_fail.lower()
    assert len(first_fail_cmds) == 1

    # Partial failure: first task created, second fails -> rolls back first task via /Delete
    partial_cmds: list[list[str]] = []

    def _fail_second_with_rollback(
        cmd: list[str], **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        partial_cmds.append(list(cmd))
        action = cmd[1]
        tn = cmd[cmd.index("/TN") + 1]
        if action == "/Create" and tn == TASK_DAILY:
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS\n", stderr="")
        if action == "/Create" and tn == TASK_APPLY:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="ERROR: Malformed apply task."
            )
        if action == "/Delete" and tn == TASK_DAILY:
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(
        "mochy_discover.scheduler.subprocess.run", _fail_second_with_rollback
    )
    ok_partial, msg_partial = install_tasks(tmp_path)
    assert ok_partial is False
    assert TASK_APPLY in msg_partial
    assert "rolled back" in msg_partial.lower() and TASK_DAILY in msg_partial
    assert [(c[1], c[c.index("/TN") + 1]) for c in partial_cmds] == [
        ("/Create", TASK_DAILY),
        ("/Create", TASK_APPLY),
        ("/Delete", TASK_DAILY),
    ]

    # Partial failure where rollback /Delete also fails surfaces both errors clearly
    def _fail_second_and_rollback(
        cmd: list[str], **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        action = cmd[1]
        tn = cmd[cmd.index("/TN") + 1]
        if action == "/Create" and tn == TASK_DAILY:
            return subprocess.CompletedProcess(cmd, 0, stdout="SUCCESS\n", stderr="")
        if action == "/Create" and tn == TASK_APPLY:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: Create boom.")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: Rollback denied.")

    monkeypatch.setattr(
        "mochy_discover.scheduler.subprocess.run", _fail_second_and_rollback
    )
    ok_rb_fail, msg_rb_fail = install_tasks(tmp_path)
    assert ok_rb_fail is False
    assert "create boom" in msg_rb_fail.lower()
    assert "rollback failed" in msg_rb_fail.lower() and "rollback denied" in msg_rb_fail.lower()

    # Special XML characters in paths must escape cleanly
    special_dir = tmp_path / "Mochy & Discover <Test>"
    xml_special = build_daily_task_xml(Path(r"C:\Python & Tools\pythonw.exe"), special_dir)
    root_special = ET.fromstring(xml_special)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert "&" in (root_special.find(".//t:Exec/t:Command", ns).text or "")
    assert "Mochy & Discover <Test>" in (root_special.find(".//t:Exec/t:Arguments", ns).text or "")


@pytest.mark.asyncio
async def test_refresh_no_apply_restart_close_to_tray_and_client_cleanup_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, lib_path = _setup_workspace(tmp_path)
    original_bytes = lib_path.read_bytes()

    _StubDeezerClient.closed_count = 0
    _StubInnerTubeClient.closed_count = 0
    _StubITunesClient.closed_count = 0
    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _StubDeezerClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _StubInnerTubeClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _StubITunesClient)
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    # no_apply=True stages even when Mochy is stopped
    res_no_apply = await run_refresh(data_dir, no_apply=True)
    assert res_no_apply.staged is True
    assert res_no_apply.applied is False
    assert lib_path.read_bytes() == original_bytes

    # apply_restart=True when Close-to-Tray blocks exit stays staged with message
    data_dir_tray, lib_path_tray = _setup_workspace(tmp_path / "tray")
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=True, pid=4321, exe_path=Path(r"C:\Apps\Mochy\Mochy.exe"), lock_held=True
        ),
    )
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.graceful_restart_apply",
        lambda *_args, **_kwargs: (False, "Close-to-Tray still holds lock"),
    )
    res_tray = await run_refresh(data_dir_tray, apply_restart=True)
    assert res_tray.applied is False
    assert res_tray.staged is True
    assert "Close-to-Tray" in res_tray.message

    # run_apply_staged restart=True delegates force flag and clears pending on success
    restart_calls: list[bool] = []

    def _fake_restart(*_args: Any, **kwargs: Any) -> tuple[bool, str]:
        restart_calls.append(bool(kwargs.get("force")))
        return (True, "Restarted cleanly")

    monkeypatch.setattr("mochy_discover.engine.pipeline.graceful_restart_apply", _fake_restart)
    ok_rst, msg_rst = run_apply_staged(data_dir_tray, restart=True, force=True)
    assert ok_rst is True
    assert msg_rst == "Restarted cleanly"
    assert restart_calls == [True]
    with StateStore(data_dir_tray / "state.db") as store:
        assert store.has_pending_staged() is False

    # Clients are closed even if retrieval raises mid-pipeline
    _StubDeezerClient.closed_count = 0
    _StubInnerTubeClient.closed_count = 0
    _StubITunesClient.closed_count = 0

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom during retrieval")

    monkeypatch.setattr("mochy_discover.engine.pipeline.retrieve_candidates", _boom)
    with pytest.raises(RuntimeError, match="boom during retrieval"):
        await run_refresh(data_dir, force=True)
    assert _StubDeezerClient.closed_count == 1
    assert _StubInnerTubeClient.closed_count == 1
    assert _StubITunesClient.closed_count == 1


@pytest.mark.asyncio
async def test_smart_radio_explicit_seed_end_position_and_cleanup_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, _ = _setup_workspace(tmp_path)

    class _SeedMcp:
        calls: list[tuple[str, Any]] = []

        def queue_list(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
            type(self).calls.append(("queue_list", offset))
            return {"items": [], "total": 0, "offset": 0}

        def queue_add_batch(
            self, video_ids: list[str], position: str = "next", batch_size: int = 5
        ) -> list[dict[str, Any]]:
            type(self).calls.append(("queue_add_batch", position, list(video_ids)))
            return [{"added": len(video_ids)}]

    _StubDeezerClient.closed_count = 0
    _StubInnerTubeClient.closed_count = 0
    _StubITunesClient.closed_count = 0
    monkeypatch.setattr("mochy_discover.engine.pipeline.MochyMcpClient", _SeedMcp)
    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _StubDeezerClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _StubInnerTubeClient)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _StubITunesClient)

    tracks, _ = await run_smart_radio(
        data_dir, seed_query="Wren Evans Tò Te", count=8, position="end"
    )
    assert len(tracks) > 0
    add_call = next(c for c in _SeedMcp.calls if c[0] == "queue_add_batch")
    assert add_call[1] == "end"
    assert _StubDeezerClient.closed_count == 1
    assert _StubInnerTubeClient.closed_count == 1
    assert _StubITunesClient.closed_count == 1

    with StateStore(data_dir / "state.db") as store:
        new_count = sum(1 for t in tracks if not t.is_familiar)
        assert len(store.recent_recommended_ids(30, int(time.time() * 1000))) == new_count

    # Missing seed search result closes clients cleanly and raises RuntimeError
    class _EmptySearchInnerTube(_StubInnerTubeClient):
        async def search_songs(self, query: str, limit: int = 10, **_kwargs: Any) -> list[SongItem]:
            return []

    _StubDeezerClient.closed_count = 0
    _EmptySearchInnerTube.closed_count = 0
    _StubITunesClient.closed_count = 0
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _EmptySearchInnerTube)
    with pytest.raises(RuntimeError, match="No matching YouTube Music track"):
        await run_smart_radio(data_dir, seed_query="NonExistentTrackXYZ", count=5)
    assert _StubDeezerClient.closed_count == 1
    assert _EmptySearchInnerTube.closed_count == 1
    assert _StubITunesClient.closed_count == 1


def test_run_play_playlist_falls_back_to_library_when_staged_is_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mochy_discover.config import load_config
    from mochy_discover.engine.pipeline import load_active_playlists
    from mochy_discover.models import LibrarySong, LocalPlaylist

    data_dir = tmp_path / "data"
    mochy_dir = tmp_path / "mochy"
    data_dir.mkdir(parents=True)
    mochy_dir.mkdir(parents=True)
    lib_path = mochy_dir / "Library.json"
    save_config(data_dir, AppConfig(mochy_library_path=lib_path))

    mix1_song = _song("mix1vid0001", "Mix One Fallback", "Fallback Artist")
    lib_payload = {
        "songs": {
            mix1_song.id: LibrarySong(
                id=mix1_song.id,
                item=mix1_song,
                liked_at=None,
                last_played_at=None,
                play_count=0,
                listened_ms=0,
            ).to_mochy_dict(),
        },
        "events": [],
        "skips": [],
        "playlists": [
            LocalPlaylist(
                id=MANAGED_PLAYLIST_IDS[1],
                name="Daily Mix 1",
                created_at=1_797_300_000_000,
                song_ids=[mix1_song.id],
                cover="gt",
                description="Fallback mix 1",
            ).to_mochy_dict(),
        ],
    }
    lib_path.write_text(json.dumps(lib_payload), encoding="utf-8")

    now_ms = 1_797_300_000_000
    daily_only = ManagedPlaylist(
        id=MANAGED_PLAYLIST_IDS[0],
        name="Discover Daily",
        description="Daily only",
        cover="bl",
        tracks=[
            RankedTrack(
                song=_song("dailyvid001", "Daily Only Track", "Daily Artist"),
                score=0.9,
                arm_id="cluster_1:2hop_deezer",
                layer="same_eco",
                cluster_id="cluster_1",
                reason="staged daily",
            )
        ],
        generated_at_ms=now_ms,
    )
    with StateStore(data_dir / "state.db") as store:
        store.save_staged_playlists([daily_only], now_ms)

    # load_active_playlists must keep ONLY active staged playlists when staged_playlists is non-empty
    active = load_active_playlists(data_dir, load_config(data_dir))
    assert [pl.id for pl in active] == [MANAGED_PLAYLIST_IDS[0]]

    pushed: list[list[str]] = []

    class _FakePlayMcp:
        def play_tracks(
            self, video_ids: list[str], replace: bool = False
        ) -> list[dict[str, Any]]:
            pushed.append(list(video_ids))
            return [{"added": len(video_ids), "replace": replace}]

    monkeypatch.setattr("mochy_discover.engine.pipeline.MochyMcpClient", _FakePlayMcp)
    selected, _msg = run_play_playlist(data_dir, target="mix1")
    assert selected.id == MANAGED_PLAYLIST_IDS[1]
    assert [t.song.id for t in selected.tracks] == [mix1_song.id]
    assert pushed == [[mix1_song.id]]

    # Fresh workspace with no state.db must still play from Library.json without creating state.db
    fresh_data_dir = tmp_path / "fresh_data"
    fresh_data_dir.mkdir()
    save_config(fresh_data_dir, AppConfig(mochy_library_path=lib_path))
    active_fresh = load_active_playlists(fresh_data_dir, load_config(fresh_data_dir))
    assert [pl.id for pl in active_fresh] == [MANAGED_PLAYLIST_IDS[1]]
    pushed.clear()
    selected_fresh, _ = run_play_playlist(fresh_data_dir, target="mix1")
    assert selected_fresh.id == MANAGED_PLAYLIST_IDS[1]
    assert pushed == [[mix1_song.id]]
    assert {p.name for p in fresh_data_dir.iterdir()} == {"config.toml"}


@pytest.mark.asyncio
async def test_refresh_filters_ai_spam_tracks_and_archives_old_daily_on_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, lib_path = _setup_workspace(tmp_path, include_existing_managed=True)
    raw_lib = json.loads(lib_path.read_text(encoding="utf-8"))
    for idx in range(3):
        vid = f"oldmix{idx:04d}"
        raw_lib["songs"][vid] = {
            "id": vid,
            "item": {
                "id": vid,
                "title": f"Old Mix {idx}",
                "artists": [{"name": f"Old Mix Artist {idx}", "id": None}],
                "album": None,
                "duration": 200,
                "thumbnail": "",
                "explicit": False,
                "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
            },
            "likedAt": None,
            "lastPlayedAt": None,
            "playCount": 0,
            "listenedMs": 0,
        }
    raw_lib["playlists"].append(
        {
            "id": MANAGED_PLAYLIST_IDS[1],
            "name": "Daily Mix 1",
            "createdAt": 1_797_100_000_000,
            "songIds": [f"oldmix{idx:04d}" for idx in range(3)],
            "isPinned": True,
            "cover": "gt",
            "description": "Existing mix 1",
        }
    )
    lib_path.write_text(json.dumps(raw_lib, ensure_ascii=False, indent=2), encoding="utf-8")

    class _AiFilterDeezer(_StubDeezerClient):
        async def artist_related(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
            return []

        async def search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
            lowered = query.lower()
            if "nguyên r&b" in lowered or "nguyen r&b" in lowered:
                return [
                    {
                        "id": 9001,
                        "title": "Lệ Đắng",
                        "artist": {"id": 901, "name": "Nguyên R&B"},
                    }
                ]
            if "v-ballad" in lowered:
                return []
            return await super().search_tracks(query, limit=limit)

        async def search_artist(self, name: str) -> dict[str, Any] | None:
            lowered = name.strip().lower()
            if lowered == "v-ballad":
                return None
            if lowered == "nguyên r&b":
                return {"id": 901, "name": "Nguyên R&B"}
            return {"id": 101, "name": name}

        async def artist_details(self, artist_id: int) -> dict[str, Any] | None:
            if artist_id == 901:
                return {"id": 901, "name": "Nguyên R&B", "nb_fan": 0, "nb_album": 23}
            return {"id": 101, "name": "Artist Ok", "nb_fan": 200, "nb_album": 8}

    class _AiFilterInnerTube(_StubInnerTubeClient):
        async def search_songs(self, query: str, limit: int = 10, **_kwargs: Any) -> list[SongItem]:
            return []

        async def related_songs(self, related_browse_id: str) -> list[SongItem]:
            return []

        async def artist_page(self, channel_id: str) -> dict[str, Any]:
            return {"name": "", "songs": [], "albums": [], "similar_artists": []}

        async def watch_next(self, video_id: str) -> tuple[list[SongItem], str | None]:
            songs = [
                _song("okvid00001", "Legit Song 1", "Artist Ok"),
                _song("okvid00002", "Legit Song 2", "Artist Ok 2"),
                _song("okvid00003", "Legit Song 3", "Artist Ok 3"),
                _song("okvid00004", "Legit Song 4", "Artist Ok 4"),
                _song("okvid00005", "Legit Song 5", "Artist Ok 5"),
                _song("okvid00006", "Legit Song 6", "Artist Ok 6"),
                _song("aispam0001", "Lệ Đắng", "Nguyên R&B"),
                _song("aispam0002", "Nỗi Buồn AI", "V-Ballad"),
            ]
            return (songs, None)

    class _AiFilterITunes(_StubITunesClient):
        async def search_songs(
            self,
            term: str,
            *,
            country: str = "VN",
            limit: int = 5,
            cache_only: bool = False,
        ) -> ITunesSearchResult:
            lowered = term.lower()
            if "v-ballad" in lowered or "nguyên r&b" in lowered:
                return ITunesSearchResult(status="miss", results=[], country=country)
            return await super().search_songs(
                term, country=country, limit=limit, cache_only=cache_only
            )

    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _AiFilterDeezer)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _AiFilterInnerTube)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _AiFilterITunes)
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    res = await run_refresh(data_dir)
    assert res.applied is True
    assert res.staged is False

    generated_ids = {t.song.id for pl in res.playlists for t in pl.tracks}
    assert "aispam0001" not in generated_ids
    assert "aispam0002" not in generated_ids
    assert "okvid00001" in generated_ids

    raw_after = json.loads(lib_path.read_text(encoding="utf-8"))
    assert "aispam0001" not in raw_after["songs"]
    assert "aispam0002" not in raw_after["songs"]

    playlists_after = raw_after["playlists"]
    archives = [
        pl for pl in playlists_after if str(pl["id"]).startswith("mochy-discover-archive-daily-")
    ]
    assert len(archives) == 1
    assert archives[0]["isPinned"] is False
    assert archives[0]["songIds"] == [f"olddaily{i:03d}" for i in range(5)]

    mix1_entries = [pl for pl in playlists_after if pl["id"] == MANAGED_PLAYLIST_IDS[1]]
    assert len(mix1_entries) == 1
    assert mix1_entries[0]["isPinned"] is True
    assert mix1_entries[0]["songIds"] != [f"oldmix{idx:04d}" for idx in range(3)]
    assert not any(
        str(pl["id"]).startswith("mochy-discover-archive-mix") for pl in playlists_after
    )
    assert any(pl["id"] == "user-pl-1" for pl in playlists_after)


@pytest.mark.asyncio
async def test_refresh_aborts_safely_when_itunes_circuit_breaker_cuts_daily_below_half_playlist_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    lib_path = tmp_path / "Mochy" / "Library.json"
    _write_sample_library(lib_path, include_existing_managed=True)
    save_config(
        data_dir,
        AppConfig(mochy_library_path=lib_path, playlist_size=25, max_daily_mixes=2),
    )
    original_lib_bytes = lib_path.read_bytes()

    prior_staged = ManagedPlaylist(
        id=MANAGED_PLAYLIST_IDS[0],
        name="Discover Daily",
        description="Previous valid batch",
        cover="bl",
        tracks=[_ranked(f"priordly{i:03d}", f"Prior {i}", f"Artist {i}") for i in range(6)],
        generated_at_ms=1_797_200_000_000,
    )
    with StateStore(data_dir / "state.db") as store:
        store.save_staged_playlists([prior_staged], now_ms=1_797_200_000_000)

    class _BreakerDeezer(_StubDeezerClient):
        async def artist_related(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
            return []

    class _BreakerInnerTube(_StubInnerTubeClient):
        async def search_songs(self, query: str, limit: int = 10, **_kwargs: Any) -> list[SongItem]:
            return []

        async def related_songs(self, related_browse_id: str) -> list[SongItem]:
            return []

        async def artist_page(self, channel_id: str) -> dict[str, Any]:
            return {"name": "", "songs": [], "albums": [], "similar_artists": []}

        async def watch_next(self, video_id: str) -> tuple[list[SongItem], str | None]:
            songs = [
                _song(f"cbvid{idx:05d}", f"Breaker Song {idx}", f"CB Artist {idx}")
                for idx in range(1, 13)
            ]
            return (songs, None)

    class _BreakerITunes(_StubITunesClient):
        hit_terms: list[str] = []

        async def search_songs(
            self,
            term: str,
            *,
            country: str = "VN",
            limit: int = 5,
            cache_only: bool = False,
        ) -> ITunesSearchResult:
            if cache_only:
                return ITunesSearchResult(status="error", results=[], country=country)
            if len(type(self).hit_terms) < 6:
                type(self).hit_terms.append(term)
                return await super().search_songs(
                    term, country=country, limit=limit, cache_only=cache_only
                )
            return ITunesSearchResult(status="error", results=[], country=country)

    _BreakerITunes.hit_terms = []
    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _BreakerDeezer)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _BreakerInnerTube)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _BreakerITunes)
    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.probe_mochy_status",
        lambda _dir, saved_exe=None: MochyStatus(
            running=False, pid=None, exe_path=saved_exe, lock_held=False
        ),
    )

    res = await run_refresh(data_dir)
    assert res.applied is False
    assert res.staged is False
    assert "circuit breaker" in res.message.lower()
    assert len(res.playlists[0].tracks) == 6
    assert lib_path.read_bytes() == original_lib_bytes

    with StateStore(data_dir / "state.db") as store:
        assert store.has_pending_staged() is True
        kept = store.load_staged_playlists()
        assert [t.song.id for t in kept[0].tracks] == [f"priordly{i:03d}" for i in range(6)]
        assert store.last_refresh_date() is None


@pytest.mark.asyncio
async def test_smart_radio_filters_ai_candidates_via_human_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, _ = _setup_workspace(tmp_path)

    class _RadioFilterMcp:
        calls: list[tuple[str, Any]] = []

        def now_playing(self) -> dict[str, Any]:
            return {
                "status": "playing",
                "track": {
                    "video_id": "seedvid0001",
                    "title": "Tò Te",
                    "artists": ["Wren Evans"],
                },
            }

        def queue_list(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
            return {"items": [], "total": 0, "offset": 0}

        def queue_add_batch(
            self, video_ids: list[str], position: str = "next", batch_size: int = 5
        ) -> list[dict[str, Any]]:
            type(self).calls.append(("queue_add_batch", list(video_ids)))
            return [{"added": len(video_ids)}]

    class _RadioFilterDeezer(_StubDeezerClient):
        async def artist_related(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
            return []

        async def search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
            if "ndmt" in query.lower():
                return [
                    {
                        "id": 9101,
                        "title": "Spam Beat",
                        "artist": {"id": 910, "name": "NDMT"},
                    }
                ]
            return await super().search_tracks(query, limit=limit)

        async def search_artist(self, name: str) -> dict[str, Any] | None:
            if name.strip().lower() == "ndmt":
                return {"id": 910, "name": "NDMT"}
            return {"id": 101, "name": name}

        async def artist_details(self, artist_id: int) -> dict[str, Any] | None:
            if artist_id == 910:
                return {"id": 910, "name": "NDMT", "nb_fan": 0, "nb_album": 15}
            return {"id": 101, "name": "Human Radio", "nb_fan": 250, "nb_album": 8}

    class _RadioFilterInnerTube(_StubInnerTubeClient):
        async def search_songs(self, query: str, limit: int = 10, **_kwargs: Any) -> list[SongItem]:
            return []

        async def related_songs(self, related_browse_id: str) -> list[SongItem]:
            return []

        async def artist_page(self, channel_id: str) -> dict[str, Any]:
            return {"name": "", "songs": [], "albums": [], "similar_artists": []}

        async def watch_next(self, video_id: str) -> tuple[list[SongItem], str | None]:
            songs = [
                _song(f"okrad{idx:05d}", f"Human Radio Song {idx}", f"Human Radio {idx}")
                for idx in range(1, 6)
            ] + [
                _song("airad00001", "Spam Beat", "NDMT"),
                _song("airad00002", "Neon Dreams (Suno)", "AI Producer"),
            ]
            return (songs, None)

    _RadioFilterMcp.calls.clear()
    _StubITunesClient.closed_count = 0
    monkeypatch.setattr("mochy_discover.engine.pipeline.MochyMcpClient", _RadioFilterMcp)
    monkeypatch.setattr("mochy_discover.engine.pipeline.DeezerClient", _RadioFilterDeezer)
    monkeypatch.setattr("mochy_discover.engine.pipeline.InnerTubeClient", _RadioFilterInnerTube)
    monkeypatch.setattr("mochy_discover.engine.pipeline.ITunesClient", _StubITunesClient)

    tracks, _msg = await run_smart_radio(data_dir, seed_query=None, count=10, position="next")
    pushed_ids = [t.song.id for t in tracks]
    assert "airad00001" not in pushed_ids
    assert "airad00002" not in pushed_ids
    assert all(f"okrad{idx:05d}" in pushed_ids for idx in range(1, 6))
    assert _RadioFilterMcp.calls == [("queue_add_batch", pushed_ids)]
    assert _StubITunesClient.closed_count == 1

