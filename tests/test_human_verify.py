"""Tests for the 3-tier strict human-artist verification gate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from mochy_discover.clients.itunes import ITunesClient, ITunesSearchResult
from mochy_discover.config import AppConfig
from mochy_discover.db import StateStore
from mochy_discover.engine.human_verify import (
    VerificationReport,
    _safe_nonneg_int,
    _split_itunes_artists,
    verify_ranked_tracks,
)
from mochy_discover.engine.taste import TasteProfile, normalize_artist_name
from mochy_discover.models import AlbumRef, ArtistRef, RankedTrack, SongItem


def _make_ranked(
    vid: str,
    title: str,
    artists: list[str],
    *,
    album: str | None = None,
    score: float = 0.8,
    is_familiar: bool = False,
    music_video_type: str | None = "MUSIC_VIDEO_TYPE_ATV",
) -> RankedTrack:
    return RankedTrack(
        song=SongItem(
            id=vid,
            title=title,
            artists=[ArtistRef(name=a, id=None) for a in artists],
            album=AlbumRef(name=album, id=None) if album else None,
            duration=210,
            thumbnail="",
            explicit=False,
            music_video_type=music_video_type,
        ),
        score=score,
        arm_id="arm-1",
        layer="bridge",
        cluster_id="c-vi",
        reason="test",
        bpm=None,
        is_familiar=is_familiar,
    )


def _make_taste(
    *,
    artist_scores: dict[str, float] | None = None,
    heard_song_ids: set[str] | None = None,
    hard_ban_artists: set[str] | None = None,
) -> TasteProfile:
    return TasteProfile(
        song_scores={},
        artist_scores=dict(artist_scores or {}),
        artist_penalties={},
        heard_song_ids=set(heard_song_ids or set()),
        hard_skip_song_ids=set(),
        hard_ban_artists=set(hard_ban_artists or set()),
        clusters=[],
        top_artist_names=set(),
    )


class _StubDeezer:
    """In-memory async DeezerClient stub recording RPC calls."""

    def __init__(
        self,
        *,
        tracks_by_query: dict[str, list[dict[str, Any]]] | None = None,
        artists_by_search: dict[str, dict[str, Any] | None] | None = None,
        details_by_id: dict[int, dict[str, Any] | None] | None = None,
    ) -> None:
        self.tracks_by_query = {k.lower(): v for k, v in (tracks_by_query or {}).items()}
        self.artists_by_search = {k.lower(): v for k, v in (artists_by_search or {}).items()}
        self.details_by_id = dict(details_by_id or {})
        self.search_tracks_calls: list[str] = []
        self.search_artist_calls: list[str] = []
        self.artist_details_calls: list[int] = []

    async def search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        self.search_tracks_calls.append(query)
        return list(self.tracks_by_query.get(query.strip().lower(), []))[:limit]

    async def search_artist(self, name: str) -> dict[str, Any] | None:
        self.search_artist_calls.append(name)
        return self.artists_by_search.get(name.strip().lower())

    async def artist_details(self, artist_id: int) -> dict[str, Any] | None:
        self.artist_details_calls.append(int(artist_id))
        return self.details_by_id.get(int(artist_id))


class _StubITunes:
    """In-memory async ITunesClient stub recording storefront and cache_only flags."""

    def __init__(
        self,
        responses: dict[tuple[str, str], ITunesSearchResult] | None = None,
        *,
        cached_keys: set[tuple[str, str]] | None = None,
    ) -> None:
        self.responses = {(c.upper(), t.lower()): r for (c, t), r in (responses or {}).items()}
        self.cached_keys = {(c.upper(), t.lower()) for (c, t) in (cached_keys or set())}
        self.calls: list[tuple[str, str, bool]] = []

    async def search_songs(
        self,
        term: str,
        *,
        country: str = "VN",
        limit: int = 5,
        cache_only: bool = False,
    ) -> ITunesSearchResult:
        ctry = country.upper()
        key = (ctry, " ".join(term.strip().split()).lower())
        self.calls.append((ctry, term, cache_only))
        if cache_only and key not in self.cached_keys:
            return ITunesSearchResult(status="error", results=[], country=ctry)
        return self.responses.get(key, ITunesSearchResult(status="miss", results=[], country=ctry))


@pytest.mark.asyncio
async def test_tier1_ai_keywords_and_exact_genre_artists_reject_even_with_legacy_config_and_allow_real_pt2_titles() -> None:
    cfg = AppConfig(exclude_keywords=["sped up"])  # Legacy config lacking AI keywords
    taste = _make_taste(heard_song_ids={"fam-heard"})

    ranked = [
        _make_ranked("ai-suno", "Đêm Mưa (Suno Version)", ["Random Singer"], score=0.99),
        _make_ranked("ai-udio", "Morning Sun", ["Udio Creator"], score=0.98),
        _make_ranked("ai-cover", "Hẹn Em (AI Cover)", ["Someone"], score=0.97),
        _make_ranked("ai-gen", "Skyline", ["Real Name"], album="AI Generated Beats", score=0.96),
        _make_ranked("ai-nhac", "Nhạc AI Thư Giãn", ["Some Channel"], score=0.95),
        _make_ranked("ai-feat", "Ballad Chill", ["Real Lead", "AI Vocal Lab"], score=0.94),
        _make_ranked("genre-vballad", "Believe in Me", ["V-Ballad"], score=0.93),
        _make_ranked("genre-rnb", "Late Night", ["R&B Viet"], score=0.92),
        _make_ranked("fam-1", "Bài Hát Quen", ["Nghệ Sĩ Quen"], is_familiar=True, score=0.91),
        _make_ranked("fam-heard", "Audio Track", ["Studio Band"], is_familiar=False, score=0.90),
        _make_ranked("real-pt2", "Ngủ Quên Pt. 2", ["Wren Evans"], score=0.85),
    ]

    deezer = _StubDeezer(
        tracks_by_query={
            "wren evans ngủ quên pt. 2": [
                {
                    "id": 9001,
                    "title": "Ngủ Quên Pt. 2",
                    "artist": {"id": 77668902, "name": "Wren Evans"},
                }
            ]
        },
        details_by_id={
            77668902: {"id": 77668902, "name": "Wren Evans", "nb_fan": 1216, "nb_album": 30},
        },
    )
    itunes = _StubITunes(
        responses={
            ("VN", "wren evans ngủ quên pt. 2"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Ngủ Quên Pt. 2", "artistName": "Wren Evans"}],
                country="VN",
            )
        }
    )

    report = await verify_ranked_tracks(
        ranked, taste, cfg, deezer, itunes, target_unheard_count=10  # type: ignore[arg-type]
    )

    assert isinstance(report, VerificationReport)
    assert [t.song.id for t in report.verified] == ["fam-1", "fam-heard", "real-pt2"]
    assert report.verified_unheard_count == 1
    assert report.dropped_counts["ai_keyword"] == 8
    assert report.itunes_circuit_broken is False
    # Familiar tracks and "Studio Band" ("udio" must not match "Studio") never called Deezer/iTunes for fam tracks
    assert deezer.search_tracks_calls == ["Wren Evans Ngủ Quên Pt. 2"]
    assert [c[:2] for c in itunes.calls] == [("VN", "Wren Evans Ngủ Quên Pt. 2")]


@pytest.mark.asyncio
async def test_tier2_blocks_ai_spam_farms_and_enforces_200_fan_floor_for_genre_suffixed_artists() -> None:
    taste = _make_taste()

    ranked = [
        _make_ranked("spam-nguyen", "Đêm Giao Mùa", ["Nguyên R&B"], score=0.99),
        _make_ranked("spam-ndmt", "Chiếc Lá Tình Yêu", ["NDMT"], score=0.98),
        _make_ranked("spam-vic", "That Secret Made Us New", ["Vic Viet Official"], score=0.97),
        _make_ranked("mismatch-vballad", "Believe in Me", ["V-Ballad"], score=0.96),
        _make_ranked("mismatch-other", "Believe in Me", ["Mystery Channel"], score=0.95),
        _make_ranked("genre-low-fan", "Midnight Rain", ["Minh R&B"], score=0.94),
        _make_ranked("homonym-lang-diacritic", "Mùa Đông", ["Lang"], score=0.93),
        _make_ranked("homonym-lang-farm", "Mùa Hạ", ["Lang Farm"], score=0.92),
        _make_ranked("ok-ppt", "Gặp Lại Năm Ta 60", ["Phương Phương Thảo"], score=0.91),
        _make_ranked("ok-robber", "Slay", ["HUSTLANG Robber"], score=0.90),
    ]

    deezer = _StubDeezer(
        tracks_by_query={
            "nguyên r&b đêm giao mùa": [
                {"id": 1, "title": "Đêm Giao Mùa", "artist": {"id": 1001, "name": "Nguyên R&B"}}
            ],
            "ndmt chiếc lá tình yêu": [
                {"id": 2, "title": "Chiếc Lá Tình Yêu", "artist": {"id": 1002, "name": "NDMT"}}
            ],
            "vic viet official that secret made us new": [
                {
                    "id": 3,
                    "title": "That Secret Made Us New",
                    "artist": {"id": 1003, "name": "Vic Viet Official"},
                }
            ],
            "mystery channel believe in me": [
                {
                    "id": 4,
                    "title": "Can't Catch Me Now",
                    "artist": {"id": 1004, "name": "Olivia Rodrigo"},
                }
            ],
            "minh r&b midnight rain": [
                {"id": 5, "title": "Midnight Rain", "artist": {"id": 1005, "name": "Minh R&B"}}
            ],
            "phương phương thảo gặp lại năm ta 60": [
                {
                    "id": 6,
                    "title": "Gặp Lại Năm Ta 60",
                    "artist": {"id": 1006, "name": "Phương Phương Thảo"},
                }
            ],
            "hustlang robber slay": [
                {"id": 7, "title": "Slay", "artist": {"id": 1007, "name": "HUSTLANG Robber"}}
            ],
        },
        artists_by_search={
            # Returns diacritic-different "Lãng" -> must NOT be accepted for "Lang"
            "lang": {"id": 2001, "name": "Lãng", "nb_fan": 5000, "nb_album": 5},
            # Exact normalized match -> fetch details -> spam ratio (44/112) rejected
            "lang farm": {"id": 2002, "name": "Lang Farm"},
        },
        details_by_id={
            1001: {"id": 1001, "name": "Nguyên R&B", "nb_fan": 0, "nb_album": 23},
            1002: {"id": 1002, "name": "NDMT", "nb_fan": 25, "nb_album": 138},
            1003: {"id": 1003, "name": "Vic Viet Official", "nb_fan": 11, "nb_album": 499},
            1004: {"id": 1004, "name": "Olivia Rodrigo", "nb_fan": 5_000_000, "nb_album": 15},
            1005: {"id": 1005, "name": "Minh R&B", "nb_fan": 120, "nb_album": 10},
            1006: {"id": 1006, "name": "Phương Phương Thảo", "nb_fan": 381, "nb_album": 61},
            1007: {"id": 1007, "name": "HUSTLANG Robber", "nb_fan": 149, "nb_album": 60},
            2001: {"id": 2001, "name": "Lãng", "nb_fan": 5000, "nb_album": 5},
            2002: {"id": 2002, "name": "Lang Farm", "nb_fan": 44, "nb_album": 112},
        },
    )

    itunes = _StubITunes(
        responses={
            ("VN", "phương phương thảo gặp lại năm ta 60"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Gặp Lại Năm Ta 60", "artistName": "Phương Phương Thảo"}],
                country="VN",
            ),
            ("US", "hustlang robber slay"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Slay", "artistName": "HUSTLANG Robber"}],
                country="US",
            ),
            # Even if iTunes had a bogus match for Minh R&B or Mystery Channel, strict rejects at Tier 2
            ("US", "mystery channel believe in me"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Can't Catch Me Now", "artistName": "Olivia Rodrigo"}],
                country="US",
            ),
            ("US", "minh r&b midnight rain"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Midnight Rain", "artistName": "Minh R&B"}],
                country="US",
            ),
        }
    )

    # Strict mode check
    strict_report = await verify_ranked_tracks(
        ranked, taste, AppConfig(human_filter_mode="strict"), deezer, itunes, target_unheard_count=10  # type: ignore[arg-type]
    )
    assert [t.song.id for t in strict_report.verified] == ["ok-ppt", "ok-robber"]
    assert 2001 not in deezer.artist_details_calls  # "Lãng" never fetched for "Lang"
    assert 2002 in deezer.artist_details_calls

    # Standard mode MUST STILL reject Nguyên R&B (spam farm + suffix) and Minh R&B (120 < 200 suffix floor)
    standard_itunes = _StubITunes(responses=itunes.responses)
    standard_report = await verify_ranked_tracks(
        [ranked[0], ranked[5]],
        taste,
        AppConfig(human_filter_mode="standard"),
        deezer,
        standard_itunes,  # type: ignore[arg-type]
        target_unheard_count=10,
    )
    assert standard_report.verified == []
    assert standard_itunes.calls == []  # Rejected at Tier 2 without falling back to iTunes


@pytest.mark.asyncio
async def test_positive_library_artist_exemption_and_strict_vs_standard_vs_off_modes() -> None:
    taste = _make_taste(
        artist_scores={
            normalize_artist_name("Saabirose"): 4.0,
            normalize_artist_name("FarmedFav"): 2.0,
        },
        hard_ban_artists={normalize_artist_name("BannedArtist")},
    )

    deezer = _StubDeezer(
        tracks_by_query={
            "saabirose track a": [
                {"id": 10, "title": "Track A", "artist": {"id": 3001, "name": "Saabirose"}}
            ],
            "saabirose track ytm only": [
                {
                    "id": 11,
                    "title": "Track YTM Only",
                    "artist": {"id": 3001, "name": "Saabirose"},
                }
            ],
            "farmedfav spam song": [
                {"id": 12, "title": "Spam Song", "artist": {"id": 3002, "name": "FarmedFav"}}
            ],
            "indie ok good song": [
                {"id": 13, "title": "Good Song", "artist": {"id": 3003, "name": "Indie OK"}}
            ],
            "lowfan nonfarm song": [
                {"id": 14, "title": "NonFarm Song", "artist": {"id": 3004, "name": "LowFan"}}
            ],
        },
        details_by_id={
            # Positive library artist with 28 fans (< 50), non-farm
            3001: {"id": 3001, "name": "Saabirose", "nb_fan": 28, "nb_album": 28},
            # Positive library artist whose Deezer profile IS a spam farm -> still rejected
            3002: {"id": 3002, "name": "FarmedFav", "nb_fan": 5, "nb_album": 90},
            # Non-library artist with 20 fans (>= min(10, 50) for standard, < 50 for strict)
            3003: {"id": 3003, "name": "Indie OK", "nb_fan": 20, "nb_album": 4},
            # Non-library artist with 3 fans (< 10) non-farm -> standard falls back to iTunes
            3004: {"id": 3004, "name": "LowFan", "nb_fan": 3, "nb_album": 2},
        },
    )

    itunes_responses = {
        ("US", "saabirose track a"): ITunesSearchResult(
            status="hit",
            results=[{"trackName": "Track A", "artistName": "Saabirose"}],
            country="US",
        ),
        ("VN", "saabirose track a"): ITunesSearchResult(status="miss", results=[], country="VN"),
        # Saabirose Track YTM Only misses both US and VN
        ("US", "saabirose track ytm only"): ITunesSearchResult(status="miss", results=[], country="US"),
        ("VN", "saabirose track ytm only"): ITunesSearchResult(status="miss", results=[], country="VN"),
        # OnlyOnItunes misses Deezer completely, hits iTunes US
        ("US", "onlyonitunes fresh song"): ITunesSearchResult(
            status="hit",
            results=[{"trackName": "Fresh Song", "artistName": "OnlyOnItunes"}],
            country="US",
        ),
        ("US", "lowfan nonfarm song"): ITunesSearchResult(
            status="hit",
            results=[{"trackName": "NonFarm Song", "artistName": "LowFan"}],
            country="US",
        ),
        ("US", "farmedfav spam song"): ITunesSearchResult(
            status="hit",
            results=[{"trackName": "Spam Song", "artistName": "FarmedFav"}],
            country="US",
        ),
    }

    candidates = [
        _make_ranked("saabi-ok", "Track A", ["Saabirose"], score=0.95),
        _make_ranked("saabi-ytm", "Track YTM Only", ["Saabirose"], score=0.94),
        _make_ranked("farmed-fav", "Spam Song", ["FarmedFav"], score=0.93),
        _make_ranked("indie-ok", "Good Song", ["Indie OK"], score=0.92),
        _make_ranked("lowfan-ok", "NonFarm Song", ["LowFan"], score=0.91),
        _make_ranked("itunes-only", "Fresh Song", ["OnlyOnItunes"], score=0.90),
    ]

    # 1. Strict mode: Saabirose passes Track A (fan-exempt + non-farm + iTunes hit),
    # fails Track YTM Only (iTunes miss), FarmedFav fails spam-farm, Indie OK fails <50 fans,
    # OnlyOnItunes fails missing Deezer.
    strict_itunes = _StubITunes(responses=itunes_responses)
    strict_report = await verify_ranked_tracks(
        candidates,
        taste,
        AppConfig(human_filter_mode="strict", min_artist_fans=50),
        deezer,
        strict_itunes,  # type: ignore[arg-type]
        target_unheard_count=10,
    )
    assert [t.song.id for t in strict_report.verified] == ["saabi-ok"]
    # Saabirose Track YTM Only skipped duplicate search_tracks/artist_details via in-run artist cache
    assert deezer.artist_details_calls.count(3001) == 1

    # 2. Standard mode: Indie OK (20 >= 10) & Saabirose short-circuit Tier 3 (0 iTunes calls for them);
    # FarmedFav still rejected at Tier 2 without iTunes; LowFan (<10) & OnlyOnItunes (Deezer miss) hit iTunes and pass.
    std_deezer = _StubDeezer(
        tracks_by_query=deezer.tracks_by_query,
        details_by_id=deezer.details_by_id,
    )
    std_itunes = _StubITunes(responses=itunes_responses)
    std_report = await verify_ranked_tracks(
        candidates,
        taste,
        AppConfig(human_filter_mode="standard", min_artist_fans=50),
        std_deezer,  # type: ignore[arg-type]
        std_itunes,  # type: ignore[arg-type]
        target_unheard_count=10,
    )
    assert [t.song.id for t in std_report.verified] == [
        "saabi-ok",
        "saabi-ytm",
        "indie-ok",
        "lowfan-ok",
        "itunes-only",
    ]
    called_terms = {term for _, term, _ in std_itunes.calls}
    assert called_terms == {"LowFan NonFarm Song", "OnlyOnItunes Fresh Song"}

    # 3. Off mode: baseline is_junk_track + blocked artists only, 0 Deezer/iTunes calls.
    off_deezer = _StubDeezer()
    off_itunes = _StubITunes()
    off_candidates = [
        _make_ranked("banned", "Clean Song", ["BannedArtist"], score=0.99),
        _make_ranked("junk", "Clean Song (Sped Up)", ["Indie OK"], score=0.98),
        _make_ranked("pass-off", "Clean Song", ["Random Guy"], score=0.97),
    ]
    off_report = await verify_ranked_tracks(
        off_candidates,
        taste,
        AppConfig(human_filter_mode="off"),
        off_deezer,  # type: ignore[arg-type]
        off_itunes,  # type: ignore[arg-type]
        target_unheard_count=10,
    )
    assert [t.song.id for t in off_report.verified] == ["pass-off"]
    assert off_deezer.search_tracks_calls == []
    assert off_deezer.search_artist_calls == []
    assert off_itunes.calls == []


@pytest.mark.asyncio
async def test_itunes_storefront_fallback_circuit_breaker_and_stop_early_quota(
    tmp_path: Path,
) -> None:
    taste = _make_taste()

    # Subtest A: VN miss -> US hit; VN error (429) -> NO US fallback!
    deezer_a = _StubDeezer(
        tracks_by_query={
            "ca sĩ việt bài hát việt": [
                {"id": 1, "title": "Bài Hát Việt", "artist": {"id": 1, "name": "Ca Sĩ Việt"}}
            ],
            "ca sĩ lỗi bài lỗi mạng": [
                {"id": 2, "title": "Bài Lỗi Mạng", "artist": {"id": 2, "name": "Ca Sĩ Lỗi"}}
            ],
        },
        details_by_id={
            1: {"id": 1, "name": "Ca Sĩ Việt", "nb_fan": 500, "nb_album": 5},
            2: {"id": 2, "name": "Ca Sĩ Lỗi", "nb_fan": 500, "nb_album": 5},
        },
    )
    itunes_a = _StubITunes(
        responses={
            ("VN", "ca sĩ việt bài hát việt"): ITunesSearchResult(
                status="miss", results=[], country="VN"
            ),
            ("US", "ca sĩ việt bài hát việt"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Bài Hát Việt", "artistName": "Ca Sĩ Việt"}],
                country="US",
            ),
            ("VN", "ca sĩ lỗi bài lỗi mạng"): ITunesSearchResult(
                status="error", results=[], country="VN"
            ),
            ("US", "ca sĩ lỗi bài lỗi mạng"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Bài Lỗi Mạng", "artistName": "Ca Sĩ Lỗi"}],
                country="US",
            ),
        }
    )
    report_a = await verify_ranked_tracks(
        [
            _make_ranked("vi-fallback", "Bài Hát Việt", ["Ca Sĩ Việt"], score=0.95),
            _make_ranked("vi-err", "Bài Lỗi Mạng", ["Ca Sĩ Lỗi"], score=0.90),
        ],
        taste,
        AppConfig(),
        deezer_a,  # type: ignore[arg-type]
        itunes_a,  # type: ignore[arg-type]
        target_unheard_count=10,
    )
    assert [t.song.id for t in report_a.verified] == ["vi-fallback"]
    assert [(c, t) for c, t, _ in itunes_a.calls] == [
        ("VN", "Ca Sĩ Việt Bài Hát Việt"),
        ("US", "Ca Sĩ Việt Bài Hát Việt"),
        ("VN", "Ca Sĩ Lỗi Bài Lỗi Mạng"),
    ]

    # Subtest B: Real ITunesClient + StateStore circuit breaker (3 consecutive uncached errors ->
    # 4th pre-cached hit passes via cache_only=True, 5th uncached fails closed with 0 HTTP calls).
    store = StateStore(tmp_path / "state.db")
    try:
        http_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            term = request.url.params.get("term", "")
            http_calls.append(term)
            if term == "Cached Artist Song 4":
                return httpx.Response(
                    200,
                    json={"results": [{"trackName": "Song 4", "artistName": "Cached Artist"}]},
                )
            return httpx.Response(429)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            itunes_real = ITunesClient(store, http=http, rps=100.0, retry_base_delay=0.0)
            # Pre-populate cache for track 4 before the outage
            pre = await itunes_real.search_songs("Cached Artist Song 4", country="US")
            assert pre.status == "hit"
            http_calls.clear()

            deezer_b = _StubDeezer(
                tracks_by_query={
                    f"artist {i} song {i}": [
                        {"id": i, "title": f"Song {i}", "artist": {"id": 100 + i, "name": f"Artist {i}"}}
                    ]
                    for i in (1, 2, 3, 5)
                }
                | {
                    "cached artist song 4": [
                        {
                            "id": 4,
                            "title": "Song 4",
                            "artist": {"id": 104, "name": "Cached Artist"},
                        }
                    ]
                },
                details_by_id={
                    100 + i: {"id": 100 + i, "name": f"Artist {i}", "nb_fan": 500, "nb_album": 5}
                    for i in (1, 2, 3, 5)
                }
                | {104: {"id": 104, "name": "Cached Artist", "nb_fan": 500, "nb_album": 5}},
            )
            ranked_b = [
                _make_ranked("t1", "Song 1", ["Artist 1"], score=0.95),
                _make_ranked("t2", "Song 2", ["Artist 2"], score=0.94),
                _make_ranked("t3", "Song 3", ["Artist 3"], score=0.93),
                _make_ranked("t4", "Song 4", ["Cached Artist"], score=0.92),
                _make_ranked("t5", "Song 5", ["Artist 5"], score=0.91),
            ]
            report_b = await verify_ranked_tracks(
                ranked_b,
                taste,
                AppConfig(),
                deezer_b,  # type: ignore[arg-type]
                itunes_real,
                target_unheard_count=10,
                max_consecutive_itunes_errors=3,
            )

            assert report_b.itunes_circuit_broken is True
            assert [t.song.id for t in report_b.verified] == ["t4"]
            # Only tracks 1..3 hit HTTP (3 retries each); track 4 used SQLite cache; track 5 skipped HTTP
            assert set(http_calls) == {
                "Artist 1 Song 1",
                "Artist 2 Song 2",
                "Artist 3 Song 3",
            }
            assert "Artist 5 Song 5" not in http_calls
    finally:
        store.close()

    # Subtest C: Stop-early quota (`target_unheard_count=2`) stops verifying unheard #3+,
    # while later familiar tracks still pass Tier 1.
    deezer_c = _StubDeezer(
        tracks_by_query={
            f"u{i} track {i}": [
                {"id": i, "title": f"Track {i}", "artist": {"id": 200 + i, "name": f"U{i}"}}
            ]
            for i in (1, 2, 3)
        },
        details_by_id={
            200 + i: {"id": 200 + i, "name": f"U{i}", "nb_fan": 500, "nb_album": 5}
            for i in (1, 2, 3)
        },
    )
    itunes_c = _StubITunes(
        responses={
            ("US", f"u{i} track {i}"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": f"Track {i}", "artistName": f"U{i}"}],
                country="US",
            )
            for i in (1, 2, 3)
        }
    )
    ranked_c = [
        _make_ranked("u1", "Track 1", ["U1"], score=0.95),
        _make_ranked("u2", "Track 2", ["U2"], score=0.94),
        _make_ranked("u3", "Track 3", ["U3"], score=0.93),
        _make_ranked("fam-after", "Familiar Anchor", ["Fam Artist"], is_familiar=True, score=0.80),
    ]
    report_c = await verify_ranked_tracks(
        ranked_c,
        taste,
        AppConfig(),
        deezer_c,  # type: ignore[arg-type]
        itunes_c,  # type: ignore[arg-type]
        target_unheard_count=2,
    )
    assert [t.song.id for t in report_c.verified] == ["u1", "u2", "fam-after"]
    assert report_c.verified_unheard_count == 2
    assert deezer_c.search_tracks_calls == ["U1 Track 1", "U2 Track 2"]
    assert [t for _, t, _ in itunes_c.calls] == ["U1 Track 1", "U2 Track 2"]


@pytest.mark.asyncio
async def test_itunes_multi_artist_collaborations_and_genre_ampersand_preservation() -> None:
    taste = _make_taste()

    deezer = _StubDeezer(
        tracks_by_query={
            "tlinh nếu lúc đó": [
                {
                    "id": 1,
                    "title": "Nếu Lúc Đó",
                    "artist": {"id": 401, "name": "tlinh"},
                    "contributors": [{"name": "tlinh"}, {"name": "Low G"}],
                }
            ],
            "hieuthuhai ngủ một mình": [
                {
                    "id": 2,
                    "title": "Ngủ Một Mình",
                    "artist": {"id": 402, "name": "HIEUTHUHAI"},
                    "contributors": [{"name": "HIEUTHUHAI"}, {"name": "HURRYKNG"}],
                }
            ],
            "nguyên r&b đêm nay": [
                {
                    "id": 3,
                    "title": "Đêm Nay",
                    "artist": {"id": 403, "name": "Nguyên R&B"},
                }
            ],
            "nguyên r đêm nay": [
                {
                    "id": 4,
                    "title": "Đêm Nay",
                    "artist": {"id": 404, "name": "Nguyên R"},
                }
            ],
            "unknown collab track": [
                {
                    "id": 5,
                    "title": "Collab Track",
                    "artist": {"id": 405, "name": "Unknown"},
                }
            ],
        },
        details_by_id={
            401: {"id": 401, "name": "tlinh", "nb_fan": 5000, "nb_album": 10},
            402: {"id": 402, "name": "HIEUTHUHAI", "nb_fan": 8000, "nb_album": 12},
            403: {"id": 403, "name": "Nguyên R&B", "nb_fan": 500, "nb_album": 5},
            404: {"id": 404, "name": "Nguyên R", "nb_fan": 500, "nb_album": 5},
            405: {"id": 405, "name": "Unknown", "nb_fan": 500, "nb_album": 5},
        },
    )

    itunes = _StubITunes(
        responses={
            ("VN", "tlinh nếu lúc đó"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Nếu Lúc Đó", "artistName": "tlinh & Low G"}],
                country="VN",
            ),
            ("VN", "hieuthuhai ngủ một mình"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Ngủ Một Mình", "artistName": "HIEUTHUHAI, HURRYKNG"}],
                country="VN",
            ),
            ("VN", "nguyên r&b đêm nay"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Đêm Nay", "artistName": "Nguyên R&B"}],
                country="VN",
            ),
            ("VN", "nguyên r đêm nay"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Đêm Nay", "artistName": "Nguyên R&B"}],
                country="VN",
            ),
            ("US", "unknown collab track"): ITunesSearchResult(
                status="hit",
                results=[{"trackName": "Collab Track", "artistName": "Olivia Rodrigo & Y"}],
                country="US",
            ),
        }
    )

    ranked = [
        _make_ranked("collab-tlinh", "Nếu Lúc Đó", ["tlinh", "Low G"], score=0.95),
        _make_ranked("collab-hieu", "Ngủ Một Mình", ["HIEUTHUHAI", "HURRYKNG"], score=0.94),
        _make_ranked("rnb-exact", "Đêm Nay", ["Nguyên R&B"], score=0.93),
        _make_ranked("rnb-partial-reject", "Đêm Nay", ["Nguyên R"], score=0.92),
        _make_ranked("false-collab-vballad", "Collab Track", ["V-Ballad", "X"], score=0.91),
        _make_ranked("false-collab-other", "Collab Track", ["Unknown", "X"], score=0.90),
    ]

    report = await verify_ranked_tracks(
        ranked,
        taste,
        AppConfig(human_filter_mode="strict"),
        deezer,  # type: ignore[arg-type]
        itunes,  # type: ignore[arg-type]
        target_unheard_count=10,
    )

    assert [t.song.id for t in report.verified] == [
        "collab-tlinh",
        "collab-hieu",
        "rnb-exact",
    ]
    assert report.dropped_counts["ai_keyword"] == 1
    assert report.dropped_counts["itunes_unverified"] == 2
    assert _split_itunes_artists("Nguyên R&B") == ["Nguyên R&B"]
    assert _split_itunes_artists("A feat. B & C") == ["A", "B", "C"]
    assert _split_itunes_artists("A x B") == ["A", "B"]


@pytest.mark.asyncio
async def test_safe_nonneg_int_coerces_malformed_deezer_stats() -> None:
    assert _safe_nonneg_int(None) == 0
    assert _safe_nonneg_int(True) == 0
    assert _safe_nonneg_int(False) == 0
    assert _safe_nonneg_int(-12) == 0
    assert _safe_nonneg_int("n/a") == 0
    assert _safe_nonneg_int("250") == 250
    assert _safe_nonneg_int(float("inf")) == 0

    deezer = _StubDeezer(
        tracks_by_query={
            "malformed artist test song": [
                {"id": 1, "title": "Test Song", "artist": {"id": 901, "name": "Malformed Artist"}}
            ]
        },
        details_by_id={
            901: {
                "id": 901,
                "name": "Malformed Artist",
                "nb_fan": "not-a-number",
                "nb_album": True,
            }
        },
    )
    itunes = _StubITunes()
    report = await verify_ranked_tracks(
        [_make_ranked("malformed", "Test Song", ["Malformed Artist"])],
        _make_taste(),
        AppConfig(human_filter_mode="strict"),
        deezer,  # type: ignore[arg-type]
        itunes,  # type: ignore[arg-type]
        target_unheard_count=10,
    )
    assert report.verified == []
    assert report.dropped_counts["deezer_unverified"] == 1

