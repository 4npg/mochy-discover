"""Tests for Stage 2-4 retrieval, multi-signal ranking, and playlist/radio assembly (Task 7)."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.config import MANAGED_PLAYLIST_IDS, AppConfig
from mochy_discover.db import DAY_MS, StateStore
from mochy_discover.engine.matcher import canonical_track_key
from mochy_discover.engine.ranker import (
    assemble_daily_playlists,
    assemble_smart_radio,
    rank_candidates,
)
from mochy_discover.engine.retrieval import (
    retrieve_candidates,
    retrieve_radio_candidates,
    weighted_sample,
)
from mochy_discover.engine.taste import TasteProfile, normalize_artist_name
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    CandidateTrack,
    LibrarySong,
    RankedTrack,
    SongItem,
    TasteCluster,
)


def _make_song(
    video_id: str,
    title: str,
    artist: str = "Artist A",
    *,
    artist_id: str | None = "UCartA",
    duration: int | None = 205,
    music_video_type: str | None = "MUSIC_VIDEO_TYPE_ATV",
    album_name: str | None = "Test Album",
) -> SongItem:
    return SongItem(
        id=video_id,
        title=title,
        artists=[ArtistRef(name=artist, id=artist_id)] if artist else [],
        album=AlbumRef(name=album_name, id=f"MPREb_{video_id}") if album_name else None,
        duration=duration,
        thumbnail=f"https://img.example/{video_id}.jpg",
        explicit=False,
        music_video_type=music_video_type,
    )


def _make_lib_song(
    video_id: str,
    title: str,
    artist: str,
    *,
    artist_id: str | None = "UCseed1",
    duration: int = 205,
    play_count: int = 3,
    liked_at: int | None = 1_797_000_000_000,
    last_played_at: int | None = 1_797_100_000_000,
) -> LibrarySong:
    return LibrarySong(
        id=video_id,
        item=_make_song(video_id, title, artist, artist_id=artist_id, duration=duration),
        liked_at=liked_at,
        last_played_at=last_played_at,
        play_count=play_count,
        listened_ms=play_count * duration * 900,
    )


def _sample_taste(
    *,
    clusters: list[TasteCluster] | None = None,
    heard_song_ids: set[str] | None = None,
    hard_skip_song_ids: set[str] | None = None,
    hard_ban_artists: set[str] | None = None,
    artist_penalties: dict[str, float] | None = None,
) -> TasteProfile:
    default_clusters = (
        clusters
        if clusters is not None
        else [
        TasteCluster(
            id="cluster_1",
            name="V-Pop & Indie",
            language="vi",
            primary_genre="v-pop",
            bridge_genres=["v-ballad", "indie viet", "r&b viet"],
            weight=0.60,
            artist_names=["Wren Evans", "GREY D", "VSTRA"],
            artist_ids=["UCwren", "UCgreyd", "UCvstra"],
            top_song_ids=["heard_vp_01", "heard_vp_02"],
        ),
        TasteCluster(
            id="cluster_2",
            name="Rap Việt",
            language="vi",
            primary_genre="rap viet",
            bridge_genres=["melodic rap viet", "chill rap viet"],
            weight=0.40,
            artist_names=["Obito", "MCK", "Low G"],
            artist_ids=["UCobito", "UCmck", "UClowg"],
            top_song_ids=["heard_rp_01"],
        ),
    ]
    )
    return TasteProfile(
        song_scores={
            "heard_vp_01": 2.4,
            "heard_vp_02": 1.8,
            "heard_rp_01": 2.0,
        },
        artist_scores={
            "wren evans": 6.0,
            "grey d": 4.0,
            "vstra": 3.0,
            "obito": 5.0,
            "mck": 3.5,
            "low g": 2.5,
        },
        artist_penalties=artist_penalties or {},
        heard_song_ids=heard_song_ids if heard_song_ids is not None else {"heard_vp_01", "heard_vp_02", "heard_rp_01"},
        hard_skip_song_ids=hard_skip_song_ids or set(),
        hard_ban_artists=hard_ban_artists or set(),
        clusters=default_clusters,
        top_artist_names={"wren evans", "grey d", "vstra", "obito", "mck", "low g"},
    )


def test_weighted_sample_efraimidis_spirakis_behavior() -> None:
    rng = random.Random(123)
    assert weighted_sample([], 3, rng) == []
    assert weighted_sample([("a", 1.0)], 0, rng) == []
    assert weighted_sample([("zero", 0.0), ("neg", -2.0)], 2, rng) == []

    # Positive-weight items never include zero-weight item; k > len(pos) caps cleanly
    only_pos = weighted_sample([("zero", 0.0), ("x", 2.0), ("y", 1.0)], 5, rng)
    assert set(only_pos) == {"x", "y"}

    # Heavy weight wins significantly more often as first pick across independent trials
    heavy_wins = 0
    for seed in range(200):
        picked = weighted_sample([("heavy", 10.0), ("light", 1.0)], 1, random.Random(seed))
        assert len(picked) == 1
        if picked[0] == "heavy":
            heavy_wins += 1
    assert heavy_wins > 160


def test_ranker_boosts_multi_source_consensus_dedups_and_populates_reason(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    try:
        cfg = AppConfig()
        now_ms = 1_797_300_000_000
        taste = _sample_taste()

        # Candidate nominated by BOTH Deezer and YTM across different video_ids sharing canonical key
        s_consensus_v1 = _make_song("vidConsen01", "Nến Và Hoa (Official Audio)", "Rhymastic", music_video_type=None, album_name=None)
        s_consensus_v2 = _make_song("vidConsen02", "Nến và Hoa", "rhymastic", music_video_type="MUSIC_VIDEO_TYPE_ATV", album_name="Nến")
        # Single-source candidate with identical other signals
        s_single = _make_song("vidSingle01", "Bài Đơn Nguồn", "Suni Hạ Linh", music_video_type="MUSIC_VIDEO_TYPE_ATV")

        candidates = [
            CandidateTrack(
                source="deezer",
                layer="same_eco",
                arm_id="cluster_1:2hop_deezer",
                seed_label="Wren Evans",
                title="Nến Và Hoa (Official Audio)",
                artist="Rhymastic",
                video_id=s_consensus_v1.id,
                song_item=s_consensus_v1,
                deezer_rank=400_000,
                release_date="2026-11-01",
                cluster_id="cluster_1",
            ),
            CandidateTrack(
                source="ytm",
                layer="same_eco",
                arm_id="cluster_1:2hop_ytm",
                seed_label="GREY D",
                title="Nến và Hoa",
                artist="rhymastic",
                video_id=s_consensus_v2.id,
                song_item=s_consensus_v2,
                cluster_id="cluster_1",
            ),
            CandidateTrack(
                source="ytm",
                layer="same_eco",
                arm_id="cluster_1:2hop_ytm",
                seed_label="Wren Evans",
                title="Bài Đơn Nguồn",
                artist="Suni Hạ Linh",
                video_id=s_single.id,
                song_item=s_single,
                deezer_rank=400_000,
                release_date="2026-11-01",
                cluster_id="cluster_1",
            ),
        ]

        # Pin both arms identically via RNG determinism by updating arm priors sharply or checking fixed RNG
        store.update_arm("cluster_1:2hop_deezer", 20.0, 2.0, now_ms)
        store.update_arm("cluster_1:2hop_ytm", 20.0, 2.0, now_ms)

        ranked = rank_candidates(candidates, taste, store, cfg, now_ms, random.Random(42))
        assert len(ranked) == 2  # Canonical track key dedup collapsed v1 + v2

        top = ranked[0]
        second = ranked[1]
        assert top.song.id == "vidConsen02"  # Preferred ATV + album version
        assert second.song.id == "vidSingle01"
        assert top.score > second.score

        reason_lower = top.reason.lower()
        assert "wren evans" in reason_lower
        assert "grey d" in reason_lower
        assert "deezer" in reason_lower and "ytm" in reason_lower
        assert "consensus" in reason_lower
    finally:
        store.close()


def test_ranker_pop_sweet_spot_freshness_bandit_and_hard_filters(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    try:
        cfg = AppConfig(novelty_window_days=30, blocked_artists=["Blocked Singer"])
        now_ms = 1_797_300_000_000  # ~2026-12-15 UTC
        now_date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()

        taste = _sample_taste(
            hard_skip_song_ids={"vidSkipped1"},
            hard_ban_artists={"banned artist"},
            artist_penalties={"soft skipped artist": 0.40},
        )

        # Record a 10-day-old recommendation (must be filtered) and a 40-day-old recommendation (must pass)
        s_recent = _make_song("vidRecent30", "Recent Rec", "Artist R1")
        s_stale = _make_song("vidStale040", "Old Enough Rec", "Artist R2")
        store.record_recommendations(
            "mochy-discover-daily",
            [RankedTrack(s_recent, 0.8, "cluster_1:2hop_ytm", "same_eco", "cluster_1", "old")],
            now_ms=now_ms - 10 * DAY_MS,
        )
        store.record_recommendations(
            "mochy-discover-daily",
            [RankedTrack(s_stale, 0.8, "cluster_1:2hop_ytm", "same_eco", "cluster_1", "older")],
            now_ms=now_ms - 40 * DAY_MS,
        )

        # Boost one bandit arm heavily and penalize another
        store.update_arm("cluster_1:bridge:v-ballad", 50.0, 2.0, now_ms)
        store.update_arm("cluster_1:bridge:r&b_viet", 2.0, 50.0, now_ms)

        d_30 = (now_date - timedelta(days=30)).isoformat()
        d_120 = (now_date - timedelta(days=120)).isoformat()
        d_400 = (now_date - timedelta(days=400)).isoformat()
        d_900 = (now_date - timedelta(days=900)).isoformat()

        def cand(vid: str, title: str, artist: str, *, rank: int | None = None, rel: str | None = None, arm: str = "cluster_1:2hop_deezer", mvt: str | None = "MUSIC_VIDEO_TYPE_ATV") -> CandidateTrack:
            return CandidateTrack(
                source="deezer",
                layer="bridge" if "bridge" in arm else "same_eco",
                arm_id=arm,
                seed_label="Wren Evans",
                title=title,
                artist=artist,
                video_id=vid,
                song_item=_make_song(vid, title, artist, music_video_type=mvt),
                deezer_rank=rank,
                release_date=rel,
                cluster_id="cluster_1",
            )

        candidates = [
            cand("vidSweetPop", "Sweet Spot Track", "Artist SP", rank=400_000, rel=d_400),
            cand("vidNeutralP", "Neutral Pop Track", "Artist NP", rank=None, rel=d_400),
            cand("vidViralPop", "Overplayed Viral Hit", "Artist VP", rank=950_000, rel=d_400),
            cand("vidObscureP", "Ultra Obscure Track", "Artist OP", rank=15_000, rel=d_400),
            cand("vidFresh30d", "Fresh 30d", "Artist F1", rank=400_000, rel=d_30),
            cand("vidFresh120", "Fresh 120d", "Artist F2", rank=400_000, rel=d_120),
            cand("vidFresh900", "Old 900d", "Artist F3", rank=400_000, rel=d_900),
            cand("vidWinArm01", "Winning Arm", "Artist WA", rank=400_000, rel=d_400, arm="cluster_1:bridge:v-ballad"),
            cand("vidLosArm01", "Losing Arm", "Artist LA", rank=400_000, rel=d_400, arm="cluster_1:bridge:r&b_viet"),
            cand("vidSoftPen1", "Soft Penalized", "Soft Skipped Artist", rank=400_000, rel=d_400),
            # Filtered tracks:
            cand("vidRecent30", "Recent Rec", "Artist R1", rank=400_000, rel=d_30),
            cand("vidStale040", "Old Enough Rec", "Artist R2", rank=400_000, rel=d_400),
            cand("vidSkipped1", "Skipped Song", "Artist SK", rank=400_000, rel=d_30),
            cand("vidBanned01", "Banned Artist Song", "Banned Artist", rank=400_000, rel=d_30),
            cand("vidBlocked1", "Blocked Singer Song", "Blocked Singer", rank=400_000, rel=d_30),
            cand("vidJunkSped", "Song (Sped Up)", "Artist JK", rank=400_000, rel=d_30),
            cand("vidJunkUgc1", "UGC Upload", "Artist UG", rank=400_000, rel=d_30, mvt="MUSIC_VIDEO_TYPE_UGC"),
        ]

        # Make the same_eco arm deterministic prior mean match by setting identical arm on pop/fresh comparisons
        store.update_arm("cluster_1:2hop_deezer", 20.0, 20.0, now_ms)
        ranked = rank_candidates(candidates, taste, store, cfg, now_ms, random.Random(7))
        by_id = {r.song.id: r for r in ranked}

        # Hard filter assertions
        assert "vidRecent30" not in by_id
        assert "vidStale040" in by_id
        assert "vidSkipped1" not in by_id
        assert "vidBanned01" not in by_id
        assert "vidBlocked1" not in by_id
        assert "vidJunkSped" not in by_id
        assert "vidJunkUgc1" not in by_id

        # PopSweetSpot assertions
        assert by_id["vidSweetPop"].score > by_id["vidNeutralP"].score
        assert by_id["vidNeutralP"].score > by_id["vidViralPop"].score
        assert by_id["vidSweetPop"].score > by_id["vidObscureP"].score

        # Freshness assertions
        assert by_id["vidFresh30d"].score > by_id["vidFresh120"].score
        assert by_id["vidFresh120"].score > by_id["vidSweetPop"].score  # 120d (0.7) > 400d (0.4)
        assert by_id["vidSweetPop"].score > by_id["vidFresh900"].score  # 400d (0.4) > 900d (0.25)

        # Bandit assertions
        assert by_id["vidWinArm01"].score > by_id["vidLosArm01"].score

        # Soft artist skip penalty lowers score below clean artist with identical signals
        assert by_id["vidSoftPen1"].score < by_id["vidSweetPop"].score
    finally:
        store.close()


def test_assemble_daily_playlists_enforces_novelty_artist_caps_and_cross_playlist_dedup() -> None:
    now_ms = 1_797_300_000_000
    cfg = AppConfig(playlist_size=25, max_daily_mixes=3, mix_novelty_ratio=0.70)

    # Familiar songs across both clusters in LibraryData
    songs: dict[str, LibrarySong] = {}
    song_scores: dict[str, float] = {}
    heard_ids: set[str] = set()
    vp_top: list[str] = []
    rp_top: list[str] = []

    for i in range(12):
        sid = f"fam_vp_{i:02d}"
        artist = f"VP Fam Artist {i // 2}"  # max 2 per artist available
        songs[sid] = _make_lib_song(sid, f"VPop Familiar {i}", artist, artist_id=f"UCfvp{i}")
        song_scores[sid] = 3.0 - i * 0.1
        heard_ids.add(sid)
        vp_top.append(sid)

    for i in range(12):
        sid = f"fam_rp_{i:02d}"
        artist = f"RP Fam Artist {i // 2}"
        songs[sid] = _make_lib_song(sid, f"Rap Familiar {i}", artist, artist_id=f"UCfrp{i}")
        song_scores[sid] = 3.0 - i * 0.1
        heard_ids.add(sid)
        rp_top.append(sid)

    # Also add a skipped familiar song to verify familiar anchors never pick skipped songs
    songs["fam_vp_skip"] = _make_lib_song("fam_vp_skip", "Skipped Fam", "VP Fam Artist 0")
    heard_ids.add("fam_vp_skip")
    vp_top.append("fam_vp_skip")

    clusters = [
        TasteCluster(
            id="cluster_1",
            name="V-Pop & Indie",
            language="vi",
            primary_genre="v-pop",
            bridge_genres=["v-ballad", "indie viet"],
            weight=0.60,
            artist_names=[f"VP Fam Artist {i}" for i in range(6)],
            artist_ids=[f"UCfvp{i}" for i in range(6)],
            top_song_ids=vp_top,
        ),
        TasteCluster(
            id="cluster_2",
            name="Rap Việt",
            language="vi",
            primary_genre="rap viet",
            bridge_genres=["melodic rap viet"],
            weight=0.40,
            artist_names=[f"RP Fam Artist {i}" for i in range(6)],
            artist_ids=[f"UCfrp{i}" for i in range(6)],
            top_song_ids=rp_top,
        ),
    ]
    taste = TasteProfile(
        song_scores=song_scores,
        artist_scores={"wren evans": 5.0, "obito": 4.0},
        artist_penalties={},
        heard_song_ids=heard_ids,
        hard_skip_song_ids={"fam_vp_skip"},
        hard_ban_artists=set(),
        clusters=clusters,
        top_artist_names={"wren evans", "obito"},
    )
    library = LibraryData(raw={}, songs=songs, events=[], skips=[], playlists=[])

    # Build rich ranked pool for both clusters (each artist has 2 tracks to test max-1 in Daily vs max-2 in Mix,
    # plus a duplicate canonical upload of an already-heard song)
    ranked: list[RankedTrack] = [
        # Alternate upload of already-heard "VPop Familiar 0" with a new videoId -> must be excluded from Discover Daily & new mix slots
        RankedTrack(
            song=_make_song("new_dup_h00", "VPop Familiar 0 (Official Audio)", "VP Fam Artist 0"),
            score=0.999,
            arm_id="cluster_1:2hop_ytm",
            layer="same_eco",
            cluster_id="cluster_1",
            reason="2-hop via Wren Evans · source: ytm · consensus: 1x",
            bpm=100.0,
            is_familiar=False,
        ),
    ]

    for c_idx, cid in enumerate(("cluster_1", "cluster_2"), start=1):
        # 24 distinct artists * 2 tracks = 48 tracks per cluster across same_eco, bridge, fresh
        for a_idx in range(24):
            artist_name = f"New Artist C{c_idx}_{a_idx:02d}"
            layer = "bridge" if a_idx % 4 == 1 else ("fresh" if a_idx % 8 == 3 else "same_eco")
            for copy_idx in range(2):
                vid = f"new_c{c_idx}_a{a_idx:02d}_{copy_idx}"
                ranked.append(
                    RankedTrack(
                        song=_make_song(vid, f"Track {c_idx}-{a_idx}-{copy_idx}", artist_name),
                        score=0.95 - a_idx * 0.01 - copy_idx * 0.002,
                        arm_id=f"{cid}:{'bridge:v-ballad' if layer == 'bridge' else ('fresh_releases' if layer == 'fresh' else '2hop_deezer')}",
                        layer=layer,
                        cluster_id=cid,
                        reason=f"{layer} via seed",
                        bpm=float(80 + (a_idx * 3) % 50),
                        is_familiar=False,
                    )
                )

    playlists = assemble_daily_playlists(ranked, taste, library, cfg, now_ms, random.Random(99))
    assert [p.id for p in playlists] == [
        MANAGED_PLAYLIST_IDS[0],
        MANAGED_PLAYLIST_IDS[1],
        MANAGED_PLAYLIST_IDS[2],
    ]
    assert {p.cover for p in playlists}.issubset({"bl", "gt", "gb", "bd"})

    daily, mix1, mix2 = playlists
    assert len(daily.tracks) == 25
    assert len(mix1.tracks) == 25
    assert len(mix2.tracks) == 25

    # Discover Daily: 100% unheard (neither ID nor canonical key of heard/skipped), max 1 per artist, >= 4 per cluster
    daily_ids = {t.song.id for t in daily.tracks}
    daily_keys = {
        canonical_track_key(t.song.title, t.song.artists[0].name if t.song.artists else "")
        for t in daily.tracks
    }
    assert "new_dup_h00" not in daily_ids
    assert not (daily_ids & heard_ids)
    assert all(not t.is_familiar for t in daily.tracks)
    daily_artists = [normalize_artist_name(t.song.artists[0].name) for t in daily.tracks]
    assert len(set(daily_artists)) == 25  # max 1 per artist
    assert sum(1 for t in daily.tracks if t.cluster_id == "cluster_1") >= 4
    assert sum(1 for t in daily.tracks if t.cluster_id == "cluster_2") >= 4
    # Layer mix targets: ~25-35% bridge, ~10-15% fresh
    bridge_cnt = sum(1 for t in daily.tracks if t.layer == "bridge")
    fresh_cnt = sum(1 for t in daily.tracks if t.layer == "fresh")
    assert 5 <= bridge_cnt <= 10
    assert 2 <= fresh_cnt <= 5

    # Daily Mixes: ~70% unheard + ~30% familiar anchors, max 2/artist, no consecutive same artist
    seen_new_ids = set(daily_ids)
    seen_new_keys = set(daily_keys)
    for mix in (mix1, mix2):
        new_tracks = [t for t in mix.tracks if not t.is_familiar and t.song.id not in heard_ids]
        fam_tracks = [t for t in mix.tracks if t.is_familiar or t.song.id in heard_ids]
        assert 16 <= len(new_tracks) <= 19
        assert 6 <= len(fam_tracks) <= 9
        assert "fam_vp_skip" not in {t.song.id for t in mix.tracks}
        assert "new_dup_h00" not in {t.song.id for t in mix.tracks}
        assert all(t.song.id in heard_ids for t in fam_tracks)

        # Cross-playlist dedup for newly discovered tracks
        mix_new_ids = {t.song.id for t in new_tracks}
        mix_new_keys = {
            canonical_track_key(t.song.title, t.song.artists[0].name if t.song.artists else "")
            for t in new_tracks
        }
        assert not (mix_new_ids & seen_new_ids)
        assert not (mix_new_keys & seen_new_keys)
        seen_new_ids |= mix_new_ids
        seen_new_keys |= mix_new_keys

        # Max 2 per artist
        counts: dict[str, int] = {}
        for t in mix.tracks:
            aname = normalize_artist_name(t.song.artists[0].name)
            counts[aname] = counts.get(aname, 0) + 1
        assert max(counts.values()) <= 2

        # No consecutive same artist
        for prev_t, next_t in zip(mix.tracks, mix.tracks[1:]):
            assert normalize_artist_name(prev_t.song.artists[0].name) != normalize_artist_name(
                next_t.song.artists[0].name
            )

        # Familiar tracks are interleaved rather than dumped all at start or end
        fam_positions = [idx for idx, t in enumerate(mix.tracks) if t.is_familiar]
        assert fam_positions[0] >= 1
        assert fam_positions[-1] - fam_positions[0] >= 10
        assert all(b - a >= 2 for a, b in zip(fam_positions, fam_positions[1:]))

    # Deterministic case: even if an unplayed canonical duplicate has high score
    # and few library anchors exist, Daily Mix familiar slots must never emit the unplayed duplicate video_id.
    dup_only_cfg = AppConfig(playlist_size=4, max_daily_mixes=1, mix_novelty_ratio=0.50)
    dup_lib = LibraryData(
        raw={},
        songs={"fam_vp_00": songs["fam_vp_00"], "fam_vp_01": songs["fam_vp_01"]},
        events=[],
        skips=[],
        playlists=[],
    )
    dup_taste = TasteProfile(
        song_scores={"fam_vp_00": 0.1, "fam_vp_01": 0.1},
        artist_scores={"vp fam artist 0": 2.0},
        artist_penalties={},
        heard_song_ids={"fam_vp_00", "fam_vp_01"},
        hard_skip_song_ids=set(),
        hard_ban_artists=set(),
        clusters=[
            TasteCluster(
                id="cluster_1",
                name="V-Pop",
                language="vi",
                primary_genre="v-pop",
                bridge_genres=["v-ballad"],
                weight=1.0,
                artist_names=["VP Fam Artist 0"],
                artist_ids=[],
                top_song_ids=["fam_vp_00", "fam_vp_01"],
            )
        ],
        top_artist_names={"vp fam artist 0"},
    )
    dup_ranked = [
        RankedTrack(
            song=_make_song("new_dup_h00", "VPop Familiar 0 (Official Audio)", "VP Fam Artist 0"),
            score=50.0,
            arm_id="cluster_1:2hop_ytm",
            layer="same_eco",
            cluster_id="cluster_1",
            reason="dup",
            is_familiar=False,
        ),
        RankedTrack(
            song=_make_song("dup_new_001", "Brand New A", "New Artist 1"),
            score=0.9,
            arm_id="cluster_1:2hop_ytm",
            layer="same_eco",
            cluster_id="cluster_1",
            reason="new1",
            is_familiar=False,
        ),
        RankedTrack(
            song=_make_song("dup_new_002", "Brand New B", "New Artist 2"),
            score=0.8,
            arm_id="cluster_1:2hop_ytm",
            layer="same_eco",
            cluster_id="cluster_1",
            reason="new2",
            is_familiar=False,
        ),
    ]
    dup_pls = assemble_daily_playlists(dup_ranked, dup_taste, dup_lib, dup_only_cfg, now_ms, random.Random(7))
    dup_mix1_ids = {t.song.id for t in dup_pls[1].tracks}
    assert "new_dup_h00" not in dup_mix1_ids
    assert {"fam_vp_00", "fam_vp_01"} <= dup_mix1_ids


def test_assemble_daily_playlists_smooths_bpm_transitions() -> None:
    now_ms = 1_797_300_000_000
    cfg = AppConfig(playlist_size=6, max_daily_mixes=1, mix_novelty_ratio=1.0)
    cluster = TasteCluster(
        id="cluster_1",
        name="Mixed BPM",
        language="vi",
        primary_genre="v-pop",
        bridge_genres=["v-ballad"],
        weight=1.0,
        artist_names=["Seed"],
        artist_ids=["UCseed"],
        top_song_ids=[],
    )
    taste = TasteProfile(
        song_scores={},
        artist_scores={"seed": 1.0},
        artist_penalties={},
        heard_song_ids=set(),
        hard_skip_song_ids=set(),
        hard_ban_artists=set(),
        clusters=[cluster],
        top_artist_names={"seed"},
    )
    lib = LibraryData(raw={}, songs={}, events=[], skips=[], playlists=[])

    # Alternating wild BPM scores if sorted strictly by score: 70 -> 145 -> 72 -> 143 -> 75 -> 140
    # Total score-ordered jump = 75 + 73 + 71 + 68 + 65 = 352; BPM-walk jump = ~75
    specs = [
        ("vid_bpm_001", "A", 70.0, 0.99),
        ("vid_bpm_002", "B", 145.0, 0.98),
        ("vid_bpm_003", "C", 72.0, 0.97),
        ("vid_bpm_004", "D", 143.0, 0.96),
        ("vid_bpm_005", "E", 75.0, 0.95),
        ("vid_bpm_006", "F", 140.0, 0.94),
    ]
    ranked = [
        RankedTrack(
            song=_make_song(vid, f"Song {vid}", artist),
            score=score,
            arm_id="cluster_1:2hop_deezer",
            layer="same_eco",
            cluster_id="cluster_1",
            reason="test",
            bpm=bpm,
            is_familiar=False,
        )
        for vid, artist, bpm, score in specs
    ]

    playlists = assemble_daily_playlists(ranked, taste, lib, cfg, now_ms, random.Random(1))
    daily = playlists[0]
    bpms = [t.bpm for t in daily.tracks]
    assert all(b is not None for b in bpms)
    total_jump = sum(abs(b2 - b1) for b1, b2 in zip(bpms, bpms[1:]))  # type: ignore[operator]
    assert total_jump <= 85.0


def test_assemble_smart_radio_ratio_and_exclusions() -> None:
    seed = _make_song("seed_vid_01", "Seed Song", "Wren Evans", artist_id="UCwren")

    songs = {
        "seed_vid_01": _make_lib_song("seed_vid_01", "Seed Song", "Wren Evans"),
        "fam_q_00001": _make_lib_song("fam_q_00001", "In Queue Fam", "GREY D"),
        "fam_skip_01": _make_lib_song("fam_skip_01", "Skipped Fam", "VSTRA"),
        "fam_ok_0001": _make_lib_song("fam_ok_0001", "Familiar VPop 1", "GREY D"),
        "fam_ok_0002": _make_lib_song("fam_ok_0002", "Familiar VPop 2", "VSTRA"),
        "fam_ok_0003": _make_lib_song("fam_ok_0003", "Familiar VPop 3", "Hoàng Dũng"),
        "fam_other_1": _make_lib_song("fam_other_1", "Familiar Rap", "Obito"),
    }
    taste = TasteProfile(
        song_scores={
            "seed_vid_01": 3.0,
            "fam_q_00001": 2.9,
            "fam_skip_01": 2.8,
            "fam_ok_0001": 2.5,
            "fam_ok_0002": 2.2,
            "fam_ok_0003": 2.0,
            "fam_other_1": 2.9,
        },
        artist_scores={"wren evans": 5.0, "grey d": 4.0, "obito": 4.0},
        artist_penalties={},
        heard_song_ids=set(songs.keys()),
        hard_skip_song_ids={"fam_skip_01", "new_skip_01"},
        hard_ban_artists={"banned radio artist"},
        clusters=[
            TasteCluster(
                id="cluster_1",
                name="V-Pop",
                language="vi",
                primary_genre="v-pop",
                bridge_genres=["v-ballad"],
                weight=0.6,
                artist_names=["Wren Evans", "GREY D", "VSTRA", "Hoàng Dũng"],
                artist_ids=["UCwren", "UCgreyd", "UCvstra", "UChoang"],
                top_song_ids=["seed_vid_01", "fam_q_00001", "fam_skip_01", "fam_ok_0001", "fam_ok_0002", "fam_ok_0003"],
            ),
            TasteCluster(
                id="cluster_2",
                name="Rap",
                language="vi",
                primary_genre="rap viet",
                bridge_genres=["melodic rap viet"],
                weight=0.4,
                artist_names=["Obito"],
                artist_ids=["UCobito"],
                top_song_ids=["fam_other_1"],
            ),
        ],
        top_artist_names={"wren evans", "grey d", "obito"},
    )
    library = LibraryData(raw={}, songs=songs, events=[], skips=[], playlists=[])

    ranked = [
        # Seed duplicate (same videoId & canonical duplicate) -> both excluded
        RankedTrack(seed, 0.99, "radio:2hop_ytm", "same_eco", "cluster_1", "seed"),
        RankedTrack(_make_song("seed_dup_01", "Seed Song (Official Audio)", "Wren Evans"), 0.98, "radio:2hop_ytm", "same_eco", "cluster_1", "dup"),
        # Unplayed alternate uploads of heard songs -> must NOT leak into new OR familiar radio slots even with higher score
        RankedTrack(_make_song("fam_dup_001", "Familiar VPop 1 (Official Audio)", "GREY D"), 5.0, "cluster_1:2hop_ytm", "same_eco", "cluster_1", "dup", is_familiar=False),
        RankedTrack(_make_song("fam_dup_002", "Familiar VPop 2 (Official Audio)", "VSTRA"), 5.0, "cluster_1:2hop_ytm", "same_eco", "cluster_1", "dup", is_familiar=True),
        RankedTrack(_make_song("queue_new_1", "Already Queued New", "Radio Artist Q"), 0.97, "radio:2hop_ytm", "same_eco", "cluster_1", "q"),
        RankedTrack(_make_song("new_skip_01", "Skipped New", "Radio Artist S"), 0.96, "radio:2hop_ytm", "same_eco", "cluster_1", "sk"),
        RankedTrack(_make_song("banned_r_01", "Banned New", "Banned Radio Artist"), 0.95, "radio:2hop_ytm", "same_eco", "cluster_1", "ban"),
    ]
    for i in range(16):
        ranked.append(
            RankedTrack(
                song=_make_song(f"radio_new_{i:02d}", f"Radio New {i}", f"Radio Artist {i}"),
                score=0.90 - i * 0.01,
                arm_id="cluster_1:2hop_ytm",
                layer="same_eco",
                cluster_id="cluster_1",
                reason="radio",
                bpm=float(90 + i * 2),
                is_familiar=False,
            )
        )

    existing_queue_ids = {"queue_new_1", "fam_q_00001"}
    radio = assemble_smart_radio(
        ranked, seed, taste, library, AppConfig(), existing_queue_ids, count=15
    )

    assert len(radio) == 15
    radio_ids = {t.song.id for t in radio}
    assert "seed_vid_01" not in radio_ids
    assert "seed_dup_01" not in radio_ids
    assert "fam_dup_001" not in radio_ids
    assert "fam_dup_002" not in radio_ids
    assert not (radio_ids & existing_queue_ids)
    assert "fam_skip_01" not in radio_ids
    assert "new_skip_01" not in radio_ids
    assert "banned_r_01" not in radio_ids

    fam_tracks = [t for t in radio if t.is_familiar or t.song.id in taste.heard_song_ids]
    new_tracks = [t for t in radio if not t.is_familiar and t.song.id not in taste.heard_song_ids]
    assert len(new_tracks) == 12  # 80% of 15
    assert len(fam_tracks) == 3   # 20% of 15
    assert all(t.song.id in taste.heard_song_ids for t in fam_tracks)
    # Familiar tracks should prefer matching cluster (cluster_1)
    assert {t.song.id for t in fam_tracks} == {"fam_ok_0001", "fam_ok_0002", "fam_ok_0003"}


def _ytm_search_songs_payload(items: list[tuple[str, str, str, str]]) -> dict[str, Any]:
    """Build minimal YTM search response containing (video_id, title, artist, duration_str)."""
    return {
        "contents": {
            "tabbedSearchResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "musicShelfRenderer": {
                                                "contents": [
                                                    {
                                                        "musicResponsiveListItemRenderer": {
                                                            "flexColumns": [
                                                                {
                                                                    "musicResponsiveListItemFlexColumnRenderer": {
                                                                        "text": {
                                                                            "runs": [
                                                                                {
                                                                                    "text": title,
                                                                                    "navigationEndpoint": {
                                                                                        "watchEndpoint": {
                                                                                            "videoId": vid,
                                                                                            "watchEndpointMusicSupportedConfigs": {
                                                                                                "watchEndpointMusicConfig": {
                                                                                                    "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                                                                                                }
                                                                                            },
                                                                                        }
                                                                                    },
                                                                                }
                                                                            ]
                                                                        }
                                                                    }
                                                                },
                                                                {
                                                                    "musicResponsiveListItemFlexColumnRenderer": {
                                                                        "text": {
                                                                            "runs": [
                                                                                {"text": artist},
                                                                                {"text": " • "},
                                                                                {"text": dur_str},
                                                                            ]
                                                                        }
                                                                    }
                                                                },
                                                            ]
                                                        }
                                                    }
                                                    for vid, title, artist, dur_str in items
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
        }
    }


def _ytm_search_playlists_payload(playlists: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "contents": {
            "tabbedSearchResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "musicShelfRenderer": {
                                                "contents": [
                                                    {
                                                        "musicResponsiveListItemRenderer": {
                                                            "navigationEndpoint": {
                                                                "browseEndpoint": {
                                                                    "browseId": f"VL{pid}",
                                                                    "browseEndpointContextSupportedConfigs": {
                                                                        "browseEndpointContextMusicConfig": {
                                                                            "pageType": "MUSIC_PAGE_TYPE_PLAYLIST"
                                                                        }
                                                                    },
                                                                }
                                                            },
                                                            "flexColumns": [
                                                                {
                                                                    "musicResponsiveListItemFlexColumnRenderer": {
                                                                        "text": {"runs": [{"text": title}]}
                                                                    }
                                                                },
                                                                {
                                                                    "musicResponsiveListItemFlexColumnRenderer": {
                                                                        "text": {"runs": [{"text": "Community"}]}
                                                                    }
                                                                },
                                                            ],
                                                        }
                                                    }
                                                    for pid, title in playlists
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
        }
    }


def _ytm_playlist_browse_payload(items: list[tuple[str, str, str, str]]) -> dict[str, Any]:
    return {
        "contents": {
            "twoColumnBrowseResultsRenderer": {
                "secondaryContents": {
                    "sectionListRenderer": {
                        "contents": [
                            {
                                "musicPlaylistShelfRenderer": {
                                    "contents": [
                                        {
                                            "musicResponsiveListItemRenderer": {
                                                "flexColumns": [
                                                    {
                                                        "musicResponsiveListItemFlexColumnRenderer": {
                                                            "text": {
                                                                "runs": [
                                                                    {
                                                                        "text": title,
                                                                        "navigationEndpoint": {
                                                                            "watchEndpoint": {
                                                                                "videoId": vid,
                                                                                "watchEndpointMusicSupportedConfigs": {
                                                                                    "watchEndpointMusicConfig": {
                                                                                        "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                                                                                    }
                                                                                },
                                                                            }
                                                                        },
                                                                    }
                                                                ]
                                                            }
                                                        }
                                                    },
                                                    {
                                                        "musicResponsiveListItemFlexColumnRenderer": {
                                                            "text": {
                                                                "runs": [
                                                                    {"text": artist},
                                                                    {"text": " • "},
                                                                    {"text": dur_str},
                                                                ]
                                                            }
                                                        }
                                                    },
                                                ]
                                            }
                                        }
                                        for vid, title, artist, dur_str in items
                                    ]
                                }
                            }
                        ]
                    }
                }
            }
        }
    }


def _ytm_next_payload(queue_items: list[tuple[str, str, str]], related_id: str | None) -> dict[str, Any]:
    tabs: list[dict[str, Any]] = [
        {
            "tabRenderer": {
                "title": "Up next",
                "content": {
                    "musicQueueRenderer": {
                        "content": {
                            "playlistPanelRenderer": {
                                "contents": [
                                    {
                                        "playlistPanelVideoRenderer": {
                                            "videoId": vid,
                                            "title": {"runs": [{"text": title}]},
                                            "shortBylineText": {"runs": [{"text": artist}]},
                                            "lengthText": {"simpleText": "3:25"},
                                            "navigationEndpoint": {
                                                "watchEndpoint": {
                                                    "videoId": vid,
                                                    "watchEndpointMusicSupportedConfigs": {
                                                        "watchEndpointMusicConfig": {
                                                            "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                                                        }
                                                    },
                                                }
                                            },
                                        }
                                    }
                                    for vid, title, artist in queue_items
                                ]
                            }
                        }
                    }
                },
            }
        },
        {"tabRenderer": {"title": "Lyrics"}},
    ]
    if related_id:
        tabs.append(
            {
                "tabRenderer": {
                    "title": "Related",
                    "endpoint": {"browseEndpoint": {"browseId": related_id}},
                }
            }
        )
    return {
        "contents": {
            "singleColumnMusicWatchNextResultsRenderer": {
                "tabbedRenderer": {"watchNextTabbedResultsRenderer": {"tabs": tabs}}
            }
        }
    }


def _ytm_browse_songs_and_similar_payload(
    name: str,
    songs: list[tuple[str, str, str]],
    similar: list[tuple[str, str]],
    albums: list[tuple[str, str, str, int]] | None = None,
) -> dict[str, Any]:
    carousel_entries: list[dict[str, Any]] = [
        {
            "musicTwoRowItemRenderer": {
                "title": {"runs": [{"text": sim_name}]},
                "navigationEndpoint": {
                    "browseEndpoint": {
                        "browseId": sim_id,
                        "browseEndpointContextSupportedConfigs": {
                            "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ARTIST"}
                        },
                    }
                },
            }
        }
        for sim_name, sim_id in similar
    ]
    for alb_bid, alb_pid, alb_title, year in albums or []:
        carousel_entries.append(
            {
                "musicTwoRowItemRenderer": {
                    "title": {"runs": [{"text": alb_title}]},
                    "subtitle": {"runs": [{"text": "Single"}, {"text": " • "}, {"text": str(year)}]},
                    "navigationEndpoint": {
                        "browseEndpoint": {
                            "browseId": alb_bid,
                            "browseEndpointContextSupportedConfigs": {
                                "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ALBUM"}
                            },
                        }
                    },
                    "thumbnailOverlay": {
                        "musicItemThumbnailOverlayRenderer": {
                            "content": {
                                "musicPlayButtonRenderer": {
                                    "playNavigationEndpoint": {
                                        "watchPlaylistEndpoint": {"playlistId": alb_pid}
                                    }
                                }
                            }
                        }
                    },
                }
            }
        )

    return {
        "header": {"musicImmersiveHeaderRenderer": {"title": {"runs": [{"text": name}]}}},
        "contents": {
            "singleColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "musicShelfRenderer": {
                                                "contents": [
                                                    {
                                                        "musicResponsiveListItemRenderer": {
                                                            "flexColumns": [
                                                                {
                                                                    "musicResponsiveListItemFlexColumnRenderer": {
                                                                        "text": {
                                                                            "runs": [
                                                                                {
                                                                                    "text": title,
                                                                                    "navigationEndpoint": {
                                                                                        "watchEndpoint": {
                                                                                            "videoId": vid,
                                                                                            "watchEndpointMusicSupportedConfigs": {
                                                                                                "watchEndpointMusicConfig": {
                                                                                                    "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                                                                                                }
                                                                                            },
                                                                                        }
                                                                                    },
                                                                                }
                                                                            ]
                                                                        }
                                                                    }
                                                                },
                                                                {
                                                                    "musicResponsiveListItemFlexColumnRenderer": {
                                                                        "text": {"runs": [{"text": artist}]}
                                                                    }
                                                                },
                                                            ]
                                                        }
                                                    }
                                                    for vid, title, artist in songs
                                                ]
                                            }
                                        },
                                        {"musicCarouselShelfRenderer": {"contents": carousel_entries}},
                                    ]
                                }
                            }
                        }
                    }
                ]
            }
        },
    }


@pytest.mark.asyncio
async def test_retrieve_candidates_3_layers_deep_cuts_bridge_bandit_and_fresh_180d(
    tmp_path: Path,
) -> None:
    now_ms = 1_797_300_000_000
    now_date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()
    fresh_date = (now_date - timedelta(days=45)).isoformat()
    stale_date = (now_date - timedelta(days=260)).isoformat()

    cluster = TasteCluster(
        id="cluster_1",
        name="V-Pop",
        language="vi",
        primary_genre="v-pop",
        bridge_genres=["v-ballad", "indie viet", "lo-fi pop viet"],
        weight=1.0,
        artist_names=["Wren Evans"],
        artist_ids=["UCwren"],
        top_song_ids=["seed_song_1"],
    )
    taste = TasteProfile(
        song_scores={"seed_song_1": 3.0},
        artist_scores={"wren evans": 6.0, "known rel artist": 1.2},
        artist_penalties={},
        heard_song_ids={"seed_song_1"},
        hard_skip_song_ids=set(),
        hard_ban_artists={"banned rel"},
        clusters=[cluster],
        top_artist_names={"wren evans"},
    )
    library = LibraryData(
        raw={},
        songs={"seed_song_1": _make_lib_song("seed_song_1", "Tình Yêu Vĩ Mô", "Wren Evans", artist_id="UCwren")},
        events=[],
        skips=[],
        playlists=[],
    )

    store = StateStore(tmp_path / "state.db")
    # Strongly favor "v-ballad" and "indie viet" over "lo-fi pop viet" in Bandit
    store.update_arm("cluster_1:bridge:v-ballad", 60.0, 2.0, now_ms)
    store.update_arm("cluster_1:bridge:indie_viet", 50.0, 2.0, now_ms)
    store.update_arm("cluster_1:bridge:lo-fi_pop_viet", 2.0, 60.0, now_ms)

    seen_bridge_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            p = request.url.path
            if p == "/search/artist":
                return httpx.Response(200, json={"data": [{"id": 100, "name": "Wren Evans"}]})
            if p == "/artist/100/related":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 200, "name": "Known Rel Artist"},
                            {"id": 300, "name": "Brand New Rel"},
                            {"id": 999, "name": "Banned Rel"},
                        ]
                    },
                )
            if p == "/artist/100/radio":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 7001, "title": "Radio Gem", "duration": 205, "rank": 350_000, "artist": {"name": "Radio Artist"}},
                        ]
                    },
                )
            if p == "/artist/100/albums":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 5001, "title": "Fresh EP", "release_date": fresh_date},
                            {"id": 5002, "title": "Stale LP", "release_date": stale_date},
                        ]
                    },
                )
            if p == "/album/5001":
                return httpx.Response(
                    200,
                    json={
                        "id": 5001,
                        "title": "Fresh EP",
                        "release_date": fresh_date,
                        "tracks": {
                            "data": [
                                {"id": 8001, "title": "New Single 45d", "duration": 205, "rank": 320_000, "artist": {"name": "Wren Evans"}},
                            ]
                        },
                    },
                )
            if p == "/artist/200/top":
                # Known artist -> must skip top #1/#2 ("Known Hit 1", "Known Hit 2") and take deep cuts #3..
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 6001, "title": "Known Hit 1", "duration": 205, "rank": 900_000, "artist": {"name": "Known Rel Artist"}},
                            {"id": 6002, "title": "Known Hit 2", "duration": 205, "rank": 880_000, "artist": {"name": "Known Rel Artist"}},
                            {"id": 6003, "title": "Known Deep Cut 3", "duration": 205, "rank": 310_000, "artist": {"name": "Known Rel Artist"}},
                        ]
                    },
                )
            if p == "/artist/300/top":
                # Brand new artist -> includes #1/#2 as well as #3..
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 6101, "title": "Newcomer Top 1", "duration": 205, "rank": 300_000, "artist": {"name": "Brand New Rel"}},
                            {"id": 6102, "title": "Newcomer Top 2", "duration": 205, "rank": 290_000, "artist": {"name": "Brand New Rel"}},
                            {"id": 6103, "title": "Newcomer Deep 3", "duration": 205, "rank": 250_000, "artist": {"name": "Brand New Rel"}},
                        ]
                    },
                )
            if p.startswith("/track/"):
                tid = int(p.split("/")[2])
                return httpx.Response(
                    200,
                    json={"id": tid, "bpm": 116.0, "rank": 333_000, "release_date": fresh_date},
                )
            return httpx.Response(200, json={"data": []})

        if request.url.path == "/sw.js_data":
            return httpx.Response(404)

        endpoint = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))

        if endpoint == "next":
            return httpx.Response(
                200,
                json=_ytm_next_payload([("ytm_rd_0001", "YTM Radio Track", "YTM Radio Artist")], "MPTRt_seed1"),
            )
        if endpoint == "browse":
            bid = str(body.get("browseId") or "")
            if bid == "MPTRt_seed1":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Related",
                        [("ytm_rel_001", "YTM Related Song", "YTM Rel Artist")],
                        [],
                    ),
                )
            if bid == "UCwren":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Wren Evans",
                        [],
                        [("YTM Sim Artist", "UCsim1"), ("Banned Rel", "UCban1")],
                    ),
                )
            if bid == "UCsim1":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "YTM Sim Artist",
                        [("ytm_sim_001", "Sim Artist Song", "YTM Sim Artist")],
                        [],
                    ),
                )
            if bid.startswith("VL"):
                return httpx.Response(
                    200,
                    json=_ytm_playlist_browse_payload([("brg_pl_0001", "Bridge Playlist Gem", "Bridge Artist", "3:25")]),
                )
        if endpoint == "search":
            q = str(body.get("query") or "")
            params = str(body.get("params") or "")
            if params == "EgeKAQQoAEABagoQAxAEEAoQCRAF":
                return httpx.Response(200, json=_ytm_search_playlists_payload([("PLbridge1", "Indie Viet Mix")]))
            if q in {"v-ballad", "indie viet", "lo-fi pop viet"}:
                seen_bridge_queries.append(q)
                return httpx.Response(
                    200,
                    json=_ytm_search_songs_payload([(f"brg_{q[:3]}_001", f"Bridge {q}", "Bridge Singer", "3:25")]),
                )
            # Exact track resolution searches for Deezer candidates
            lookup = {
                "Radio Artist Radio Gem": ("dz_ytm_rad1", "Radio Gem", "Radio Artist", "3:25"),
                "Wren Evans New Single 45d": ("dz_ytm_fr45", "New Single 45d", "Wren Evans", "3:25"),
                "Known Rel Artist Known Deep Cut 3": ("dz_ytm_kdc3", "Known Deep Cut 3", "Known Rel Artist", "3:25"),
                "Brand New Rel Newcomer Top 1": ("dz_ytm_nt01", "Newcomer Top 1", "Brand New Rel", "3:25"),
                "Brand New Rel Newcomer Top 2": ("dz_ytm_nt02", "Newcomer Top 2", "Brand New Rel", "3:25"),
                "Brand New Rel Newcomer Deep 3": ("dz_ytm_nd03", "Newcomer Deep 3", "Brand New Rel", "3:25"),
            }
            if q in lookup:
                return httpx.Response(200, json=_ytm_search_songs_payload([lookup[q]]))
            return httpx.Response(200, json=_ytm_search_songs_payload([]))

        return httpx.Response(200, json={"contents": {}})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtRet")
            candidates = await retrieve_candidates(
                taste, library, AppConfig(), deezer, innertube, store, now_ms, random.Random(11)
            )
    finally:
        store.close()

    by_vid = {(c.video_id or (c.song_item.id if c.song_item else None), c.layer): c for c in candidates}
    all_vids = {v for v, _ in by_vid}

    # Layer A: Deezer deep cuts (#3 for known, #1..#3 for new) + radio + YTM radio/related/similar
    assert ("dz_ytm_kdc3", "same_eco") in by_vid
    assert "Known Hit 1" not in {c.title for c in candidates}
    assert "Known Hit 2" not in {c.title for c in candidates}
    assert ("dz_ytm_nt01", "same_eco") in by_vid
    assert ("dz_ytm_nd03", "same_eco") in by_vid
    assert ("dz_ytm_rad1", "same_eco") in by_vid
    assert ("ytm_rd_0001", "same_eco") in by_vid
    assert ("ytm_rel_001", "same_eco") in by_vid
    assert ("ytm_sim_001", "same_eco") in by_vid
    # Banned artist never enters
    assert all("banned" not in c.artist.lower() for c in candidates)

    # Layer A Deezer resolved candidates have bpm/rank/release_date annotated
    deep_cut = by_vid[("dz_ytm_kdc3", "same_eco")]
    assert deep_cut.bpm == 116.0
    assert deep_cut.deezer_rank is not None
    assert deep_cut.release_date == fresh_date

    # Layer B: Bandit picked top 2 favored bridge genres ("v-ballad", "indie viet"), NOT "lo-fi pop viet"
    assert set(seen_bridge_queries) == {"v-ballad", "indie viet"}
    assert "brg_pl_0001" in all_vids

    # Layer C: Fresh <=180d release included, >180d excluded
    assert ("dz_ytm_fr45", "fresh") in by_vid
    assert "Stale LP" not in {c.album for c in candidates if c.album}

    # seed_song_title is populated only on song-seed expansions, never artist/bridge/fresh seeds
    assert by_vid[("ytm_rd_0001", "same_eco")].seed_song_title == "Tình Yêu Vĩ Mô"
    assert by_vid[("ytm_rel_001", "same_eco")].seed_song_title == "Tình Yêu Vĩ Mô"
    assert by_vid[("ytm_sim_001", "same_eco")].seed_song_title is None
    assert by_vid[("dz_ytm_fr45", "fresh")].seed_song_title is None
    assert by_vid[("brg_pl_0001", "bridge")].seed_song_title is None


@pytest.mark.asyncio
async def test_retrieval_degrades_gracefully_when_deezer_is_down(tmp_path: Path) -> None:
    now_ms = 1_797_300_000_000
    now_year = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).year
    taste = _sample_taste(
        clusters=[
            TasteCluster(
                id="cluster_1",
                name="V-Pop",
                language="vi",
                primary_genre="v-pop",
                bridge_genres=["v-ballad", "indie viet"],
                weight=1.0,
                artist_names=["Wren Evans"],
                artist_ids=["UCwren"],
                top_song_ids=["seed_ytm_1"],
            )
        ]
    )
    library = LibraryData(
        raw={},
        songs={"seed_ytm_1": _make_lib_song("seed_ytm_1", "Seed", "Wren Evans", artist_id="UCwren")},
        events=[],
        skips=[],
        playlists=[],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(503, text="Deezer offline")
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)

        endpoint = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if endpoint == "next":
            return httpx.Response(
                200,
                json=_ytm_next_payload([("ytm_only_rd1", "YTM Only Radio", "YTM Artist 1")], "MPTRt_only"),
            )
        if endpoint == "browse":
            bid = str(body.get("browseId") or "")
            if bid == "MPTRt_only":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Related",
                        [("ytm_only_rl1", "YTM Only Related", "YTM Artist 2")],
                        [],
                    ),
                )
            if bid == "UCwren":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Wren Evans",
                        [],
                        [("YTM Only Sim", "UCsimOnly")],
                        albums=[("MPREb_fresh", "OLAK5uy_fresh1", "New YTM EP", now_year)],
                    ),
                )
            if bid == "UCsimOnly":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "YTM Only Sim",
                        [("ytm_only_sm1", "YTM Only Sim Song", "YTM Only Sim")],
                        [],
                    ),
                )
            if bid == "VLOLAK5uy_fresh1":
                return httpx.Response(
                    200,
                    json=_ytm_playlist_browse_payload([("ytm_only_fr1", "YTM Fresh Release", "Wren Evans", "3:15")]),
                )
            if bid.startswith("VL"):
                return httpx.Response(
                    200,
                    json=_ytm_playlist_browse_payload([("ytm_only_pl1", "YTM Bridge PL", "Bridge PL Artist", "3:10")]),
                )
        if endpoint == "search":
            params = str(body.get("params") or "")
            if params == "EgeKAQQoAEABagoQAxAEEAoQCRAF":
                return httpx.Response(200, json=_ytm_search_playlists_payload([("PLytmOnly", "V-Ballad Mix")]))
            return httpx.Response(
                200,
                json=_ytm_search_songs_payload([("ytm_only_bg1", "YTM Bridge Song", "Bridge Artist", "3:20")]),
            )
        return httpx.Response(200, json={"contents": {}})

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtDown")
            candidates = await retrieve_candidates(
                taste, library, AppConfig(), deezer, innertube, store, now_ms, random.Random(5)
            )
    finally:
        store.close()

    assert candidates
    layers = {c.layer for c in candidates}
    vids = {c.video_id or (c.song_item.id if c.song_item else None) for c in candidates}
    assert "same_eco" in layers
    assert "bridge" in layers
    assert "fresh" in layers
    assert {"ytm_only_rd1", "ytm_only_rl1", "ytm_only_sm1", "ytm_only_bg1", "ytm_only_fr1"} <= vids


@pytest.mark.asyncio
async def test_retrieve_radio_candidates_unclustered_seed_and_deezer_down(tmp_path: Path) -> None:
    now_ms = 1_797_300_000_000
    seed_song = _make_song("seed_radio_1", "Tình Yêu Mới", "Unknown VN Singer", artist_id="UCunk")
    taste = _sample_taste(clusters=[])  # Empty clusters -> unclustered seed path
    store = StateStore(tmp_path / "state.db")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(500, text="Deezer error")
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if endpoint == "next":
            return httpx.Response(
                200,
                json=_ytm_next_payload([("rad_ytm_001", "Radio Next", "Artist R")], "MPTRt_rad"),
            )
        if endpoint == "browse":
            bid = str(body.get("browseId") or "")
            if bid == "MPTRt_rad":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Related",
                        [("rad_rel_001", "Radio Rel", "Artist RR")],
                        [],
                    ),
                )
            if bid == "UCunk":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Unknown VN Singer",
                        [],
                        [("Sim VN", "UCsimvn")],
                    ),
                )
            if bid == "UCsimvn":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Sim VN",
                        [("rad_sim_001", "Sim VN Song", "Sim VN")],
                        [],
                    ),
                )
        if endpoint == "search":
            return httpx.Response(
                200,
                json=_ytm_search_songs_payload([("rad_brg_001", "V-Ballad Track", "Ballad Artist", "3:30")]),
            )
        return httpx.Response(200, json={"contents": {}})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtRad")
            cands = await retrieve_radio_candidates(
                seed_song, taste, AppConfig(), deezer, innertube, store, now_ms
            )
    finally:
        store.close()

    vids = {c.video_id or (c.song_item.id if c.song_item else None) for c in cands}
    assert {"rad_ytm_001", "rad_rel_001", "rad_sim_001", "rad_brg_001"} <= vids


def test_assemble_daily_playlists_cold_start_and_empty_ranked() -> None:
    now_ms = 1_797_300_000_000
    cfg = AppConfig(playlist_size=10, max_daily_mixes=3, mix_novelty_ratio=0.70)
    empty_taste = _sample_taste(clusters=[], heard_song_ids=set())
    empty_lib = LibraryData(raw={}, songs={}, events=[], skips=[], playlists=[])

    empty_playlists = assemble_daily_playlists([], empty_taste, empty_lib, cfg, now_ms, random.Random(1))
    assert len(empty_playlists) == 1
    assert empty_playlists[0].id == MANAGED_PLAYLIST_IDS[0]
    assert empty_playlists[0].tracks == []

    # 1-cluster cold-start with 14 new tracks + 4 familiar tracks -> Daily + Mix 1, zero new overlap
    fam_songs = {
        f"cs_fam_{i}": _make_lib_song(f"cs_fam_{i}", f"Cold Fam {i}", f"Cold Fam Artist {i}")
        for i in range(4)
    }
    cold_cluster = TasteCluster(
        id="cluster_1",
        name="V-Pop",
        language="vi",
        primary_genre="v-pop",
        bridge_genres=["v-ballad"],
        weight=1.0,
        artist_names=[f"Cold Fam Artist {i}" for i in range(4)],
        artist_ids=[],
        top_song_ids=list(fam_songs.keys()),
    )
    cold_taste = TasteProfile(
        song_scores={sid: 2.0 for sid in fam_songs},
        artist_scores={f"cold fam artist {i}": 2.0 for i in range(4)},
        artist_penalties={},
        heard_song_ids=set(fam_songs.keys()),
        hard_skip_song_ids=set(),
        hard_ban_artists=set(),
        clusters=[cold_cluster],
        top_artist_names={f"cold fam artist {i}" for i in range(4)},
    )
    cold_lib = LibraryData(raw={}, songs=fam_songs, events=[], skips=[], playlists=[])
    cold_ranked = [
        RankedTrack(
            song=_make_song(f"cs_new_{i:02d}", f"Cold New {i}", f"Cold New Artist {i}"),
            score=0.9 - i * 0.01,
            arm_id="cluster_1:2hop_ytm",
            layer="same_eco",
            cluster_id="cluster_1",
            reason="cold",
            bpm=100.0 + i,
            is_familiar=False,
        )
        for i in range(18)
    ]
    cold_pls = assemble_daily_playlists(cold_ranked, cold_taste, cold_lib, cfg, now_ms, random.Random(3))
    assert [p.id for p in cold_pls] == [MANAGED_PLAYLIST_IDS[0], MANAGED_PLAYLIST_IDS[1]]
    daily_ids = {t.song.id for t in cold_pls[0].tracks}
    mix1_new_ids = {t.song.id for t in cold_pls[1].tracks if not t.is_familiar}
    assert len(daily_ids) == 10
    assert not (daily_ids & mix1_new_ids)
    assert len({t.song.id for t in cold_pls[1].tracks if t.is_familiar}) == 3


@pytest.mark.asyncio
async def test_retrieval_degrades_gracefully_when_innertube_is_down(tmp_path: Path) -> None:
    now_ms = 1_797_300_000_000
    taste = _sample_taste(
        clusters=[
            TasteCluster(
                id="cluster_1",
                name="V-Pop",
                language="vi",
                primary_genre="v-pop",
                bridge_genres=["v-ballad"],
                weight=1.0,
                artist_names=["Wren Evans"],
                artist_ids=["UCwren"],
                top_song_ids=["seed_1"],
            )
        ]
    )
    library = LibraryData(
        raw={},
        songs={"seed_1": _make_lib_song("seed_1", "Seed", "Wren Evans", artist_id="UCwren")},
        events=[],
        skips=[],
        playlists=[],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            p = request.url.path
            if p == "/search/artist":
                return httpx.Response(200, json={"data": [{"id": 100, "name": "Wren Evans"}]})
            if p == "/artist/100/related":
                return httpx.Response(200, json={"data": [{"id": 200, "name": "Rel Artist"}]})
            if p == "/artist/200/top":
                return httpx.Response(
                    200,
                    json={"data": [{"id": 9001, "title": "Song", "duration": 200, "artist": {"name": "Rel Artist"}}]},
                )
            return httpx.Response(200, json={"data": []})
        return httpx.Response(503, text="InnerTube offline")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtOut")
            cands = await retrieve_candidates(
                taste, library, AppConfig(), deezer, innertube, store, now_ms, random.Random(2)
            )
    finally:
        store.close()

    assert cands == []


@pytest.mark.asyncio
@pytest.mark.filterwarnings("error::RuntimeWarning")
@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
async def test_retrieve_candidates_caps_ytm_fresh_albums_without_unawaited_coroutine_warning(
    tmp_path: Path,
) -> None:
    now_ms = 1_797_300_000_000
    now_year = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).year
    taste = _sample_taste(
        clusters=[
            TasteCluster(
                id="cluster_1",
                name="V-Pop",
                language="vi",
                primary_genre="v-pop",
                bridge_genres=[],
                weight=1.0,
                artist_names=["Wren Evans"],
                artist_ids=["UCwren"],
                top_song_ids=[],
            )
        ]
    )
    library = LibraryData(raw={}, songs={}, events=[], skips=[], playlists=[])
    cfg = AppConfig(layer_weights={"same_eco": 0.0, "bridge": 0.0, "fresh": 1.0})

    # Return 16 distinct fresh albums (> 12 cap) on the artist page
    many_albums = [
        (f"MPREb_alb_{i:02d}", f"OLAK5uy_alb_{i:02d}", f"Fresh Album {i:02d}", now_year)
        for i in range(16)
    ]
    fetched_playlists: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if endpoint == "browse":
            bid = str(body.get("browseId") or "")
            if bid == "UCwren":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Wren Evans",
                        [],
                        [],
                        albums=many_albums,
                    ),
                )
            if bid.startswith("VLOLAK5uy_alb_"):
                fetched_playlists.append(bid)
                idx = bid.rsplit("_", 1)[-1]
                return httpx.Response(
                    200,
                    json=_ytm_playlist_browse_payload(
                        [(f"ytm_cap_fr_{idx}", f"Fresh Track {idx}", "Wren Evans", "3:15")]
                    ),
                )
        return httpx.Response(200, json={"contents": {}})

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtCap")
            cands = await retrieve_candidates(
                taste, library, cfg, deezer, innertube, store, now_ms, random.Random(1)
            )
    finally:
        store.close()

    assert len(fetched_playlists) == 12
    assert len(cands) == 12


@pytest.mark.asyncio
async def test_retrieve_candidates_fresh_album_skips_heard_skipped_and_junk_tracks(
    tmp_path: Path,
) -> None:
    now_ms = 1_797_300_000_000
    now_date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()
    fresh_date = (now_date - timedelta(days=10)).isoformat()

    heard_dz_song = _make_lib_song("lib_heard_dz", "Heard Fresh Track", "Wren Evans", artist_id="UCwren")
    heard_ytm_song = _make_lib_song("ytm_fr_heard", "YTM Heard Track", "Wren Evans", artist_id="UCwren")
    skip_ytm_song = _make_lib_song("ytm_fr_skip", "YTM Skipped Track", "Wren Evans", artist_id="UCwren")

    taste = _sample_taste(
        clusters=[
            TasteCluster(
                id="cluster_1",
                name="V-Pop",
                language="vi",
                primary_genre="v-pop",
                bridge_genres=[],
                weight=1.0,
                artist_names=["Wren Evans"],
                artist_ids=["UCwren"],
                top_song_ids=[],
            )
        ],
        heard_song_ids={"lib_heard_dz", "ytm_fr_heard"},
        hard_skip_song_ids={"ytm_fr_skip"},
    )
    library = LibraryData(
        raw={},
        songs={
            "lib_heard_dz": heard_dz_song,
            "ytm_fr_heard": heard_ytm_song,
            "ytm_fr_skip": skip_ytm_song,
        },
        events=[],
        skips=[],
        playlists=[],
    )
    cfg = AppConfig(layer_weights={"same_eco": 0.0, "bridge": 0.0, "fresh": 1.0})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            p = request.url.path
            if p == "/search/artist":
                return httpx.Response(200, json={"data": [{"id": 100, "name": "Wren Evans"}]})
            if p == "/artist/100/albums":
                return httpx.Response(
                    200,
                    json={"data": [{"id": 5001, "title": "Fresh LP", "release_date": fresh_date}]},
                )
            if p == "/album/5001":
                return httpx.Response(
                    200,
                    json={
                        "id": 5001,
                        "title": "Fresh LP",
                        "release_date": fresh_date,
                        "tracks": {
                            "data": [
                                {"id": 9101, "title": "Heard Fresh Track", "duration": 200, "artist": {"name": "Wren Evans"}},
                                {"id": 9102, "title": "Fresh Junk (Remix)", "duration": 200, "artist": {"name": "Wren Evans"}},
                                {"id": 9103, "title": "Fresh Pick Three", "duration": 200, "artist": {"name": "Wren Evans"}},
                                {"id": 9104, "title": "Fresh Pick Four", "duration": 200, "artist": {"name": "Wren Evans"}},
                            ]
                        },
                    },
                )
            if p.startswith("/track/"):
                tid = int(p.split("/")[2])
                return httpx.Response(200, json={"id": tid, "bpm": 110.0, "rank": 300_000, "release_date": fresh_date})
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if endpoint == "browse":
            bid = str(body.get("browseId") or "")
            if bid == "UCwren":
                return httpx.Response(
                    200,
                    json=_ytm_browse_songs_and_similar_payload(
                        "Wren Evans",
                        [],
                        [],
                        albums=[("MPREb_fr_ytm", "OLAK5uy_fr_ytm", "YTM Fresh EP", now_date.year)],
                    ),
                )
            if bid == "VLOLAK5uy_fr_ytm":
                return httpx.Response(
                    200,
                    json=_ytm_playlist_browse_payload(
                        [
                            ("ytm_fr_heard", "YTM Heard Track", "Wren Evans", "3:15"),
                            ("ytm_fr_skip", "YTM Skipped Track", "Wren Evans", "3:15"),
                            ("ytm_fr_junk", "YTM Junk (Sped Up)", "Wren Evans", "2:30"),
                            ("ytm_fr_pick3", "YTM Fresh Pick Three", "Wren Evans", "3:20"),
                            ("ytm_fr_pick4", "YTM Fresh Pick Four", "Wren Evans", "3:25"),
                        ]
                    ),
                )
        if endpoint == "search":
            q = str(body.get("query") or "")
            if "Fresh Pick Three" in q:
                return httpx.Response(200, json=_ytm_search_songs_payload([("dz_fr_pick3", "Fresh Pick Three", "Wren Evans", "3:20")]))
            if "Fresh Pick Four" in q:
                return httpx.Response(200, json=_ytm_search_songs_payload([("dz_fr_pick4", "Fresh Pick Four", "Wren Evans", "3:20")]))
            return httpx.Response(200, json=_ytm_search_songs_payload([]))
        return httpx.Response(200, json={"contents": {}})

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            deezer = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            innertube = InnerTubeClient(store, http=http, max_concurrency=4, visitor_data="CgtFr")
            cands = await retrieve_candidates(
                taste, library, cfg, deezer, innertube, store, now_ms, random.Random(3)
            )
    finally:
        store.close()

    vids = {c.video_id for c in cands}
    assert {"dz_fr_pick3", "dz_fr_pick4", "ytm_fr_pick3", "ytm_fr_pick4"} <= vids
    assert not (vids & {"ytm_fr_heard", "ytm_fr_skip", "ytm_fr_junk"})


def test_assemble_daily_playlists_respects_custom_layer_weights() -> None:
    now_ms = 1_797_300_000_000
    cluster = TasteCluster(
        id="cluster_1",
        name="V-Pop",
        language="vi",
        primary_genre="v-pop",
        bridge_genres=["v-ballad"],
        weight=1.0,
        artist_names=["Seed"],
        artist_ids=[],
        top_song_ids=[],
    )
    taste = _sample_taste(clusters=[cluster], heard_song_ids=set())
    lib = LibraryData(raw={}, songs={}, events=[], skips=[], playlists=[])

    ranked: list[RankedTrack] = []
    for layer in ("same_eco", "bridge", "fresh"):
        for i in range(20):
            ranked.append(
                RankedTrack(
                    song=_make_song(f"{layer}_{i:02d}", f"{layer} {i}", f"Artist {layer} {i}"),
                    score=0.90 - i * 0.01,
                    arm_id=f"cluster_1:{layer}",
                    layer=layer,
                    cluster_id="cluster_1",
                    reason=layer,
                    bpm=100.0 + i,
                    is_familiar=False,
                )
            )

    # Boosted fresh (0.40) and reduced bridge (0.20) on playlist_size=20 -> bridge=4, fresh=8, same_eco=8
    cfg_boost = AppConfig(
        playlist_size=20,
        max_daily_mixes=1,
        layer_weights={"same_eco": 0.40, "bridge": 0.20, "fresh": 0.40},
    )
    daily_boost = assemble_daily_playlists(ranked, taste, lib, cfg_boost, now_ms, random.Random(1))[0]
    assert sum(1 for t in daily_boost.tracks if t.layer == "bridge") == 4
    assert sum(1 for t in daily_boost.tracks if t.layer == "fresh") == 8
    assert sum(1 for t in daily_boost.tracks if t.layer == "same_eco") == 8

    # bridge=0.0 -> 0 bridge tracks
    cfg_no_bridge = AppConfig(
        playlist_size=10,
        max_daily_mixes=1,
        layer_weights={"same_eco": 0.70, "bridge": 0.0, "fresh": 0.30},
    )
    daily_no_bridge = assemble_daily_playlists(ranked, taste, lib, cfg_no_bridge, now_ms, random.Random(1))[0]
    assert sum(1 for t in daily_no_bridge.tracks if t.layer == "bridge") == 0
    assert sum(1 for t in daily_no_bridge.tracks if t.layer == "fresh") == 3
    assert sum(1 for t in daily_no_bridge.tracks if t.layer == "same_eco") == 7

    # All zero weights fall back to DEFAULT_LAYER_WEIGHTS (0.60/0.30/0.10 -> 25*0.30=8 bridge, int(25*0.10+0.5)=3 fresh)
    cfg_zero = AppConfig(
        playlist_size=25,
        max_daily_mixes=1,
        layer_weights={"same_eco": 0.0, "bridge": 0.0, "fresh": 0.0},
    )
    daily_zero = assemble_daily_playlists(ranked, taste, lib, cfg_zero, now_ms, random.Random(1))[0]
    assert sum(1 for t in daily_zero.tracks if t.layer == "bridge") == 8
    assert sum(1 for t in daily_zero.tracks if t.layer == "fresh") == 3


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
