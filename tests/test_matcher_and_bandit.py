"""Tests for Stage 3 track matcher, quality filter, and Thompson Sampling bandit (Task 6)."""

from __future__ import annotations

import random
import sqlite3
import unicodedata
from pathlib import Path

import pytest

from mochy_discover.config import AppConfig
from mochy_discover.db import DAY_MS, StateStore
from mochy_discover.engine.bandit import evaluate_feedback, sample_arm
from mochy_discover.engine.matcher import (
    canonical_track_key,
    is_junk_track,
    normalize_text,
    resolve_to_ytm,
    score_match,
)
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    CandidateTrack,
    LibrarySong,
    PlayEvent,
    RankedTrack,
    SkipEvent,
    SongItem,
)


def _make_song(
    video_id: str,
    title: str,
    artist: str = "Chuột Sấm Sét",
    duration: int | None = 210,
    music_video_type: str | None = "MUSIC_VIDEO_TYPE_ATV",
    album_name: str | None = "Single",
) -> SongItem:
    return SongItem(
        id=video_id,
        title=title,
        artists=[ArtistRef(artist, "UCtest1")] if artist else [],
        album=AlbumRef(album_name, "MPREb_1") if album_name else None,
        duration=duration,
        thumbnail="https://img.example/t.jpg",
        explicit=False,
        music_video_type=music_video_type,
    )


def test_junk_filter_accepts_official_audio_and_rejects_sped_up_remix_live_and_ugc() -> None:
    kw = AppConfig().exclude_keywords
    assert is_junk_track("Đôi Mình (Official Audio)", "MUSIC_VIDEO_TYPE_ATV", kw) is False
    assert is_junk_track("Đôi Mình (Sped Up)", "MUSIC_VIDEO_TYPE_ATV", kw) is True
    assert is_junk_track("Đôi Mình (Live at Show)", "MUSIC_VIDEO_TYPE_ATV", kw) is True
    assert is_junk_track("Đôi Mình", "MUSIC_VIDEO_TYPE_UGC", kw) is True
    # Allowed only if seed itself was a remix
    assert (
        is_junk_track("Song (Remix)", "MUSIC_VIDEO_TYPE_ATV", kw, seed_title="Seed (Remix)")
        is False
    )
    # Multi-keyword title: seed bypasses only the keyword present in seed_title
    assert (
        is_junk_track(
            "Song (Remix) (Sped Up)",
            "MUSIC_VIDEO_TYPE_ATV",
            kw,
            seed_title="Seed (Remix)",
        )
        is True
    )
    # Word-boundary guard: substring inside legitimate words must not trigger
    assert is_junk_track("Undercover", "MUSIC_VIDEO_TYPE_ATV", kw) is False
    assert is_junk_track("Discovery", "MUSIC_VIDEO_TYPE_ATV", kw) is False


def test_normalize_text_and_canonical_track_key_matches_accented_and_edition_cleaned_variants() -> None:
    assert (
        canonical_track_key("Nến Và Hoa (Official Audio)", "Rhymastic")
        == canonical_track_key("Nến và Hoa", "rhymastic")
    )
    # NFD vs NFC Vietnamese accents must normalize identically
    nfd_title = unicodedata.normalize("NFD", "Nến Và Hoa [Official Music Video]")
    assert canonical_track_key(nfd_title, "Rhymastic") == canonical_track_key(
        "Nến và Hoa (Remastered 2023)", "Rhymastic"
    )
    # Diacritics stripping handles Vietnamese đ/Đ as well as tone marks
    assert normalize_text("Đôi Mình", strip_diacritics=True) == "doi minh"
    assert normalize_text("Nến Và Hoa", strip_diacritics=True) == "nen va hoa"


def test_score_match_enforces_duration_tolerance_and_threshold() -> None:
    good = _make_song("12345678901", "Đôi Mình", "Chuột Sấm Sét", duration=212)
    wrong_dur = _make_song("12345678902", "Đôi Mình", "Chuột Sấm Sét", duration=260)
    slightly_off_dur = _make_song("12345678903", "Đôi Mình", "Chuột Sấm Sét", duration=216)
    wrong_artist = _make_song("12345678904", "Đôi Mình", "Other Artist", duration=210)
    unaccented = _make_song("12345678905", "Doi Minh (Official Audio)", "Chuot Sam Set", duration=211)

    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, good) >= 0.72
    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, wrong_dur) < 0.72
    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, slightly_off_dur) < 0.72
    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, wrong_artist) < 0.72
    assert score_match("Đôi Mình", "Chuột Sấm Sét", 210, unaccented) >= 0.72


