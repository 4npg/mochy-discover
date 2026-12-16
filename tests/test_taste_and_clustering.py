"""Tests for Stage 1 taste profiling, skip inference, script detection, and clustering (Task 5)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.config import AppConfig, DEFAULT_BRIDGE_GENRES
from mochy_discover.db import StateStore
from mochy_discover.engine.taste import (
    TasteProfile,
    build_taste_profile,
    detect_script_language,
    infer_all_skips,
)
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    LibrarySong,
    PlayEvent,
    SkipEvent,
    SongItem,
)

DAY_MS = 86_400_000
MIN_MS = 60_000


def _make_song(
    video_id: str,
    title: str,
    artist_name: str,
    *,
    artist_id: str | None = None,
    duration: int | None = 200,
    play_count: int = 1,
    listened_ms: int = 0,
    last_played_at: int | None = None,
    liked_at: int | None = None,
) -> LibrarySong:
    return LibrarySong(
        id=video_id,
        item=SongItem(
            id=video_id,
            title=title,
            artists=[ArtistRef(name=artist_name, id=artist_id)],
            album=AlbumRef(name=f"{title} Album", id=f"MPREb_{video_id}"),
            duration=duration,
            thumbnail="",
            explicit=False,
            music_video_type="MUSIC_VIDEO_TYPE_ATV",
        ),
        liked_at=liked_at,
        last_played_at=last_played_at,
        play_count=play_count,
        listened_ms=listened_ms,
    )


def _empty_library(
    songs: dict[str, LibrarySong] | None = None,
    events: list[PlayEvent] | None = None,
    skips: list[SkipEvent] | None = None,
) -> LibraryData:
    return LibraryData(
        raw={},
        songs=songs or {},
        events=events or [],
        skips=skips or [],
        playlists=[],
    )


def _ytm_artist_response(name: str, similar: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "header": {
            "musicImmersiveHeaderRenderer": {
                "title": {"runs": [{"text": name}]},
            }
        },
        "contents": {
            "singleColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "musicCarouselShelfRenderer": {
                                                "contents": [
                                                    {
                                                        "musicTwoRowItemRenderer": {
                                                            "title": {"runs": [{"text": sim_name}]},
                                                            "navigationEndpoint": {
                                                                "browseEndpoint": {
                                                                    "browseId": sim_id,
                                                                    "browseEndpointContextSupportedConfigs": {
                                                                        "browseEndpointContextMusicConfig": {
                                                                            "pageType": "MUSIC_PAGE_TYPE_ARTIST"
                                                                        }
                                                                    },
                                                                }
                                                            },
                                                        }
                                                    }
                                                    for sim_name, sim_id in similar
                                                ]
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                ]
            }
        },
    }


def _null_clients(tmp_path: Path, name: str = "state.db") -> tuple[StateStore, DeezerClient, InnerTubeClient, httpx.AsyncClient]:
    store = StateStore(tmp_path / name)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        return httpx.Response(200, json={"contents": {}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
    innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtNull")
    return store, deezer, innertube, http


@pytest.mark.asyncio
async def test_completion_weight_time_decay_and_like_bonus(tmp_path: Path) -> None:
    now = 1_797_300_000_000
    songs = {
        # 90% today -> f(0.9) = 1.20
        "vid_90pct_00": _make_song("vid_90pct_00", "Song A", "Artist A", duration=200, last_played_at=now),
        # 20% today -> f(0.2) = 0.25
        "vid_20pct_00": _make_song("vid_20pct_00", "Song B", "Artist B", duration=200, last_played_at=now),
        # 55% today -> linear midpoint 0.25..1.0 = 0.625
        "vid_55pct_00": _make_song("vid_55pct_00", "Song C", "Artist C", duration=200, last_played_at=now),
        # 10% today -> <0.15 = 0.0 (not an inferred skip because duration=200? Wait: 20_000 < 30_000! Keep duration=None or play_time=20_000 on 150s -> 13.3%, wait: <30s is skip too; test <15% cleanly with 400s track and play_time=35_000 -> 8.75% >= 30s!)
        "vid_09pct_00": _make_song("vid_09pct_00", "Song D", "Artist D", duration=400, last_played_at=now),
        # 90% 21 days ago -> 1.20 * exp(-1)
        "vid_21d_0000": _make_song("vid_21d_0000", "Song E", "Artist E", duration=200, last_played_at=now - 21 * DAY_MS),
        # 150 days ago with play_count=5 -> 0.15 long-tail floor
        "vid_150d_pc5": _make_song("vid_150d_pc5", "Song F", "Artist F", duration=200, play_count=5, last_played_at=now - 150 * DAY_MS),
        # 150 days ago with play_count=2 -> 0.0
        "vid_150d_pc2": _make_song("vid_150d_pc2", "Song G", "Artist G", duration=200, play_count=2, last_played_at=now - 150 * DAY_MS),
        # 400 days ago with play_count=10 -> 0.0 (beyond 365d)
        "vid_400d_p10": _make_song("vid_400d_p10", "Song H", "Artist H", duration=200, play_count=10, last_played_at=now - 400 * DAY_MS),
        # playTime=0 fallback with listened_ms=0 -> default c=0.70 -> f(0.70) = 0.25 + (0.35/0.40)*0.75 = 0.90625
        "vid_pt0_def0": _make_song("vid_pt0_def0", "Song I", "Artist I", duration=200, play_count=1, listened_ms=0, last_played_at=now),
        # playTime=0 fallback with listened_ms=360_000 over 2 plays of 200s -> c=0.90 -> f(0.90) = 1.20
        "vid_pt0_est0": _make_song("vid_pt0_est0", "Song I2", "Artist I2", duration=200, play_count=2, listened_ms=360_000, last_played_at=now),
        # Liked today (0 plays) -> 1.50; Liked 400 days ago -> max(0.6, 1.5*exp(-400/120)) = 0.60
        "vid_like_now": _make_song("vid_like_now", "Song J", "Artist J", duration=200, play_count=0, liked_at=now),
        "vid_like_old": _make_song("vid_like_old", "Song K", "Artist K", duration=200, play_count=0, liked_at=now - 400 * DAY_MS),
        # Injected uninteracted song -> must NOT appear in heard_song_ids
        "vid_injected": _make_song("vid_injected", "Song L", "Artist L", duration=200, play_count=0, listened_ms=0, last_played_at=None, liked_at=None),
    }
    events = [
        PlayEvent("vid_90pct_00", now, 180_000),
        PlayEvent("vid_20pct_00", now, 40_000),
        PlayEvent("vid_55pct_00", now, 110_000),
        PlayEvent("vid_09pct_00", now, 35_000),
        PlayEvent("vid_21d_0000", now - 21 * DAY_MS, 180_000),
        PlayEvent("vid_150d_pc5", now - 150 * DAY_MS, 180_000),
        PlayEvent("vid_150d_pc2", now - 150 * DAY_MS, 180_000),
        PlayEvent("vid_400d_p10", now - 400 * DAY_MS, 180_000),
        PlayEvent("vid_pt0_def0", now, 0),
        PlayEvent("vid_pt0_est0", now, 0),
    ]
    lib = _empty_library(songs=songs, events=events)
    store, deezer, innertube, http = _null_clients(tmp_path)
    try:
        profile = await build_taste_profile(lib, AppConfig(), deezer, innertube, now)
    finally:
        await http.aclose()
        store.close()

    assert profile.song_scores["vid_90pct_00"] == pytest.approx(1.20, rel=1e-4)
    assert profile.song_scores["vid_20pct_00"] == pytest.approx(0.25, rel=1e-4)
    assert profile.song_scores["vid_90pct_00"] > profile.song_scores["vid_20pct_00"]
    assert profile.song_scores["vid_55pct_00"] == pytest.approx(0.625, rel=1e-4)
    assert profile.song_scores["vid_09pct_00"] == pytest.approx(0.0, abs=1e-9)
    assert profile.song_scores["vid_21d_0000"] == pytest.approx(1.20 * math.exp(-1.0), rel=1e-4)
    assert profile.song_scores["vid_150d_pc5"] == pytest.approx(0.15, rel=1e-4)
    assert profile.song_scores["vid_150d_pc2"] == pytest.approx(0.0, abs=1e-9)
    assert profile.song_scores["vid_400d_p10"] == pytest.approx(0.0, abs=1e-9)
    assert profile.song_scores["vid_pt0_def0"] == pytest.approx(0.90625, rel=1e-4)
    assert profile.song_scores["vid_pt0_est0"] == pytest.approx(1.20, rel=1e-4)
    assert profile.song_scores["vid_like_now"] == pytest.approx(1.50, rel=1e-4)
    assert profile.song_scores["vid_like_old"] == pytest.approx(0.60, rel=1e-4)
    assert "vid_injected" not in profile.heard_song_ids
    assert "vid_90pct_00" in profile.heard_song_ids
    assert "vid_like_now" in profile.heard_song_ids


@pytest.mark.asyncio
async def test_completion_weight_and_android_inferred_skip(tmp_path: Path) -> None:
    now = 1_797_300_000_000
    songs = {
        "and_skip_001": _make_song("and_skip_001", "Android Skipped", "AndroidSkipper", duration=200, last_played_at=now),
        "intro_000001": _make_song("intro_000001", "Short Intro", "IntroArtist", duration=35, last_played_at=now),
        "half_ok_0001": _make_song("half_ok_0001", "Short NonSkip", "HalfArtist", duration=42, last_played_at=now),
        "old_skip_001": _make_song("old_skip_001", "Stale Skip", "OldSkipArtist", duration=200, last_played_at=now - 35 * DAY_MS),
        # Hard ban artist: 4 skips (2 Desktop + 2 Android) and 0 completed plays
        "ban_track_01": _make_song("ban_track_01", "Ban 1", "HardBanArtist", duration=200, liked_at=now),
        "ban_track_02": _make_song("ban_track_02", "Ban 2", "HardBanArtist", duration=200),
        # Soft penalty artist: 3 skips and 2 completed plays -> net_skips = 3 - floor(2/2) = 2 -> penalty 0.40
        "soft_track_1": _make_song("soft_track_1", "Soft 1", "SoftPenaltyArtist", duration=200, last_played_at=now),
        "soft_track_2": _make_song("soft_track_2", "Soft 2", "SoftPenaltyArtist", duration=200, last_played_at=now),
        # Balanced artist: 2 skips and 4 completed plays -> net_skips = 2 - floor(4/2) = 0 -> no penalty
        "bal_track_01": _make_song("bal_track_01", "Bal 1", "BalancedArtist", duration=200, last_played_at=now),
        "bal_track_02": _make_song("bal_track_02", "Bal 2", "BalancedArtist", duration=200, last_played_at=now),
        # User-configured blocked artist
        "cfg_block_01": _make_song("cfg_block_01", "Blocked Track", "Blocked By User", duration=200, liked_at=now),
    }
    events = [
        # Android short playTime on 200s track -> inferred skip
        PlayEvent("and_skip_001", now - DAY_MS, 12_000),
        # 35s intro track (<40s) -> NOT inferred as skip
        PlayEvent("intro_000001", now - DAY_MS, 12_000),
        # 42s track played 25s (>= 50%) -> NOT inferred as skip
        PlayEvent("half_ok_0001", now - DAY_MS, 25_000),
        # playTime=0 -> NOT inferred as skip
        PlayEvent("half_ok_0001", now - 2 * DAY_MS, 0),
        # HardBanArtist: 2 Android inferred skips + 2 Desktop skips below, 0 completed plays
        PlayEvent("ban_track_01", now - 2 * DAY_MS, 10_000),
        PlayEvent("ban_track_02", now - 3 * DAY_MS, 15_000),
        # SoftPenaltyArtist: 2 completed plays (90%) + 3 skips (1 Android + 2 Desktop)
        PlayEvent("soft_track_1", now - 1 * DAY_MS, 180_000),
        PlayEvent("soft_track_1", now - 2 * DAY_MS, 180_000),
        PlayEvent("soft_track_2", now - 3 * DAY_MS, 10_000),
        # BalancedArtist: 4 completed plays + 2 skips
        PlayEvent("bal_track_01", now - 1 * DAY_MS, 180_000),
        PlayEvent("bal_track_01", now - 2 * DAY_MS, 180_000),
        PlayEvent("bal_track_01", now - 3 * DAY_MS, 180_000),
        PlayEvent("bal_track_01", now - 4 * DAY_MS, 180_000),
    ]
    skips = [
        SkipEvent("old_skip_001", ["OldSkipArtist"], now - 35 * DAY_MS),
        SkipEvent("ban_track_01", ["HardBanArtist"], now - 4 * DAY_MS),
        SkipEvent("ban_track_02", ["HardBanArtist"], now - 5 * DAY_MS),
        SkipEvent("soft_track_2", ["SoftPenaltyArtist"], now - 4 * DAY_MS),
        SkipEvent("soft_track_2", ["SoftPenaltyArtist"], now - 5 * DAY_MS),
        SkipEvent("bal_track_02", ["BalancedArtist"], now - 5 * DAY_MS),
        SkipEvent("bal_track_02", ["BalancedArtist"], now - 6 * DAY_MS),
    ]
    lib = _empty_library(songs=songs, events=events, skips=skips)

    skipped_ids, artist_skips = infer_all_skips(lib, now_ms=now, window_days=30)
    assert "and_skip_001" in skipped_ids
    assert "intro_000001" not in skipped_ids
    assert "half_ok_0001" not in skipped_ids
    assert "old_skip_001" not in skipped_ids
    assert artist_skips["androidskipper"] == 1
    assert artist_skips["hardbanartist"] == 4
    assert artist_skips["softpenaltyartist"] == 3
    assert artist_skips["balancedartist"] == 2
    assert "introartist" not in artist_skips

    cfg = AppConfig(blocked_artists=["Blocked By User"])
    store, deezer, innertube, http = _null_clients(tmp_path)
    try:
        profile = await build_taste_profile(lib, cfg, deezer, innertube, now)
    finally:
        await http.aclose()
        store.close()

    assert "and_skip_001" in profile.hard_skip_song_ids
    assert "intro_000001" not in profile.hard_skip_song_ids
    assert "hardbanartist" in profile.hard_ban_artists
    assert "blocked by user" in profile.hard_ban_artists
    assert "softpenaltyartist" not in profile.hard_ban_artists
    assert "balancedartist" not in profile.hard_ban_artists

    assert profile.artist_penalties["softpenaltyartist"] == pytest.approx(0.40, rel=1e-4)
    assert "balancedartist" not in profile.artist_penalties
    assert "hardbanartist" not in profile.top_artist_names
    assert "blocked by user" not in profile.top_artist_names

    # Verify soft penalty multiplied artist_scores for softpenaltyartist
    raw_soft_score = 1.20 * math.exp(-1.0 / 21.0) + 1.20 * math.exp(-2.0 / 21.0)
    assert profile.artist_scores["softpenaltyartist"] == pytest.approx(raw_soft_score * 0.40, rel=1e-4)


def test_latin_named_vietnamese_artist_detected_from_song_titles() -> None:
    assert detect_script_language(["Tình Yêu Vĩ Mô", "Cơn Đau"], "Wren Evans") == "vi"
    assert detect_script_language(["Call Me", "Tò Te Tí"], "Wren Evans") == "vi"
    assert detect_script_language(["Tình Yêu", "Chìa Khóa", "Lý Do"], "VSTRA") == "vi"
    assert detect_script_language(["Ti\u0300nh Y\u00eau Vi\u0303 M\u00f4"], "GREY D") == "vi"
    assert detect_script_language(["从前怕", "示弱"], "Du Xuanda") == "zh"
    assert detect_script_language(["봄날", "Butter"], "BTS") == "ko"
    assert detect_script_language(["Fly Me to the Moon", "Café Society", "Déjà Vu"], "Joytastic Sarah") == "en"
    assert detect_script_language(["夜に駆ける"], "YOASOBI") == "en"


@pytest.mark.asyncio
async def test_graph_clustering_separates_vpop_rap_and_cpop_deterministically(tmp_path: Path) -> None:
    now = 1_797_300_000_000

    # 12 artists across 3 ecosystems:
    # - 4 V-Pop (vi + Pop=132)
    # - 4 Rap Viet (vi + Rap=116)
    # - 4 C-Pop/K-Pop (zh + Asian=16, ko + Asian=16)
    artist_defs = [
        # (song_id, title, artist, ytm_id, dz_id, album_id, genre_id)
        ("v1", "Tình Yêu Vĩ Mô", "Wren Evans", "UCv1", 101, 1001, 132),
        ("v2", "Đưa Em Về Nhà", "GREY D", "UCv2", 102, 1002, 132),
        ("v3", "Phong", "VSTRA", "UCv3", 103, 1003, 132),
        ("v4", "Nàng Thơ", "Hoàng Dũng", "UCv4", 104, 1004, 132),
        ("r1", "Đánh Đổi", "Obito", "UCr1", 201, 2001, 116),
        ("r2", "Chìm Sâu", "MCK", "UCr2", 202, 2002, 116),
        ("r3", "An Thần", "Low G", "UCr3", 203, 2003, 116),
        ("r4", "Ngủ Một Mình", "HIEUTHUHAI", "UCr4", 204, 2004, 116),
        ("c1", "从前怕", "Du Xuanda", "UCc1", 301, 3001, 16),
        ("c2", "大鱼", "Zhou Shen", "UCc2", 302, 3002, 16),
        ("c3", "봄날", "BTS", "UCc3", 303, 3003, 16),
        ("c4", "밤편지", "IU", "UCc4", 304, 3004, 16),
    ]

    songs = {
        sid: _make_song(
            sid,
            title,
            artist,
            artist_id=ytm_id,
            duration=210,
            play_count=3,
            last_played_at=now - DAY_MS,
            liked_at=now - 2 * DAY_MS,
        )
        for sid, title, artist, ytm_id, _, _, _ in artist_defs
    }
    # Add a skipped track to verify top_song_ids excludes hard-skipped tracks
    songs["v_skip"] = _make_song("v_skip", "Bỏ Qua", "Wren Evans", artist_id="UCv1", duration=200, last_played_at=now)

    # Co-play sessions within each ecosystem (2 sessions each) + 1 weak cross-play
    events = [
        # Session 1 V-Pop
        PlayEvent("v1", now - 2 * DAY_MS, 200_000),
        PlayEvent("v2", now - 2 * DAY_MS + 4 * MIN_MS, 200_000),
        PlayEvent("v3", now - 2 * DAY_MS + 8 * MIN_MS, 200_000),
        PlayEvent("v4", now - 2 * DAY_MS + 12 * MIN_MS, 200_000),
        # Session 2 Rap Viet
        PlayEvent("r1", now - 4 * DAY_MS, 200_000),
        PlayEvent("r2", now - 4 * DAY_MS + 4 * MIN_MS, 200_000),
        PlayEvent("r3", now - 4 * DAY_MS + 8 * MIN_MS, 200_000),
        PlayEvent("r4", now - 4 * DAY_MS + 12 * MIN_MS, 200_000),
        # Session 3 C-Pop + K-Pop
        PlayEvent("c1", now - 6 * DAY_MS, 200_000),
        PlayEvent("c2", now - 6 * DAY_MS + 4 * MIN_MS, 200_000),
        PlayEvent("c3", now - 6 * DAY_MS + 8 * MIN_MS, 200_000),
        PlayEvent("c4", now - 6 * DAY_MS + 12 * MIN_MS, 200_000),
        # Skipped song event
        PlayEvent("v_skip", now - 1 * DAY_MS, 10_000),
    ]

    by_name = {a[2].lower(): a for a in artist_defs}
    by_dz_id = {a[4]: a for a in artist_defs}
    by_album_id = {a[5]: a for a in artist_defs}
    by_ytm_id = {a[3]: a for a in artist_defs}

    related_map = {
        101: [{"id": 102, "name": "GREY D"}, {"id": 103, "name": "VSTRA"}],
        102: [{"id": 101, "name": "Wren Evans"}, {"id": 104, "name": "Hoàng Dũng"}],
        103: [{"id": 101, "name": "Wren Evans"}, {"id": 104, "name": "Hoàng Dũng"}],
        104: [{"id": 102, "name": "GREY D"}],
        201: [{"id": 202, "name": "MCK"}, {"id": 203, "name": "Low G"}],
        202: [{"id": 201, "name": "Obito"}, {"id": 204, "name": "HIEUTHUHAI"}],
        203: [{"id": 201, "name": "Obito"}, {"id": 204, "name": "HIEUTHUHAI"}],
        204: [{"id": 202, "name": "MCK"}],
        301: [{"id": 302, "name": "Zhou Shen"}],
        302: [{"id": 301, "name": "Du Xuanda"}, {"id": 304, "name": "IU"}],
        303: [{"id": 304, "name": "IU"}],
        304: [{"id": 303, "name": "BTS"}, {"id": 302, "name": "Zhou Shen"}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            path = request.url.path
            if path == "/search/artist":
                q = str(request.url.params.get("q") or "").strip().lower()
                row = by_name.get(q)
                if row is None:
                    return httpx.Response(200, json={"data": []})
                return httpx.Response(200, json={"data": [{"id": row[4], "name": row[2]}]})
            if path.startswith("/artist/") and path.endswith("/related"):
                dz_id = int(path.split("/")[2])
                return httpx.Response(200, json={"data": related_map.get(dz_id, [])})
            if path.startswith("/artist/") and path.endswith("/albums"):
                dz_id = int(path.split("/")[2])
                row = by_dz_id.get(dz_id)
                if row is None:
                    return httpx.Response(200, json={"data": []})
                return httpx.Response(
                    200,
                    json={"data": [{"id": row[5], "title": f"{row[2]} LP", "record_type": "album"}]},
                )
            if path.startswith("/album/"):
                alb_id = int(path.split("/")[2])
                row = by_album_id.get(alb_id)
                if row is None:
                    return httpx.Response(404)
                return httpx.Response(200, json={"id": alb_id, "genre_id": row[6]})
            return httpx.Response(404)

        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        bid = str(body.get("browseId") or "")
        row = by_ytm_id.get(bid)
        if row is None:
            return httpx.Response(200, json={"contents": {}})
        sims = [
            (item["name"], by_name[item["name"].lower()][3])
            for item in related_map.get(row[4], [])
            if item["name"].lower() in by_name
        ]
        return httpx.Response(200, json=_ytm_artist_response(row[2], sims))

    lib = _empty_library(songs=songs, events=events)
    cfg = AppConfig(max_daily_mixes=3)

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtDet")
            profile1 = await build_taste_profile(lib, cfg, deezer, innertube, now)
            profile2 = await build_taste_profile(lib, cfg, deezer, innertube, now)
    finally:
        store.close()

    assert isinstance(profile1, TasteProfile)
    assert len(profile1.clusters) == 3
    assert profile1.clusters == profile2.clusters
    assert sum(c.weight for c in profile1.clusters) == pytest.approx(1.0, abs=1e-4)

    genres = {c.primary_genre for c in profile1.clusters}
    assert "v-pop" in genres
    assert "rap viet" in genres
    assert genres & {"c-pop", "k-pop"}

    by_genre = {c.primary_genre: c for c in profile1.clusters}
    assert set(by_genre["v-pop"].artist_names) == {"Wren Evans", "GREY D", "VSTRA", "Hoàng Dũng"}
    assert set(by_genre["rap viet"].artist_names) == {"Obito", "MCK", "Low G", "HIEUTHUHAI"}
    east_asian = by_genre.get("c-pop") or by_genre.get("k-pop")
    assert east_asian is not None
    assert set(east_asian.artist_names) == {"Du Xuanda", "Zhou Shen", "BTS", "IU"}

    assert by_genre["v-pop"].bridge_genres == DEFAULT_BRIDGE_GENRES["v-pop"]
    assert by_genre["rap viet"].bridge_genres == DEFAULT_BRIDGE_GENRES["rap viet"]
    assert "v_skip" not in by_genre["v-pop"].top_song_ids
    assert "v1" in by_genre["v-pop"].top_song_ids
    assert len(profile1.top_artist_names) == 12


@pytest.mark.asyncio
async def test_small_cluster_merge_and_cap_to_max_daily_mixes(tmp_path: Path) -> None:
    now = 1_797_300_000_000
    # 4 V-Pop + 4 Rap Viet + 3 C-Pop + 1 tiny outlier Jazz artist (<3 artists & <10% weight)
    defs = [
        ("v1", "Tình Yêu Vĩ Mô", "V1", 101, 1001, 132, 3),
        ("v2", "Đưa Em Về Nhà", "V2", 102, 1002, 132, 3),
        ("v3", "Cơn Đau", "V3", 103, 1003, 132, 3),
        ("v4", "Nàng Thơ", "V4", 104, 1004, 132, 3),
        ("r1", "Đánh Đổi", "R1", 201, 2001, 116, 3),
        ("r2", "Chìm Sâu", "R2", 202, 2002, 116, 3),
        ("r3", "An Thần", "R3", 203, 2003, 116, 3),
        ("r4", "Ngủ Một Mình", "R4", 204, 2004, 116, 3),
        ("c1", "从前怕", "C1", 301, 3001, 16, 3),
        ("c2", "大鱼", "C2", 302, 3002, 16, 3),
        ("c3", "示弱", "C3", 303, 3003, 16, 3),
        ("j1", "Fly Me to the Moon", "JazzOutlier", 401, 4001, 129, 1),
    ]
    songs = {}
    events = []
    for sid, title, artist, _, _, _, weight_mult in defs:
        songs[sid] = _make_song(sid, title, artist, duration=200, play_count=weight_mult, last_played_at=now)
        for i in range(weight_mult):
            events.append(PlayEvent(sid, now - (i + 1) * DAY_MS, 180_000))
    # Give outlier a tiny 20% play so it is <10% weight and <3 artists
    events = [e for e in events if e.song_id != "j1"]
    events.append(PlayEvent("j1", now - 20 * DAY_MS, 40_000))

    by_name = {d[2].lower(): d for d in defs}
    by_dz = {d[3]: d for d in defs}
    by_alb = {d[4]: d for d in defs}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            p = request.url.path
            if p == "/search/artist":
                q = str(request.url.params.get("q") or "").strip().lower()
                row = by_name.get(q)
                return httpx.Response(200, json={"data": [{"id": row[3], "name": row[2]}] if row else []})
            if p.startswith("/artist/") and p.endswith("/related"):
                return httpx.Response(200, json={"data": []})
            if p.startswith("/artist/") and p.endswith("/albums"):
                dz_id = int(p.split("/")[2])
                row = by_dz.get(dz_id)
                return httpx.Response(200, json={"data": [{"id": row[4], "title": "Alb"}] if row else []})
            if p.startswith("/album/"):
                alb_id = int(p.split("/")[2])
                row = by_alb.get(alb_id)
                return httpx.Response(200, json={"id": alb_id, "genre_id": row[5]}) if row else httpx.Response(404)
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        return httpx.Response(200, json={"contents": {}})

    lib = _empty_library(songs=songs, events=events)
    cfg = AppConfig(max_daily_mixes=3)
    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtMerge")
            profile = await build_taste_profile(lib, cfg, deezer, innertube, now)
    finally:
        store.close()

    assert 1 <= len(profile.clusters) <= 3
    all_clustered = {a for c in profile.clusters for a in c.artist_names}
    assert "JazzOutlier" in all_clustered
    assert all(len(c.artist_names) >= 3 for c in profile.clusters)
    assert all(c.weight >= 0.10 for c in profile.clusters)


@pytest.mark.asyncio
async def test_cold_start_library_with_3_artists_falls_back_to_single_cluster(tmp_path: Path) -> None:
    now = 1_797_300_000_000
    songs = {
        "cs1": _make_song("cs1", "Tình Yêu Vĩ Mô", "Wren Evans", artist_id="UC1", duration=210, last_played_at=now),
        "cs2": _make_song("cs2", "Đưa Em Về Nhà", "GREY D", artist_id="UC2", duration=200, last_played_at=now - DAY_MS),
        "cs3": _make_song("cs3", "Cơn Đau", "VSTRA", artist_id="UC3", duration=190, last_played_at=now - 2 * DAY_MS),
    }
    events = [
        PlayEvent("cs1", now, 200_000),
        PlayEvent("cs2", now - DAY_MS, 190_000),
        PlayEvent("cs3", now - 2 * DAY_MS, 180_000),
    ]
    lib = _empty_library(songs=songs, events=events)
    store, deezer, innertube, http = _null_clients(tmp_path, "cold.db")
    try:
        profile = await build_taste_profile(lib, AppConfig(), deezer, innertube, now)
        empty_profile = await build_taste_profile(_empty_library(), AppConfig(), deezer, innertube, now)
    finally:
        await http.aclose()
        store.close()

    assert len(profile.clusters) == 1
    c = profile.clusters[0]
    assert c.id == "cluster_1"
    assert c.weight == pytest.approx(1.0)
    assert c.language == "vi"
    assert c.primary_genre == "v-pop"
    assert c.bridge_genres == DEFAULT_BRIDGE_GENRES["v-pop"]
    assert set(c.artist_names) == {"Wren Evans", "GREY D", "VSTRA"}
    assert set(c.artist_ids) == {"UC1", "UC2", "UC3"}
    assert set(c.top_song_ids) == {"cs1", "cs2", "cs3"}

    assert empty_profile.clusters == []
    assert empty_profile.song_scores == {}
    assert empty_profile.artist_scores == {}


@pytest.mark.asyncio
async def test_caps_top_artists_at_15_and_clustering_at_40_and_handles_deezer_down(tmp_path: Path) -> None:
    now = 1_797_300_000_000
    # 45 artists: 22 V-Pop + 23 C-Pop, with Deezer returning 500s and YTM providing similar_artists
    songs: dict[str, LibrarySong] = {}
    events: list[PlayEvent] = []
    ytm_sims: dict[str, list[tuple[str, str]]] = {}

    for idx in range(45):
        is_vpop = idx < 22
        artist = f"Artist_{idx:02d}"
        ytm_id = f"UCart{idx:02d}"
        title = f"Tình Khúc {idx}" if is_vpop else f"繁星 {idx}"
        sid = f"trk_{idx:02d}"
        # Descending play_time / age so artist_00..artist_39 are strictly top 40
        songs[sid] = _make_song(
            sid,
            title,
            artist,
            artist_id=ytm_id,
            duration=200,
            play_count=1,
            last_played_at=now - idx * DAY_MS,
        )
        events.append(PlayEvent(sid, now - idx * DAY_MS, 180_000))
        if is_vpop and idx + 1 < 22:
            ytm_sims[ytm_id] = [(f"Artist_{idx + 1:02d}", f"UCart{idx + 1:02d}")]
        elif not is_vpop and idx + 1 < 45:
            ytm_sims[ytm_id] = [(f"Artist_{idx + 1:02d}", f"UCart{idx + 1:02d}")]

    deezer_search_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deezer_search_calls
        if request.url.host == "api.deezer.com":
            deezer_search_calls += 1
            return httpx.Response(500, text="Deezer Down")
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        bid = str(body.get("browseId") or "")
        return httpx.Response(200, json=_ytm_artist_response(bid, ytm_sims.get(bid, [])))

    store = StateStore(tmp_path / "cap40.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtCap")
            profile = await build_taste_profile(
                _empty_library(songs=songs, events=events), AppConfig(), deezer, innertube, now
            )
    finally:
        store.close()

    assert len(profile.top_artist_names) == 15
    assert "artist_00" in profile.top_artist_names
    assert "artist_15" not in profile.top_artist_names

    clustered_artists = {a for c in profile.clusters for a in c.artist_names}
    assert len(clustered_artists) == 40
    assert "Artist_44" not in clustered_artists
    # 40 artists * 3 attempts (initial + 2 retries in DeezerClient) = 120 calls (never 45*3=135)
    assert deezer_search_calls == 120
    assert len(profile.clusters) == 2
    assert {c.primary_genre for c in profile.clusters} == {"v-pop", "c-pop"}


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
