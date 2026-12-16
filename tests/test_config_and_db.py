"""Tests for models, config, and SQLite StateStore (Task 1)."""

from __future__ import annotations

from pathlib import Path

from mochy_discover.config import (
    DEFAULT_BRIDGE_GENRES,
    MANAGED_PLAYLIST_IDS,
    AppConfig,
    load_config,
    resolve_data_dir,
    save_config,
)
from mochy_discover.db import StateStore
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    CandidateTrack,
    LibrarySong,
    LocalPlaylist,
    ManagedPlaylist,
    PlayEvent,
    RankedTrack,
    SkipEvent,
    SongItem,
    TasteCluster,
)


def test_config_roundtrip_and_default_bridges(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert isinstance(cfg, AppConfig)
    assert cfg.playlist_size == 25
    assert cfg.max_daily_mixes == 3
    assert cfg.mix_novelty_ratio == 0.70
    assert cfg.novelty_window_days == 30
    assert cfg.layer_weights == {"same_eco": 0.60, "bridge": 0.30, "fresh": 0.10}
    assert "v-ballad" in cfg.bridge_genres["v-pop"]
    for key in ("v-pop", "rap viet", "c-pop", "k-pop", "intl"):
        assert key in DEFAULT_BRIDGE_GENRES
        assert key in cfg.bridge_genres
    assert "sped up" in cfg.exclude_keywords
    assert "live session" in cfg.exclude_keywords
    assert MANAGED_PLAYLIST_IDS == (
        "mochy-discover-daily",
        "mochy-discover-mix-1",
        "mochy-discover-mix-2",
        "mochy-discover-mix-3",
    )

    cfg.blocked_artists.append("Spam Artist")
    cfg.mochy_exe_path = Path(r"C:\Apps\Mochy\Mochy.exe")
    saved_path = save_config(tmp_path, cfg)
    assert saved_path == tmp_path / "config.toml"

    reloaded = load_config(tmp_path)
    assert reloaded.blocked_artists == ["Spam Artist"]
    assert reloaded.mochy_exe_path == Path(r"C:\Apps\Mochy\Mochy.exe")
    assert reloaded.bridge_genres["v-pop"] == cfg.bridge_genres["v-pop"]


def test_resolve_data_dir_precedence(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "custom"
    monkeypatch.setenv("MOCHY_DISCOVER_HOME", str(tmp_path / "env-home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert resolve_data_dir(override) == override
    assert resolve_data_dir(None) == tmp_path / "env-home"

    monkeypatch.delenv("MOCHY_DISCOVER_HOME")
    assert resolve_data_dir(None) == tmp_path / "local" / "mochy-discover"


def test_song_item_mochy_dict_nullable_and_required_fields() -> None:
    s = SongItem(
        id="abcdefghijk",
        title="Test",
        artists=[ArtistRef("A", None)],
        album=None,
        duration=None,
        thumbnail="",
        explicit=False,
        music_video_type=None,
    )
    d = s.to_mochy_dict()
    assert d["thumbnail"] == ""
    assert d["album"] is None
    assert d["musicVideoType"] is None
    assert d["explicit"] is False
    assert "source" not in d
    assert SongItem.from_mochy_dict(d) == s

    s_full = SongItem(
        id="abcdefghij2",
        title="Full Track",
        artists=[ArtistRef("B", "UC123")],
        album=AlbumRef("Alb", "MPREb_1"),
        duration=215,
        thumbnail="https://example.com/thumb.jpg",
        explicit=True,
        music_video_type="MUSIC_VIDEO_TYPE_ATV",
        source="ytm",
    )
    d_full = s_full.to_mochy_dict()
    assert d_full["source"] == "ytm"
    assert d_full["album"] == {"name": "Alb", "id": "MPREb_1"}
    assert SongItem.from_mochy_dict(d_full) == s_full


def test_domain_models_and_ranked_track_roundtrip() -> None:
    song = SongItem(
        id="vid00000001",
        title="Đôi Mình",
        artists=[ArtistRef("Chuột Sấm Sét", "UCabc")],
        album=AlbumRef("Single", None),
        duration=212,
        thumbnail="https://img/1.jpg",
        explicit=False,
        music_video_type="MUSIC_VIDEO_TYPE_ATV",
    )
    lib_song = LibrarySong(id=song.id, item=song, liked_at=None, last_played_at=None, play_count=0, listened_ms=0)
    assert lib_song.to_mochy_dict()["playCount"] == 0
    assert LibrarySong.from_mochy_dict(lib_song.to_mochy_dict()) == lib_song

    ev = PlayEvent.from_mochy_dict({"songId": "vid00000001", "playedAt": 12345})
    assert ev.play_time is None
    sk = SkipEvent.from_mochy_dict({"songId": "vid00000001", "artists": ["A"], "at": 999})
    assert sk.artists == ["A"]
    pl = LocalPlaylist.from_mochy_dict(
        {
            "id": "mochy-discover-daily",
            "name": "Discover Daily",
            "createdAt": 1000,
            "songIds": ["vid00000001"],
            "isPinned": True,
            "cover": "bl",
            "description": "25 tracks",
        }
    )
    assert pl.is_pinned is True

    cand = CandidateTrack(
        source="deezer",
        layer="same_eco",
        arm_id="cluster_1:2hop_deezer",
        seed_label="Wren Evans",
        title="Đôi Mình",
        artist="Chuột Sấm Sét",
        artists=["Chuột Sấm Sét"],
        album="Single",
        duration_secs=212,
        video_id="vid00000001",
        song_item=song,
        deezer_track_id=999,
        deezer_rank=320000,
        bpm=108.5,
        release_year=2025,
        release_date="2025-05-01",
        cluster_id="cluster_1",
    )
    assert cand.bpm == 108.5

    cluster = TasteCluster(
        id="cluster_1",
        name="V-Pop & Indie",
        language="vi",
        primary_genre="v-pop",
        bridge_genres=["v-ballad"],
        weight=0.6,
        artist_names=["Wren Evans"],
        artist_ids=["UCwren"],
        top_song_ids=["vid00000001"],
    )
    assert cluster.language == "vi"

    rt = RankedTrack(
        song=song,
        score=0.842,
        arm_id="cluster_1:2hop_deezer",
        layer="same_eco",
        cluster_id="cluster_1",
        reason="2-hop via Wren Evans · consensus: 2 sources",
        bpm=108.5,
        is_familiar=False,
    )
    assert RankedTrack.from_dict(rt.to_dict()) == rt


def test_state_store_cache_novelty_staged_and_injected(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    now = 1_797_300_000_000

    # API cache TTL
    store.set_cache("k1", {"a": 1}, ttl_secs=60, now_ms=now)
    assert store.get_cache("k1", now_ms=now + 30_000) == {"a": 1}
    assert store.get_cache("k1", now_ms=now + 61_000) is None

    # Injected songs ledger
    store.record_injected_songs(["vid11111111", "vid22222222"], now_ms=now)
    assert store.all_injected_song_ids() == {"vid11111111", "vid22222222"}
    store.remove_injected_songs(["vid11111111"])
    assert store.all_injected_song_ids() == {"vid22222222"}
    store.remove_injected_songs(["vid22222222"])
    assert store.all_injected_song_ids() == set()

    # Track matches cache (30d TTL)
    song = SongItem(
        id="vid33333333",
        title="Match Song",
        artists=[ArtistRef("Artist", None)],
        album=None,
        duration=190,
        thumbnail="https://img/3.jpg",
        explicit=False,
        music_video_type="MUSIC_VIDEO_TYPE_ATV",
    )
    store.set_track_match("dz:12345", "vid33333333", song, confidence=0.92, now_ms=now)
    hit = store.get_track_match("dz:12345", now_ms=now + 5 * 86_400_000)
    assert hit is not None
    assert hit["video_id"] == "vid33333333"
    assert hit["song"] == song
    assert hit["confidence"] == 0.92
    assert store.get_track_match("dz:12345", now_ms=now + 31 * 86_400_000) is None

    # Recommended history & evaluation
    rt = RankedTrack(
        song=song,
        score=0.91,
        arm_id="cluster_1:bridge:v-ballad",
        layer="bridge",
        cluster_id="cluster_1",
        reason="bridge: v-ballad",
        bpm=92.0,
        is_familiar=False,
    )
    store.record_recommendations("mochy-discover-daily", [rt], now_ms=now)
    assert "vid33333333" in store.recent_recommended_ids(30, now_ms=now + 10 * 86_400_000)
    assert "vid33333333" not in store.recent_recommended_ids(30, now_ms=now + 31 * 86_400_000)

    uneval = store.unevaluated_recommendations(14, now_ms=now + 1_000)
    assert len(uneval) == 1
    assert uneval[0]["video_id"] == "vid33333333"
    store.mark_recommendation_evaluated(uneval[0]["id"], "liked", now_ms=now + 2_000)
    assert store.unevaluated_recommendations(14, now_ms=now + 3_000) == []

    # Bandit arms & weekly decay
    assert store.get_arm("cluster_1:bridge:v-ballad") == (2.0, 2.0)
    store.update_arm("cluster_1:bridge:v-ballad", 6.0, 4.0, now_ms=now)
    assert store.get_arm("cluster_1:bridge:v-ballad") == (6.0, 4.0)
    assert len(store.all_arms()) == 1

    store.decay_arms_if_due(now_ms=now)  # initializes decay anchor
    store.decay_arms_if_due(now_ms=now + 3 * 86_400_000)  # < 7 days: no decay
    assert store.get_arm("cluster_1:bridge:v-ballad") == (6.0, 4.0)

    store.decay_arms_if_due(now_ms=now + 8 * 86_400_000)  # >= 7 days: decays 0.95 toward 2.0
    alpha, beta = store.get_arm("cluster_1:bridge:v-ballad")
    assert abs(alpha - (2.0 + (6.0 - 2.0) * 0.95)) < 1e-9
    assert abs(beta - (2.0 + (4.0 - 2.0) * 0.95)) < 1e-9

    # Staged playlists roundtrip preserving RankedTrack metadata
    managed = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new tracks",
        cover="bl",
        tracks=[rt],
        generated_at_ms=now,
    )
    assert store.has_pending_staged() is False
    store.save_staged_playlists([managed], now_ms=now)
    assert store.has_pending_staged() is True
    loaded_pls = store.load_staged_playlists()
    assert loaded_pls == [managed]
    store.mark_staged_applied(now_ms=now + 5_000)
    assert store.has_pending_staged() is False

    # Refresh date metadata
    assert store.last_refresh_date() is None
    store.set_last_refresh_date("2026-12-15")
    assert store.last_refresh_date() == "2026-12-15"

    store.close()


def test_human_filter_and_archive_config_defaults_roundtrip_and_ai_keywords(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert cfg.human_filter_mode == "strict"
    assert cfg.min_artist_fans == 50
    assert cfg.daily_archive_keep == 14
    for kw in ("suno", "udio", "ai cover", "ai generated", "nhạc ai"):
        assert kw in cfg.exclude_keywords

    cfg.human_filter_mode = "standard"
    cfg.min_artist_fans = 80
    cfg.daily_archive_keep = 7
    save_config(tmp_path, cfg)

    reloaded = load_config(tmp_path)
    assert reloaded.human_filter_mode == "standard"
    assert reloaded.min_artist_fans == 80
    assert reloaded.daily_archive_keep == 7