class _FakeInnerTube:
    def __init__(self, responses: list[list[SongItem]]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    async def search_songs(self, query: str, limit: int = 10, **_kwargs) -> list[SongItem]:
        self.calls.append(query)
        if not self._responses:
            return []
        return self._responses.pop(0)[:limit]


@pytest.mark.asyncio
async def test_resolve_to_ytm_search_cache_and_config_guard(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    cfg = AppConfig()
    now_ms = 1_797_300_000_000

    cand = CandidateTrack(
        source="deezer",
        layer="same_eco",
        arm_id="cluster_1:2hop_deezer",
        seed_label="Wren Evans",
        title="Đôi Mình",
        artist="Chuột Sấm Sét",
        duration_secs=210,
        deezer_track_id=55501,
    )

    junk_sped = _make_song("vid_junk_01", "Đôi Mình (Sped Up)", "Chuột Sấm Sét", duration=170)
    wrong_dur = _make_song("vid_dur_002", "Đôi Mình", "Chuột Sấm Sét", duration=260)
    valid_match = _make_song("vid_good_03", "Đôi Mình (Official Audio)", "Chuột Sấm Sét", duration=212)

    ytm = _FakeInnerTube(
        responses=[
            [junk_sped, wrong_dur, valid_match],
            [valid_match],
        ]
    )

    resolved = await resolve_to_ytm(cand, ytm, store, cfg, now_ms)
    assert resolved == valid_match
    assert len(ytm.calls) == 1

    # Second call within 30d must hit StateStore cache without calling search_songs
    resolved_cached = await resolve_to_ytm(cand, ytm, store, cfg, now_ms + DAY_MS)
    assert resolved_cached == valid_match
    assert len(ytm.calls) == 1

    # If config exclude_keywords changes to exclude a word in the cached title, cache hit is rejected
    strict_cfg = AppConfig(exclude_keywords=[*cfg.exclude_keywords, "official audio"])
    fallback_clean = _make_song("vid_clean04", "Đôi Mình", "Chuột Sấm Sét", duration=211)
    ytm_recheck = _FakeInnerTube(responses=[[fallback_clean]])
    re_resolved = await resolve_to_ytm(cand, ytm_recheck, store, strict_cfg, now_ms + 2 * DAY_MS)
    assert re_resolved == fallback_clean
    assert len(ytm_recheck.calls) == 1

    # Direct YTM candidate with song_item populated bypasses search and applies junk filter
    ytm_ugc_cand = CandidateTrack(
        source="ytm",
        layer="same_eco",
        arm_id="cluster_1:2hop_ytm",
        seed_label="Wren Evans",
        title="Đôi Mình",
        artist="Chuột Sấm Sét",
        song_item=_make_song("vid_ugc_005", "Đôi Mình", "Chuột Sấm Sét", music_video_type="MUSIC_VIDEO_TYPE_UGC"),
    )
    assert await resolve_to_ytm(ytm_ugc_cand, ytm_recheck, store, cfg, now_ms) is None

    # Missing duration requires high string confidence (>= 0.85)
    no_dur_cand = CandidateTrack(
        source="deezer",
        layer="same_eco",
        arm_id="cluster_1:2hop_deezer",
        seed_label="Wren Evans",
        title="Đôi Mình",
        artist="Chuột Sấm Sét",
        duration_secs=None,
        deezer_track_id=55502,
    )
    low_str = _make_song("vid_low_006", "Đôi Mình Remix Version Two", "Chuột Sấm Sét", duration=None)
    exact_str = _make_song("vid_ex_0007", "Đôi Mình", "Chuột Sấm Sét", duration=None)
    ytm_nodur = _FakeInnerTube(responses=[[low_str, exact_str]])
    assert await resolve_to_ytm(no_dur_cand, ytm_nodur, store, cfg, now_ms) == exact_str

    store.close()


def test_bandit_feedback_updates_arms_once_and_handles_likes_completes_and_android_skips(
    tmp_path: Path,
) -> None:
    store = StateStore(tmp_path / "state.db")
    rec_ts = 1_797_000_000_000
    now_ms = rec_ts + 2 * DAY_MS

    s_liked = _make_song("vid_like_01", "Liked Track", duration=200)
    s_comp_90 = _make_song("vid_comp_02", "Completed >=90s Track", duration=240)
    s_comp_60 = _make_song("vid_comp_03", "Completed >=60% Track", duration=100)
    s_askip = _make_song("vid_askp_04", "Android Skip Track", duration=200)
    s_dskip = _make_song("vid_dskp_05", "Desktop Skip Track", duration=200)
    s_pending = _make_song("vid_pend_06", "Untouched Track", duration=200)

    recs = [
        RankedTrack(s_liked, 0.9, "arm_like", "same_eco", "cluster_1", "test"),
        RankedTrack(s_comp_90, 0.8, "arm_comp90", "bridge", "cluster_1", "test"),
        RankedTrack(s_comp_60, 0.8, "arm_comp60", "bridge", "cluster_1", "test"),
        RankedTrack(s_askip, 0.7, "arm_askip", "fresh", "cluster_1", "test"),
        RankedTrack(s_dskip, 0.7, "arm_dskip", "fresh", "cluster_1", "test"),
        RankedTrack(s_pending, 0.6, "arm_pending", "same_eco", "cluster_1", "test"),
    ]
    store.record_recommendations("mochy-discover-daily", recs, now_ms=rec_ts)

    library = LibraryData(
        raw={},
        songs={
            s_liked.id: LibrarySong(id=s_liked.id, item=s_liked, liked_at=rec_ts + 10_000),
            s_comp_90.id: LibrarySong(id=s_comp_90.id, item=s_comp_90, play_count=1, listened_ms=95_000),
            s_comp_60.id: LibrarySong(id=s_comp_60.id, item=s_comp_60, play_count=1, listened_ms=65_000),
            s_askip.id: LibrarySong(id=s_askip.id, item=s_askip, play_count=1, listened_ms=12_000),
            s_dskip.id: LibrarySong(id=s_dskip.id, item=s_dskip),
            s_pending.id: LibrarySong(id=s_pending.id, item=s_pending),
        },
        events=[
            # 95s on 240s track (<60% but >=90s) -> completed
            PlayEvent(song_id=s_comp_90.id, played_at=rec_ts + 20_000, play_time=95_000),
            # 65s on 100s track (<90s but >=60%) -> completed
            PlayEvent(song_id=s_comp_60.id, played_at=rec_ts + 30_000, play_time=65_000),
            # Android short playTime skip (<30s and <50%, dur>=40s)
            PlayEvent(song_id=s_askip.id, played_at=rec_ts + 40_000, play_time=12_000),
        ],
        skips=[
            SkipEvent(song_id=s_dskip.id, artists=["Chuột Sấm Sét"], at=rec_ts + 50_000),
        ],
        playlists=[],
    )

    summary1 = evaluate_feedback(library, store, now_ms)
    assert summary1["evaluated"] == 5
    assert store.get_arm("arm_like") == (3.5, 2.0)
    assert store.get_arm("arm_comp90") == (3.0, 2.0)
    assert store.get_arm("arm_comp60") == (3.0, 2.0)
    assert store.get_arm("arm_askip") == (2.0, 3.0)
    assert store.get_arm("arm_dskip") == (2.0, 3.0)
    # Untouched recommendation stays pending until interacted with or 14d expires
    assert store.get_arm("arm_pending") == (2.0, 2.0)
    assert len(store.unevaluated_recommendations(14, now_ms)) == 1

    # Second call must be a no-op (evaluated_at prevents double counting)
    summary2 = evaluate_feedback(library, store, now_ms + 1_000)
    assert summary2["evaluated"] == 0
    assert store.get_arm("arm_like") == (3.5, 2.0)
    assert store.get_arm("arm_comp90") == (3.0, 2.0)
    assert store.get_arm("arm_askip") == (2.0, 3.0)

    # Later like on the previously untouched track gets evaluated once
    library.songs[s_pending.id].liked_at = now_ms + 5_000
    summary3 = evaluate_feedback(library, store, now_ms + 10_000)
    assert summary3["evaluated"] == 1
    assert store.get_arm("arm_pending") == (3.5, 2.0)

    store.close()


def test_bandit_weekly_decay_and_sample_arm(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    t0 = 1_797_000_000_000

    # Initialize decay anchor via first evaluate_feedback call
    empty_lib = LibraryData(raw={}, songs={}, events=[], skips=[], playlists=[])
    evaluate_feedback(empty_lib, store, t0)
    store.update_arm("cluster_1:bridge:v-ballad", alpha=6.0, beta=4.0, now_ms=t0)

    # 8 days later -> weekly 0.95 decay toward (2.0, 2.0)
    summary = evaluate_feedback(empty_lib, store, t0 + 8 * DAY_MS)
    assert summary["decayed"] == 1
    alpha, beta = store.get_arm("cluster_1:bridge:v-ballad")
    assert alpha == pytest.approx(2.0 + (6.0 - 2.0) * 0.95)
    assert beta == pytest.approx(2.0 + (4.0 - 2.0) * 0.95)

    # sample_arm uses Beta(alpha, beta) with default prior (2.0, 2.0)
    rng1 = random.Random(42)
    rng2 = random.Random(42)
    val1 = sample_arm(store, "unseen_arm", rng1)
    assert 0.0 <= val1 <= 1.0
    assert val1 == rng2.betavariate(2.0, 2.0)

    rng3 = random.Random(7)
    val_decayed = sample_arm(store, "cluster_1:bridge:v-ballad", rng3)
    assert 0.0 <= val_decayed <= 1.0

    store.close()


def test_bandit_feedback_persistence_is_atomic_on_db_error(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    rec_ts = 1_797_000_000_000
    now_ms = rec_ts + DAY_MS

    s1 = _make_song("vid_atom_01", "Atomic Liked", duration=200)
    s2 = _make_song("vid_atom_02", "Atomic Skipped", duration=200)
    store.record_recommendations(
        "mochy-discover-daily",
        [
            RankedTrack(s1, 0.9, "arm_atom_1", "same_eco", "cluster_1", "test"),
            RankedTrack(s2, 0.7, "arm_atom_2", "fresh", "cluster_1", "test"),
        ],
        now_ms=rec_ts,
    )
    library = LibraryData(
        raw={},
        songs={
            s1.id: LibrarySong(id=s1.id, item=s1, liked_at=rec_ts + 1_000),
            s2.id: LibrarySong(id=s2.id, item=s2),
        },
        events=[],
        skips=[SkipEvent(song_id=s2.id, artists=["Chuột Sấm Sét"], at=rec_ts + 2_000)],
        playlists=[],
    )

    # Simulate an error when persisting to bandit_arms after recommended_history updates
    with store._conn:
        store._conn.execute(
            """
            CREATE TRIGGER abort_arm_insert
            BEFORE INSERT ON bandit_arms
            BEGIN
                SELECT RAISE(ABORT, 'simulated arm persistence failure');
            END;
            """
        )

    with pytest.raises(sqlite3.DatabaseError, match="simulated arm persistence failure"):
        evaluate_feedback(library, store, now_ms)

    # Neither recommended_history.evaluated_at nor bandit_arms may be partially committed
    assert len(store.unevaluated_recommendations(14, now_ms)) == 2
    assert store.get_arm("arm_atom_1") == (2.0, 2.0)
    assert store.get_arm("arm_atom_2") == (2.0, 2.0)

    # Once the transient DB error is gone, evaluation succeeds cleanly without lost rewards
    with store._conn:
        store._conn.execute("DROP TRIGGER abort_arm_insert;")
    summary = evaluate_feedback(library, store, now_ms)
    assert summary["evaluated"] == 2
    assert store.unevaluated_recommendations(14, now_ms) == []
    assert store.get_arm("arm_atom_1") == (3.5, 2.0)
    assert store.get_arm("arm_atom_2") == (2.0, 3.0)

    store.close()


@pytest.mark.asyncio
async def test_junk_filter_uses_seed_song_title_not_artist_or_bridge_seed_label(
    tmp_path: Path,
) -> None:
    from mochy_discover.engine.ranker import rank_candidates
    from mochy_discover.engine.taste import TasteProfile
    from mochy_discover.models import TasteCluster

    store = StateStore(tmp_path / "state.db")
    cfg = AppConfig()
    now_ms = 1_797_300_000_000

    try:
        # Artist/bridge seed_label containing "Cover" or "Remix" must NOT exempt junk tracks
        artist_cover_cand = CandidateTrack(
            source="ytm",
            layer="same_eco",
            arm_id="cluster_1:2hop_ytm",
            seed_label="Cover Band",
            title="Track (Cover)",
            artist="Some Artist",
            song_item=_make_song("vid_cov_01", "Track (Cover)", "Some Artist"),
            cluster_id="cluster_1",
        )
        bridge_remix_cand = CandidateTrack(
            source="deezer",
            layer="bridge",
            arm_id="cluster_1:bridge:remix",
            seed_label="Remix",
            title="Track Two",
            artist="Some Artist",
            duration_secs=210,
            deezer_track_id=99001,
            cluster_id="cluster_1",
        )
        # Song seed whose own song title contains "Remix" exempts "remix" only
        song_seed_remix_cand = CandidateTrack(
            source="ytm",
            layer="same_eco",
            arm_id="cluster_1:2hop_ytm",
            seed_label="Original (Remix) — DJ",
            seed_song_title="Original (Remix)",
            title="Another (Remix)",
            artist="DJ",
            song_item=_make_song("vid_rmx_02", "Another (Remix)", "DJ"),
            cluster_id="cluster_1",
        )
        song_seed_other_junk_cand = CandidateTrack(
            source="ytm",
            layer="same_eco",
            arm_id="cluster_1:2hop_ytm",
            seed_label="Original (Remix) — DJ",
            seed_song_title="Original (Remix)",
            title="Another (Sped Up)",
            artist="DJ",
            song_item=_make_song("vid_spd_03", "Another (Sped Up)", "DJ"),
            cluster_id="cluster_1",
        )

        ytm = _FakeInnerTube(
            responses=[[_make_song("vid_rmx_04", "Track Two (Remix)", "Some Artist", duration=210)]]
        )
        assert await resolve_to_ytm(artist_cover_cand, ytm, store, cfg, now_ms) is None
        assert await resolve_to_ytm(bridge_remix_cand, ytm, store, cfg, now_ms) is None
        assert await resolve_to_ytm(song_seed_remix_cand, ytm, store, cfg, now_ms) is not None
        assert await resolve_to_ytm(song_seed_other_junk_cand, ytm, store, cfg, now_ms) is None

        taste = TasteProfile(
            song_scores={},
            artist_scores={"dj": 2.0},
            artist_penalties={},
            heard_song_ids=set(),
            hard_skip_song_ids=set(),
            hard_ban_artists=set(),
            clusters=[
                TasteCluster(
                    id="cluster_1",
                    name="Mix",
                    language="en",
                    primary_genre="intl",
                    bridge_genres=["indie pop"],
                    weight=1.0,
                    artist_names=["DJ"],
                    artist_ids=[],
                    top_song_ids=[],
                )
            ],
            top_artist_names={"dj"},
        )
        ranked = rank_candidates(
            [artist_cover_cand, song_seed_remix_cand, song_seed_other_junk_cand],
            taste,
            store,
            cfg,
            now_ms,
            random.Random(1),
        )
        assert [r.song.id for r in ranked] == ["vid_rmx_02"]
    finally:
        store.close()


def test_exported_similarity_helpers_handle_diacritics_and_multi_artists() -> None:
    from mochy_discover.engine.matcher import (
        blended_similarity,
        strip_benign_editions,
        track_artist_similarity,
    )

    assert strip_benign_editions("Để Ý (Official Audio)") == "Để Ý"
    assert blended_similarity("Đêm Giao Mùa", "Dem Giao Mua") >= 0.90
    assert track_artist_similarity("VSTRA", ["VSTRA", "Tyronee"]) == 1.0
    assert track_artist_similarity("V-Ballad", ["Olivia Rodrigo"]) < 0.40
