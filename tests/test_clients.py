"""Tests for Deezer Public API and YouTube Music InnerTube clients (Task 4)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mochy_discover.clients import ITunesClient, ITunesSearchResult
from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.db import StateStore
from mochy_discover.models import AlbumRef, ArtistRef, SongItem

DAY_SECS = 86_400


# ---------------------------------------------------------------------------
# DeezerClient Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deezer_retries_on_quota_code_4_and_caches_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []
    fake_mono = 100.0
    monkeypatch.setattr("mochy_discover.clients.deezer.time.monotonic", lambda: fake_mono)

    async def fake_sleep(delay: float) -> None:
        nonlocal fake_mono
        sleep_calls.append(delay)
        fake_mono += delay

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        assert request.url.host == "api.deezer.com"
        assert request.url.path == "/search/artist"
        assert request.url.params["q"] == "Wren Evans"
        if call_count == 1:
            return httpx.Response(
                200,
                json={"error": {"type": "Exception", "code": 4, "message": "Quota limit exceeded"}},
            )
        return httpx.Response(
            200,
            json={"data": [{"id": 77668902, "name": "Wren Evans", "nb_fan": 45000}]},
        )

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = DeezerClient(store, http=http, rps=4.0)
            artist = await client.search_artist("Wren Evans")
            assert artist is not None
            assert artist["id"] == 77668902
            assert artist["name"] == "Wren Evans"
            assert call_count == 2
            assert sleep_calls == [0.5]

            # Cached call: must not hit transport again
            cached = await client.search_artist("Wren Evans")
            assert cached is not None
            assert cached["id"] == 77668902
            assert call_count == 2
    finally:
        store.close()


@pytest.mark.asyncio
async def test_deezer_exponential_backoff_and_non_retryable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []
    fake_mono = 100.0
    monkeypatch.setattr("mochy_discover.clients.deezer.time.monotonic", lambda: fake_mono)

    async def fake_sleep(delay: float) -> None:
        nonlocal fake_mono
        sleep_calls.append(delay)
        fake_mono += delay

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls[path] = calls.get(path, 0) + 1
        if path == "/track/111":
            return httpx.Response(
                200,
                json={"error": {"type": "Exception", "code": 4, "message": "Quota limit exceeded"}},
            )
        # Non-retryable Deezer data error (code 800) should NOT retry
        return httpx.Response(
            200,
            json={"error": {"type": "DataException", "code": 800, "message": "no data"}},
        )

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = DeezerClient(store, http=http, rps=100.0, retry_base_delay=0.5)
            assert await client.track_details(111) is None
            assert calls["/track/111"] == 3
            assert sleep_calls == [0.5, 1.0]

            assert await client.album_details(999) is None
            assert calls["/album/999"] == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_deezer_retries_http_429_and_5xx_and_caches_all_endpoints_with_ttls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []
    fake_mono = 100.0
    monkeypatch.setattr("mochy_discover.clients.deezer.time.monotonic", lambda: fake_mono)

    async def fake_sleep(delay: float) -> None:
        nonlocal fake_mono
        sleep_calls.append(delay)
        fake_mono += delay

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts_by_path: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        attempts_by_path[path] = attempts_by_path.get(path, 0) + 1
        n = attempts_by_path[path]

        if path == "/artist/77668902/related":
            if n == 1:
                return httpx.Response(429, json={"error": "rate limited"})
            if n == 2:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(200, json={"data": [{"id": 101, "name": "GREY D"}]})
        if path == "/artist/77668902/radio":
            return httpx.Response(200, json={"data": [{"id": 201, "title": "Radio Track"}]})
        if path == "/artist/77668902/top":
            return httpx.Response(200, json={"data": [{"id": 301, "title": "Deep Cut"}]})
        if path == "/artist/77668902/albums":
            return httpx.Response(
                200,
                json={"data": [{"id": 401, "title": "Loi Choi", "release_date": "2024-01-10"}]},
            )
        if path == "/album/401":
            return httpx.Response(
                200,
                json={
                    "id": 401,
                    "title": "Loi Choi",
                    "genre_id": 132,
                    "genres": {"data": [{"id": 132, "name": "Pop"}]},
                    "release_date": "2024-01-10",
                    "tracks": {"data": [{"id": 501, "title": "Call Me"}]},
                },
            )
        if path == "/track/501":
            return httpx.Response(
                200,
                json={
                    "id": 501,
                    "title": "Call Me",
                    "bpm": 112.0,
                    "rank": 380000,
                    "release_date": "2024-01-10",
                    "duration": 205,
                    "explicit_lyrics": False,
                },
            )
        return httpx.Response(404, json={"error": {"code": 800, "message": "no data"}})

    now = 1_797_300_000_000
    monkeypatch.setattr("mochy_discover.clients.deezer._now_ms", lambda: now)

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = DeezerClient(store, http=http, rps=4.0)

            related = await client.artist_related(77668902, limit=15)
            assert related == [{"id": 101, "name": "GREY D"}]
            assert attempts_by_path["/artist/77668902/related"] == 3
            assert len(sleep_calls) >= 2

            radio = await client.artist_radio(77668902, limit=25)
            assert radio[0]["id"] == 201

            top = await client.artist_top(77668902, limit=15)
            assert top[0]["id"] == 301

            albums = await client.artist_albums(77668902, limit=10)
            assert albums[0]["id"] == 401

            album = await client.album_details(401)
            assert album is not None
            assert album["genre_id"] == 132
            assert album["release_date"] == "2024-01-10"
            assert album["tracks"]["data"][0]["id"] == 501

            track = await client.track_details(501)
            assert track is not None
            assert track["bpm"] == 112.0
            assert track["rank"] == 380000
            assert track["duration"] == 205
            assert track["explicit_lyrics"] is False

            # Verify TTLs persisted in api_cache
            rows = {
                r["cache_key"]: int(r["expires_at"]) - int(r["fetched_at"])
                for r in store._conn.execute(
                    "SELECT cache_key, fetched_at, expires_at FROM api_cache"
                ).fetchall()
            }
            assert any(k.startswith("deezer:artist_related:") and v == 14 * DAY_SECS * 1000 for k, v in rows.items())
            assert any(k.startswith("deezer:artist_radio:") and v == 3 * DAY_SECS * 1000 for k, v in rows.items())
            assert any(k.startswith("deezer:artist_top:") and v == 14 * DAY_SECS * 1000 for k, v in rows.items())
            assert any(k.startswith("deezer:artist_albums:") and v == 3 * DAY_SECS * 1000 for k, v in rows.items())
            assert any(k.startswith("deezer:album:") and v == 30 * DAY_SECS * 1000 for k, v in rows.items())
            assert any(k.startswith("deezer:track:") and v == 30 * DAY_SECS * 1000 for k, v in rows.items())
    finally:
        store.close()


@pytest.mark.asyncio
async def test_deezer_returns_none_gracefully_after_exhausted_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(asyncio, "sleep", lambda _: asyncio.sleep(0) if False else _noop_async())
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("DNS/network unreachable", request=request)

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = DeezerClient(store, http=http, rps=100.0)
            assert await client.search_artist("Wren Evans") is None
            assert attempts == 3  # 1 initial + 2 retries
            assert await client.artist_related(1) == []
            assert await client.artist_radio(1) == []
            assert await client.artist_top(1) == []
            assert await client.artist_albums(1) == []
            assert await client.album_details(1) is None
            assert await client.track_details(1) is None

            # Failures must NOT be cached
            count = store._conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0]
            assert count == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_deezer_rate_limiter_spaces_concurrent_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    fake_now = 100.0

    monkeypatch.setattr("mochy_discover.clients.deezer.time.monotonic", lambda: fake_now)

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        aid = request.url.path.split("/")[2]
        return httpx.Response(200, json={"data": [{"id": int(aid)}]})

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = DeezerClient(store, http=http, rps=4.0)
            await asyncio.gather(
                client.artist_top(1),
                client.artist_top(2),
                client.artist_top(3),
            )
            # 1st slot at 100.0 (no wait), 2nd at 100.25 (+0.25s), 3rd at 100.50 (+0.50s)
            assert len(waits) == 2
            assert waits[0] == pytest.approx(0.25)
            assert waits[1] == pytest.approx(0.50)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_deezer_http_lifecycle_owned_vs_caller_provided(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    try:
        async with DeezerClient(store) as owned_client:
            internal_http = owned_client._http
            assert internal_http.is_closed is False
        assert internal_http.is_closed is True

        caller_http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []}))
        )
        async with DeezerClient(store, http=caller_http) as borrowed_client:
            assert await borrowed_client.artist_top(1) == []
        assert caller_http.is_closed is False
        await caller_http.aclose()
    finally:
        store.close()


async def _noop_async() -> None:
    return None


# ---------------------------------------------------------------------------
# InnerTube Fixtures & Tests
# ---------------------------------------------------------------------------


def _flex_col(runs: list[dict[str, Any]]) -> dict[str, Any]:
    return {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": runs}}}


def _artist_run(name: str, channel_id: str) -> dict[str, Any]:
    return {
        "text": name,
        "navigationEndpoint": {
            "browseEndpoint": {
                "browseId": channel_id,
                "browseEndpointContextSupportedConfigs": {
                    "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ARTIST"}
                },
            }
        },
    }


def _album_run(name: str, browse_id: str) -> dict[str, Any]:
    return {
        "text": name,
        "navigationEndpoint": {
            "browseEndpoint": {
                "browseId": browse_id,
                "browseEndpointContextSupportedConfigs": {
                    "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ALBUM"}
                },
            }
        },
    }


def _song_list_renderer(
    video_id: str,
    title: str,
    artists: list[tuple[str, str]],
    album: tuple[str, str] | None,
    duration_text: str,
    music_video_type: str = "MUSIC_VIDEO_TYPE_ATV",
    explicit: bool = False,
) -> dict[str, Any]:
    artist_runs: list[dict[str, Any]] = []
    for idx, (aname, aid) in enumerate(artists):
        if idx > 0:
            artist_runs.append({"text": " & "})
        artist_runs.append(_artist_run(aname, aid))

    second_runs = list(artist_runs)
    if album is not None:
        second_runs.append({"text": " • "})
        second_runs.append(_album_run(album[0], album[1]))
    second_runs.append({"text": " • "})
    second_runs.append({"text": duration_text})

    badges = (
        [{"musicInlineBadgeRenderer": {"icon": {"iconType": "MUSIC_EXPLICIT_BADGE"}}}]
        if explicit
        else []
    )
    return {
        "musicResponsiveListItemRenderer": {
            "playlistItemData": {"videoId": video_id},
            "flexColumns": [
                _flex_col(
                    [
                        {
                            "text": title,
                            "navigationEndpoint": {
                                "watchEndpoint": {
                                    "videoId": video_id,
                                    "watchEndpointMusicSupportedConfigs": {
                                        "watchEndpointMusicConfig": {
                                            "musicVideoType": music_video_type
                                        }
                                    },
                                }
                            },
                        }
                    ]
                ),
                _flex_col(second_runs),
            ],
            "fixedColumns": [
                {
                    "musicResponsiveListItemFixedColumnRenderer": {
                        "text": {"runs": [{"text": duration_text}]}
                    }
                }
            ],
            "thumbnail": {
                "musicThumbnailRenderer": {
                    "thumbnail": {
                        "thumbnails": [
                            {"url": f"https://img/{video_id}_sm.jpg", "width": 60, "height": 60},
                            {"url": f"https://img/{video_id}_lg.jpg", "width": 544, "height": 544},
                        ]
                    }
                }
            },
            "overlay": {
                "musicItemThumbnailOverlayRenderer": {
                    "content": {
                        "musicPlayButtonRenderer": {
                            "playNavigationEndpoint": {
                                "watchEndpoint": {
                                    "videoId": video_id,
                                    "watchEndpointMusicSupportedConfigs": {
                                        "watchEndpointMusicConfig": {
                                            "musicVideoType": music_video_type
                                        }
                                    },
                                }
                            }
                        }
                    }
                }
            },
            "badges": badges,
        }
    }


@pytest.mark.asyncio
async def test_innertube_parses_search_songs_next_related_and_artist_similar(
    tmp_path: Path,
) -> None:
    seen_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/sw.js_data":
            return httpx.Response(
                200,
                text=")]}'\n" + json.dumps([[None, None, ["ignore", "CgtVisitorTest123"]]]),
            )

        assert request.method == "POST"
        assert request.url.host == "music.youtube.com"
        assert request.url.query == b"prettyPrint=false"
        assert request.headers["X-YouTube-Client-Name"] == "67"
        assert request.headers["X-YouTube-Client-Version"] == "1.20260707.12.00"
        assert request.headers["Origin"] == "https://music.youtube.com"
        assert request.headers["X-Goog-Visitor-Id"] == "CgtVisitorTest123"

        body = json.loads(request.content.decode("utf-8"))
        assert body["context"]["client"]["clientName"] == "WEB_REMIX"
        assert body["context"]["client"]["clientVersion"] == "1.20260707.12.00"
        assert body["context"]["client"]["visitorData"] == "CgtVisitorTest123"
        seen_requests.append({"path": request.url.path, "body": body})

        if request.url.path == "/youtubei/v1/search":
            assert body["params"] == "EgWKAQIIAWoKEAkQBRAKEAMQBA=="
            return httpx.Response(
                200,
                json={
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
                                                                _song_list_renderer(
                                                                    video_id="XsdoVvSMzD0",
                                                                    title="Tò Te",
                                                                    artists=[("Wren Evans", "UCwren123")],
                                                                    album=("Loi Choi", "MPREb_wren1"),
                                                                    duration_text="3:35",
                                                                    music_video_type="MUSIC_VIDEO_TYPE_ATV",
                                                                    explicit=True,
                                                                )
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
                },
            )

        if request.url.path == "/youtubei/v1/next":
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "singleColumnMusicWatchNextResultsRenderer": {
                            "tabbedRenderer": {
                                "watchNextTabbedResultsRenderer": {
                                    "tabs": [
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
                                                                            "videoId": "NextVid0001",
                                                                            "title": {"runs": [{"text": "Cơn Đau"}]},
                                                                            "longBylineText": {
                                                                                "runs": [
                                                                                    _artist_run("Wren Evans", "UCwren123"),
                                                                                    {"text": " • "},
                                                                                    _album_run("Loi Choi", "MPREb_wren1"),
                                                                                    {"text": " • "},
                                                                                    {"text": "2023"},
                                                                                ]
                                                                            },
                                                                            "lengthText": {"runs": [{"text": "4:02"}]},
                                                                            "thumbnail": {
                                                                                "thumbnails": [
                                                                                    {"url": "https://img/next_sm.jpg", "width": 60, "height": 60},
                                                                                    {"url": "https://img/next_lg.jpg", "width": 544, "height": 544},
                                                                                ]
                                                                            },
                                                                            "navigationEndpoint": {
                                                                                "watchEndpoint": {
                                                                                    "videoId": "NextVid0001",
                                                                                    "watchEndpointMusicSupportedConfigs": {
                                                                                        "watchEndpointMusicConfig": {
                                                                                            "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                                                                                        }
                                                                                    },
                                                                                }
                                                                            },
                                                                        }
                                                                    }
                                                                ]
                                                            }
                                                        }
                                                    }
                                                },
                                            }
                                        },
                                        {
                                            "tabRenderer": {
                                                "title": "Lyrics",
                                                "endpoint": {"browseEndpoint": {"browseId": "MPLYt_1"}},
                                            }
                                        },
                                        {
                                            "tabRenderer": {
                                                "title": "Related",
                                                "endpoint": {"browseEndpoint": {"browseId": "MPTRt_abc123"}},
                                            }
                                        },
                                    ]
                                }
                            }
                        }
                    }
                },
            )

        if request.url.path == "/youtubei/v1/browse":
            bid = body["browseId"]
            if bid == "MPTRt_abc123":
                return httpx.Response(
                    200,
                    json={
                        "contents": {
                            "sectionListRenderer": {
                                "contents": [
                                    {
                                        "musicCarouselShelfRenderer": {
                                            "header": {
                                                "musicCarouselShelfBasicHeaderRenderer": {
                                                    "title": {"runs": [{"text": "You might also like"}]}
                                                }
                                            },
                                            "contents": [
                                                {
                                                    "musicTwoRowItemRenderer": {
                                                        "title": {"runs": [{"text": "Đưa Em Về Nhà"}]},
                                                        "subtitle": {
                                                            "runs": [
                                                                _artist_run("GREY D", "UCgreyd"),
                                                                {"text": " • "},
                                                                _album_run("Dự Báo Thời Tiết", "MPREb_greyd"),
                                                            ]
                                                        },
                                                        "thumbnailRenderer": {
                                                            "musicThumbnailRenderer": {
                                                                "thumbnail": {
                                                                    "thumbnails": [
                                                                        {"url": "https://img/rel1.jpg", "width": 544, "height": 544}
                                                                    ]
                                                                }
                                                            }
                                                        },
                                                        "navigationEndpoint": {
                                                            "watchEndpoint": {
                                                                "videoId": "RelSong0001",
                                                                "watchEndpointMusicSupportedConfigs": {
                                                                    "watchEndpointMusicConfig": {
                                                                        "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                                                                    }
                                                                },
                                                            }
                                                        },
                                                    }
                                                }
                                            ],
                                        }
                                    }
                                ]
                            }
                        }
                    },
                )

            if bid == "UCwren123":
                return httpx.Response(
                    200,
                    json={
                        "header": {
                            "musicImmersiveHeaderRenderer": {
                                "title": {"runs": [{"text": "Wren Evans"}]}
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
                                                            "musicShelfRenderer": {
                                                                "title": {"runs": [{"text": "Songs"}]},
                                                                "contents": [
                                                                    _song_list_renderer(
                                                                        video_id="ArtSong0001",
                                                                        title="Phóng Đổ Tim Em",
                                                                        artists=[("Wren Evans", "UCwren123")],
                                                                        album=("Loi Choi", "MPREb_wren1"),
                                                                        duration_text="3:10",
                                                                    )
                                                                ],
                                                            }
                                                        },
                                                        {
                                                            "musicCarouselShelfRenderer": {
                                                                "header": {
                                                                    "musicCarouselShelfBasicHeaderRenderer": {
                                                                        "title": {"runs": [{"text": "Albums"}]}
                                                                    }
                                                                },
                                                                "contents": [
                                                                    {
                                                                        "musicTwoRowItemRenderer": {
                                                                            "title": {"runs": [{"text": "Loi Choi"}]},
                                                                            "subtitle": {"runs": [{"text": "Album"}, {"text": " • "}, {"text": "2023"}]},
                                                                            "thumbnailRenderer": {
                                                                                "musicThumbnailRenderer": {
                                                                                    "thumbnail": {"thumbnails": [{"url": "https://img/alb1.jpg", "width": 544, "height": 544}]}
                                                                                }
                                                                            },
                                                                            "navigationEndpoint": {
                                                                                "browseEndpoint": {
                                                                                    "browseId": "MPREb_wren1",
                                                                                    "browseEndpointContextSupportedConfigs": {
                                                                                        "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ALBUM"}
                                                                                    },
                                                                                }
                                                                            },
                                                                        }
                                                                    }
                                                                ],
                                                            }
                                                        },
                                                        {
                                                            "musicCarouselShelfRenderer": {
                                                                "header": {
                                                                    "musicCarouselShelfBasicHeaderRenderer": {
                                                                        "title": {"runs": [{"text": "Fans might also like"}]}
                                                                    }
                                                                },
                                                                "contents": [
                                                                    {
                                                                        "musicTwoRowItemRenderer": {
                                                                            "title": {"runs": [{"text": "tlinh"}]},
                                                                            "subtitle": {"runs": [{"text": "1.2M subscribers"}]},
                                                                            "thumbnailRenderer": {
                                                                                "musicThumbnailRenderer": {
                                                                                    "thumbnail": {"thumbnails": [{"url": "https://img/sim1.jpg", "width": 544, "height": 544}]}
                                                                                }
                                                                            },
                                                                            "navigationEndpoint": {
                                                                                "browseEndpoint": {
                                                                                    "browseId": "UCsimilar123",
                                                                                    "browseEndpointContextSupportedConfigs": {
                                                                                        "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ARTIST"}
                                                                                    },
                                                                                }
                                                                            },
                                                                        }
                                                                    }
                                                                ],
                                                            }
                                                        },
                                                    ]
                                                }
                                            }
                                        }
                                    }
                                ]
                            }
                        },
                    },
                )

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = InnerTubeClient(store, http=http, max_concurrency=4)

            songs = await client.search_songs("Wren Evans To Te", limit=10)
            assert len(songs) == 1
            assert songs[0] == SongItem(
                id="XsdoVvSMzD0",
                title="Tò Te",
                artists=[ArtistRef(name="Wren Evans", id="UCwren123")],
                album=AlbumRef(name="Loi Choi", id="MPREb_wren1"),
                duration=215,
                thumbnail="https://img/XsdoVvSMzD0_lg.jpg",
                explicit=True,
                music_video_type="MUSIC_VIDEO_TYPE_ATV",
                source=None,
            )

            radio_songs, related_id = await client.watch_next("XsdoVvSMzD0")
            assert related_id == "MPTRt_abc123"
            assert len(radio_songs) == 1
            assert radio_songs[0].id == "NextVid0001"
            assert radio_songs[0].duration == 242
            assert radio_songs[0].thumbnail == "https://img/next_lg.jpg"
            assert radio_songs[0].artists == [ArtistRef(name="Wren Evans", id="UCwren123")]
            assert radio_songs[0].album == AlbumRef(name="Loi Choi", id="MPREb_wren1")

            rel_songs = await client.related_songs(related_id)
            assert len(rel_songs) == 1
            assert rel_songs[0].id == "RelSong0001"
            assert rel_songs[0].artists == [ArtistRef(name="GREY D", id="UCgreyd")]
            assert rel_songs[0].album == AlbumRef(name="Dự Báo Thời Tiết", id="MPREb_greyd")

            artist_info = await client.artist_page("UCwren123")
            assert artist_info["name"] == "Wren Evans"
            assert [s.id for s in artist_info["songs"]] == ["ArtSong0001"]
            assert artist_info["albums"][0]["browse_id"] == "MPREb_wren1"
            assert artist_info["albums"][0]["year"] == 2023
            assert artist_info["similar_artists"] == [ArtistRef(name="tlinh", id="UCsimilar123")]

            # Second calls hit cache without new POST requests
            post_count_before = len(seen_requests)
            assert (await client.search_songs("Wren Evans To Te"))[0].id == "XsdoVvSMzD0"
            assert (await client.watch_next("XsdoVvSMzD0"))[1] == "MPTRt_abc123"
            assert (await client.related_songs("MPTRt_abc123"))[0].id == "RelSong0001"
            assert (await client.artist_page("UCwren123"))["name"] == "Wren Evans"
            assert len(seen_requests) == post_count_before
    finally:
        store.close()


@pytest.mark.asyncio
async def test_innertube_search_playlists_playlist_songs_and_cache_ttls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_797_300_000_000
    monkeypatch.setattr("mochy_discover.clients.innertube._now_ms", lambda: now)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/youtubei/v1/search":
            if body.get("params") == "EgeKAQQoAEABagoQAxAEEAoQCRAF":
                return httpx.Response(
                    200,
                    json={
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
                                                                                _flex_col([{"text": "V-Pop Chill Mix"}]),
                                                                                _flex_col(
                                                                                    [
                                                                                        {"text": "Playlist"},
                                                                                        {"text": " • "},
                                                                                        {"text": "Curator VN"},
                                                                                        {"text": " • "},
                                                                                        {"text": "42 songs"},
                                                                                    ]
                                                                                ),
                                                                            ],
                                                                            "thumbnail": {
                                                                                "musicThumbnailRenderer": {
                                                                                    "thumbnail": {
                                                                                        "thumbnails": [
                                                                                            {"url": "https://img/pl1.jpg", "width": 544, "height": 544}
                                                                                        ]
                                                                                    }
                                                                                }
                                                                            },
                                                                            "navigationEndpoint": {
                                                                                "browseEndpoint": {
                                                                                    "browseId": "VLPLxyz999",
                                                                                    "browseEndpointContextSupportedConfigs": {
                                                                                        "browseEndpointContextMusicConfig": {
                                                                                            "pageType": "MUSIC_PAGE_TYPE_PLAYLIST"
                                                                                        }
                                                                                    },
                                                                                }
                                                                            },
                                                                        }
                                                                    }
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
                    },
                )
            return httpx.Response(
                200,
                json={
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
                                                                _song_list_renderer(
                                                                    video_id="GenreVid001",
                                                                    title="Nàng Thơ",
                                                                    artists=[("Hoàng Dũng", "UChoangdung")],
                                                                    album=None,
                                                                    duration_text="4:14",
                                                                )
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
                },
            )

        if request.url.path == "/youtubei/v1/browse":
            assert body["browseId"] == "VLPLxyz999"
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "twoColumnBrowseResultsRenderer": {
                            "secondaryContents": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "musicPlaylistShelfRenderer": {
                                                "contents": [
                                                    _song_list_renderer(
                                                        video_id="PlSong00001",
                                                        title="Đôi Mình",
                                                        artists=[("Chuột Sấm Sét", "UCchuot")],
                                                        album=None,
                                                        duration_text="3:32",
                                                    )
                                                ]
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = InnerTubeClient(store, http=http, max_concurrency=4)

            playlists = await client.search_playlists("v-ballad", limit=5)
            assert len(playlists) == 1
            assert playlists[0]["id"] == "PLxyz999"
            assert playlists[0]["title"] == "V-Pop Chill Mix"
            assert playlists[0]["author"] == "Curator VN"
            assert playlists[0]["song_count_text"] == "42 songs"

            pl_songs = await client.playlist_songs("PLxyz999", limit=30)
            assert len(pl_songs) == 1
            assert pl_songs[0].id == "PlSong00001"
            assert pl_songs[0].duration == 212

            exact_songs = await client.search_songs("Hoàng Dũng Nàng Thơ")
            genre_songs = await client.search_songs("v-ballad", is_genre=True)
            assert exact_songs[0].id == "GenreVid001"
            assert genre_songs[0].id == "GenreVid001"

            rows = {
                r["cache_key"]: int(r["expires_at"]) - int(r["fetched_at"])
                for r in store._conn.execute(
                    "SELECT cache_key, fetched_at, expires_at FROM api_cache"
                ).fetchall()
            }
            assert any("search_songs:exact:" in k and v == 30 * DAY_SECS * 1000 for k, v in rows.items())
            assert any("search_songs:genre:" in k and v == 3 * DAY_SECS * 1000 for k, v in rows.items())
            assert any("search_playlists:" in k and v == 3 * DAY_SECS * 1000 for k, v in rows.items())
            assert any("playlist:PLxyz999" in k and v == 3 * DAY_SECS * 1000 for k, v in rows.items())
    finally:
        store.close()


@pytest.mark.asyncio
async def test_innertube_graceful_fallback_semaphore_and_http_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_sleep = asyncio.sleep
    in_flight = 0
    max_seen = 0
    fail_call_count = 0
    fail_paths: set[str] = set()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_seen, fail_call_count
        if request.url.path == "/sw.js_data":
            raise httpx.ConnectError("sw.js_data unavailable", request=request)
        in_flight += 1
        max_seen = max(max_seen, in_flight)
        try:
            await real_sleep(0.02)
            body = json.loads(request.content.decode("utf-8"))
            is_fail = (
                body.get("query") == "fail"
                or "fail" in str(body.get("browseId") or "").lower()
                or "fail" in str(body.get("videoId") or "").lower()
            )
            if is_fail:
                fail_call_count += 1
                fail_paths.add(request.url.path)
                raise httpx.ConnectError("network down", request=request)
            return httpx.Response(200, json={"contents": {}})
        finally:
            in_flight -= 1

    store = StateStore(tmp_path / "state.db")
    try:
        caller_http = httpx.AsyncClient(transport=httpx.MockTransport(slow_handler))
        async with InnerTubeClient(store, http=caller_http, max_concurrency=2) as client:
            # Concurrency gate allows up to 2 but never exceeds max_concurrency=2
            await asyncio.gather(*[client.search_songs(f"q{i}") for i in range(6)])
            assert max_seen == 2

            cache_keys_before_failures = {
                r["cache_key"]
                for r in store._conn.execute("SELECT cache_key FROM api_cache").fetchall()
            }

            monkeypatch.setattr(asyncio, "sleep", lambda _: _noop_async())

            # Network errors degrade gracefully without raising or caching
            assert await client.search_songs("fail") == []
            assert await client.search_playlists("fail") == []
            assert await client.playlist_songs("VLPLfail") == []
            assert await client.watch_next("vidfail1234") == ([], None)
            assert await client.related_songs("MPTRt_fail") == []
            assert await client.artist_page("UCfail") == {
                "name": "",
                "songs": [],
                "albums": [],
                "similar_artists": [],
            }

            cache_keys_after_failures = {
                r["cache_key"]
                for r in store._conn.execute("SELECT cache_key FROM api_cache").fetchall()
            }
            assert fail_call_count == 18  # 6 endpoints * (1 initial + 2 retries)
            assert fail_paths == {
                "/youtubei/v1/search",
                "/youtubei/v1/browse",
                "/youtubei/v1/next",
            }
            assert cache_keys_after_failures == cache_keys_before_failures
            assert not any("fail" in k.lower() for k in cache_keys_after_failures)
        assert caller_http.is_closed is False
        await caller_http.aclose()

        async with InnerTubeClient(store) as owned_client:
            internal_http = owned_client._http
            assert internal_http.is_closed is False
        assert internal_http.is_closed is True
    finally:
        store.close()


@pytest.mark.asyncio
async def test_innertube_watch_next_wrapper_automix_and_artist_fallback(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/youtubei/v1/next":
            if body.get("playlistId") == "RDAMPL_AUTO":
                return httpx.Response(
                    200,
                    json={
                        "contents": {
                            "singleColumnMusicWatchNextResultsRenderer": {
                                "tabbedRenderer": {
                                    "watchNextTabbedResultsRenderer": {
                                        "tabs": [
                                            {
                                                "tabRenderer": {
                                                    "content": {
                                                        "musicQueueRenderer": {
                                                            "content": {
                                                                "playlistPanelRenderer": {
                                                                    "contents": [
                                                                        {
                                                                            "playlistPanelVideoWrapperRenderer": {
                                                                                "primaryRenderer": {
                                                                                    "playlistPanelVideoRenderer": {
                                                                                        "videoId": "AutoVid0002",
                                                                                        "title": {"runs": [{"text": "Auto Track"}]},
                                                                                        "longBylineText": {
                                                                                            "runs": [{"text": "Some Artist"}]
                                                                                        },
                                                                                        "lengthText": {"runs": [{"text": "3:00"}]},
                                                                                    }
                                                                                }
                                                                            }
                                                                        }
                                                                    ]
                                                                }
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        ]
                                    }
                                }
                            }
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "singleColumnMusicWatchNextResultsRenderer": {
                            "tabbedRenderer": {
                                "watchNextTabbedResultsRenderer": {
                                    "tabs": [
                                        {
                                            "tabRenderer": {
                                                "content": {
                                                    "musicQueueRenderer": {
                                                        "content": {
                                                            "playlistPanelRenderer": {
                                                                "contents": [
                                                                    {
                                                                        "playlistPanelVideoRenderer": {
                                                                            "videoId": "SeedVid0001",
                                                                            "title": {"runs": [{"text": "Seed"}]},
                                                                            "longBylineText": {"runs": [{"text": "Seed Artist"}]},
                                                                        }
                                                                    },
                                                                    {
                                                                        "automixPreviewVideoRenderer": {
                                                                            "content": {
                                                                                "automixPlaylistVideoRenderer": {
                                                                                    "navigationEndpoint": {
                                                                                        "watchPlaylistEndpoint": {
                                                                                            "playlistId": "RDAMPL_AUTO",
                                                                                            "params": "wAEB",
                                                                                        }
                                                                                    }
                                                                                }
                                                                            }
                                                                        }
                                                                    },
                                                                ]
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                        {"tabRenderer": {"title": "Lyrics"}},
                                        {
                                            "tabRenderer": {
                                                "title": "Related",
                                                "endpoint": {"browseEndpoint": {"browseId": "MPTRt_auto"}},
                                            }
                                        },
                                    ]
                                }
                            }
                        }
                    }
                },
            )

        if request.url.path == "/youtubei/v1/browse" and body.get("browseId") == "UCminimal1":
            return httpx.Response(
                200,
                json={
                    "header": {
                        "musicVisualHeaderRenderer": {
                            "title": {"runs": [{"text": "Minimal Artist"}]}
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
                                                        "musicShelfRenderer": {
                                                            "contents": [
                                                                {
                                                                    "musicResponsiveListItemRenderer": {
                                                                        "playlistItemData": {"videoId": "FallVid0001"},
                                                                        "flexColumns": [
                                                                            _flex_col([{"text": "Minimal Song"}]),
                                                                            _flex_col([{"text": "1.5M plays"}]),
                                                                        ],
                                                                    }
                                                                },
                                                                {
                                                                    "musicResponsiveListItemRenderer": {
                                                                        "playlistItemData": {"videoId": "FallVid0002"},
                                                                        "flexColumns": [
                                                                            _flex_col([{"text": "Album Linked Only"}]),
                                                                            _flex_col(
                                                                                [
                                                                                    {"text": "1.5M plays"},
                                                                                    {"text": " • "},
                                                                                    _album_run("Mini Album", "MPREb_min1"),
                                                                                ]
                                                                            ),
                                                                        ],
                                                                    }
                                                                },
                                                            ]
                                                        }
                                                    },
                                                    {
                                                        "musicCarouselShelfRenderer": {
                                                            "contents": [
                                                                {
                                                                    "musicTwoRowItemRenderer": {
                                                                        "title": {"runs": [{"text": "Minimal Album"}]},
                                                                        "subtitle": {"runs": [{"text": "Minimal Artist"}, {"text": " • "}, {"text": "2024"}]},
                                                                        "navigationEndpoint": {
                                                                            "browseEndpoint": {"browseId": "MPREb_min1"}
                                                                        },
                                                                    }
                                                                },
                                                                {
                                                                    "musicTwoRowItemRenderer": {
                                                                        "title": {"runs": [{"text": "Peer Artist"}]},
                                                                        "navigationEndpoint": {
                                                                            "browseEndpoint": {"browseId": "UCpeer999"}
                                                                        },
                                                                    }
                                                                },
                                                            ]
                                                        }
                                                    },
                                                ]
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    },
                },
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = InnerTubeClient(store, http=http, visitor_data="CgtPreset")
            songs, rel_id = await client.watch_next("SeedVid0001")
            assert [s.id for s in songs] == ["SeedVid0001", "AutoVid0002"]
            assert songs[1].duration == 180
            assert rel_id == "MPTRt_auto"

            art = await client.artist_page("UCminimal1")
            assert art["name"] == "Minimal Artist"
            assert art["songs"][0].artists == [ArtistRef(name="Minimal Artist", id="UCminimal1")]
            assert art["songs"][1].id == "FallVid0002"
            assert art["songs"][1].artists == [ArtistRef(name="Minimal Artist", id="UCminimal1")]
            assert art["songs"][1].album == AlbumRef(name="Mini Album", id="MPREb_min1")
            assert art["albums"][0]["year"] == 2024
            assert art["albums"][0]["artists"] == [{"name": "Minimal Artist", "id": None}]
            assert art["similar_artists"] == [ArtistRef(name="Peer Artist", id="UCpeer999")]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_innertube_retries_429_5xx_and_fast_fails_4xx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        q = body.get("query", "")
        attempts[q] = attempts.get(q, 0) + 1
        n = attempts[q]

        if q == "retry-success":
            if n == 1:
                return httpx.Response(429, text="Too Many Requests")
            if n == 2:
                return httpx.Response(503, text="Backend Unavailable")
            return httpx.Response(
                200,
                json={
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
                                                                _song_list_renderer(
                                                                    video_id="RetryVid001",
                                                                    title="Recovered Song",
                                                                    artists=[("Artist", "UCart1")],
                                                                    album=None,
                                                                    duration_text="3:15",
                                                                )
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
                },
            )
        if q == "bad-request":
            return httpx.Response(400, json={"error": {"code": 400}})
        if q == "always-500":
            return httpx.Response(500, text="Internal Server Error")
        if q == "album-only-unlinked":
            return httpx.Response(
                200,
                json={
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
                                                                        "playlistItemData": {"videoId": "NoArtVid001"},
                                                                        "flexColumns": [
                                                                            _flex_col([{"text": "Instrumental Cut"}]),
                                                                            _flex_col(
                                                                                [
                                                                                    {"text": "1.5M plays"},
                                                                                    {"text": " • "},
                                                                                    _album_run("OST Album", "MPREb_ost1"),
                                                                                ]
                                                                            ),
                                                                        ],
                                                                    }
                                                                }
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
                },
            )
        raise AssertionError(f"Unexpected query: {q}")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = InnerTubeClient(store, http=http, visitor_data="CgtTest")

            # 429 -> 503 -> 200 succeeds after 2 retries with exponential backoff
            songs = await client.search_songs("retry-success")
            assert len(songs) == 1
            assert songs[0].id == "RetryVid001"
            assert attempts["retry-success"] == 3
            assert sleep_calls == [0.5, 1.0]

            # 400 non-retryable fast-fails in 1 attempt with no backoff sleep and no caching
            sleep_calls.clear()
            assert await client.search_songs("bad-request") == []
            assert attempts["bad-request"] == 1
            assert sleep_calls == []

            # 500 retries 2 times (3 attempts total) and degrades to [] without caching
            assert await client.search_songs("always-500") == []
            assert attempts["always-500"] == 3
            assert sleep_calls == [0.5, 1.0]

            # Verify neither failure wrote to api_cache
            keys = {
                r["cache_key"]
                for r in store._conn.execute("SELECT cache_key FROM api_cache").fetchall()
            }
            assert not any("bad-request" in k or "always-500" in k for k in keys)

            # Album-only second line without fallback_artist never misclassifies album as artist
            no_art_songs = await client.search_songs("album-only-unlinked")
            assert len(no_art_songs) == 1
            assert no_art_songs[0].artists == []
            assert no_art_songs[0].album == AlbumRef(name="OST Album", id="MPREb_ost1")
    finally:
        store.close()


@pytest.mark.asyncio
async def test_innertube_playlist_songs_handles_null_section_list_renderer(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "contents": {
                    "singleColumnBrowseResultsRenderer": {
                        "tabs": [
                            {
                                "tabRenderer": {
                                    "content": {
                                        "sectionListRenderer": None,
                                    }
                                }
                            }
                        ]
                    }
                }
            },
        )

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = InnerTubeClient(store, http=http, visitor_data="CgtNullSec")
            songs = await client.playlist_songs("PLnullsec", limit=10)
            assert songs == []
            count = store._conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0]
            assert count == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_innertube_does_not_cache_missing_container_200_responses(
    tmp_path: Path,
) -> None:
    calls: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sw.js_data":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        endpoint = request.url.path.rsplit("/", 1)[-1]
        key = f"{endpoint}:{body.get('params', '')}:{body.get('browseId', '')}:{body.get('videoId', '')}"
        calls[key] = calls.get(key, 0) + 1
        attempt = calls[key]

        # First call returns HTTP 200 with missing expected container ({} / {"contents": {}})
        if attempt == 1:
            return httpx.Response(200, json={} if endpoint == "search" else {"contents": {}})

        if endpoint == "search" and body.get("params") == "EgWKAQIIAWoKEAkQBRAKEAMQBA==":
            return httpx.Response(
                200,
                json={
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
                                                                _song_list_renderer(
                                                                    video_id="RecSong0001",
                                                                    title="Recovered",
                                                                    artists=[("Artist", "UCart1")],
                                                                    album=None,
                                                                    duration_text="3:10",
                                                                )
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
                },
            )
        if endpoint == "search":
            return httpx.Response(
                200,
                json={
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
                                                                            _flex_col([{"text": "Recovered PL"}]),
                                                                            _flex_col([{"text": "Playlist"}, {"text": " • "}, {"text": "Curator"}]),
                                                                        ],
                                                                        "navigationEndpoint": {
                                                                            "browseEndpoint": {
                                                                                "browseId": "VLPLrec1",
                                                                                "browseEndpointContextSupportedConfigs": {
                                                                                    "browseEndpointContextMusicConfig": {
                                                                                        "pageType": "MUSIC_PAGE_TYPE_PLAYLIST"
                                                                                    }
                                                                                },
                                                                            }
                                                                        },
                                                                    }
                                                                }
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
                },
            )
        if endpoint == "browse" and str(body.get("browseId") or "").startswith("VL"):
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "twoColumnBrowseResultsRenderer": {
                            "secondaryContents": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "musicPlaylistShelfRenderer": {
                                                "contents": [
                                                    _song_list_renderer(
                                                        video_id="PlRec00001",
                                                        title="PL Track",
                                                        artists=[("Artist", "UCart1")],
                                                        album=None,
                                                        duration_text="3:00",
                                                    )
                                                ]
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        if endpoint == "next":
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "singleColumnMusicWatchNextResultsRenderer": {
                            "tabbedRenderer": {
                                "watchNextTabbedResultsRenderer": {
                                    "tabs": [
                                        {
                                            "tabRenderer": {
                                                "content": {
                                                    "musicQueueRenderer": {
                                                        "content": {
                                                            "playlistPanelRenderer": {
                                                                "contents": [
                                                                    {
                                                                        "playlistPanelVideoRenderer": {
                                                                            "videoId": "NextRec0001",
                                                                            "title": {"runs": [{"text": "Next Track"}]},
                                                                            "longBylineText": {"runs": [_artist_run("Artist", "UCart1")]},
                                                                        }
                                                                    }
                                                                ]
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                        {"tabRenderer": {"title": "Lyrics"}},
                                        {
                                            "tabRenderer": {
                                                "title": "Related",
                                                "endpoint": {"browseEndpoint": {"browseId": "MPTRt_rec1"}},
                                            }
                                        },
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        if endpoint == "browse":
            return httpx.Response(
                200,
                json={
                    "contents": {
                        "sectionListRenderer": {
                            "contents": [
                                {
                                    "musicShelfRenderer": {
                                        "contents": [
                                            _song_list_renderer(
                                                video_id="RelRec0001",
                                                title="Rel Track",
                                                artists=[("Artist", "UCart1")],
                                                album=None,
                                                duration_text="3:05",
                                            )
                                        ]
                                    }
                                }
                            ]
                        }
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = InnerTubeClient(store, http=http, visitor_data="CgtNoPoison")

            assert await client.search_songs("poison song") == []
            assert await client.search_playlists("poison pl") == []
            assert await client.playlist_songs("PLrec1") == []
            assert await client.watch_next("NextRec0001") == ([], None)
            assert await client.related_songs("MPTRt_rec1") == []

            # None of the missing-container 200 responses may poison api_cache
            assert store._conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0] == 0

            # Subsequent valid responses succeed cleanly
            assert [s.id for s in await client.search_songs("poison song")] == ["RecSong0001"]
            assert [p["id"] for p in await client.search_playlists("poison pl")] == ["PLrec1"]
            assert [s.id for s in await client.playlist_songs("PLrec1")] == ["PlRec00001"]
            next_songs, next_rel = await client.watch_next("NextRec0001")
            assert [s.id for s in next_songs] == ["NextRec0001"]
            assert next_rel == "MPTRt_rec1"
            assert [s.id for s in await client.related_songs("MPTRt_rec1")] == ["RelRec0001"]
            assert store._conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0] == 5
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Deezer Track/Artist Additions & ITunesClient Tests (Task 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deezer_search_tracks_and_artist_details_use_14d_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_797_300_000_000
    monkeypatch.setattr("mochy_discover.clients.deezer._now_ms", lambda: now)

    calls: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, dict(request.url.params)))
        if request.url.path == "/search/track":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 501,
                            "title": "To Te",
                            "artist": {"id": 77668902, "name": "Wren Evans"},
                        }
                    ]
                },
            )
        if request.url.path == "/artist/77668902":
            return httpx.Response(
                200,
                json={
                    "id": 77668902,
                    "name": "Wren Evans",
                    "nb_fan": 45000,
                    "nb_album": 12,
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = DeezerClient(store, http=http, rps=100.0)

            assert await client.search_tracks("   ") == []
            assert calls == []

            tracks = await client.search_tracks("  Wren   Evans  To Te ", limit=5)
            assert tracks == [
                {"id": 501, "title": "To Te", "artist": {"id": 77668902, "name": "Wren Evans"}}
            ]
            assert calls == [("/search/track", {"q": "Wren Evans To Te", "limit": "5"})]

            # Normalized cache hit must skip HTTP transport
            tracks_cached = await client.search_tracks("wren evans to te", limit=5)
            assert tracks_cached == tracks
            assert len(calls) == 1

            artist = await client.artist_details(77668902)
            assert artist is not None
            assert artist["nb_fan"] == 45000
            assert artist["nb_album"] == 12
            assert len(calls) == 2

            artist_cached = await client.artist_details(77668902)
            assert artist_cached == artist
            assert len(calls) == 2

            rows = {
                r["cache_key"]: int(r["expires_at"]) - int(r["fetched_at"])
                for r in store._conn.execute(
                    "SELECT cache_key, fetched_at, expires_at FROM api_cache"
                ).fetchall()
            }
            assert rows["deezer:search_track:wren evans to te:5"] == 14 * DAY_SECS * 1000
            assert rows["deezer:artist:77668902"] == 14 * DAY_SECS * 1000
    finally:
        store.close()


@pytest.mark.asyncio
async def test_itunes_client_caches_hits_and_200_misses_but_never_caches_429_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_797_300_000_000
    monkeypatch.setattr("mochy_discover.clients.itunes._now_ms", lambda: now)

    sleep_calls: list[float] = []
    fake_mono = 100.0
    monkeypatch.setattr("mochy_discover.clients.itunes.time.monotonic", lambda: fake_mono)

    async def fake_sleep(delay: float) -> None:
        nonlocal fake_mono
        sleep_calls.append(delay)
        fake_mono += delay

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    mode_by_term: dict[str, list[Any]] = {}
    http_calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "itunes.apple.com"
        assert request.url.path == "/search"
        params = dict(request.url.params)
        http_calls.append(params)
        term = params["term"]
        action = mode_by_term[term].pop(0)
        if isinstance(action, Exception):
            raise action
        return action

    store = StateStore(tmp_path / "state.db")
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ITunesClient(store, http=http, rps=100.0, retry_base_delay=1.0)

            # Empty term returns miss without transport
            empty_res = await client.search_songs("   ", country="vn")
            assert empty_res == ITunesSearchResult(status="miss", results=[], country="VN")
            assert http_calls == []

            # cache_only=True when cache absent returns error without transport
            absent_cache_only = await client.search_songs("Wren Evans To Te", cache_only=True)
            assert absent_cache_only == ITunesSearchResult(status="error", results=[], country="VN")
            assert http_calls == []

            # Clean HTTP 200 non-empty results -> status="hit", cached 14d
            hit_payload = {"trackId": 1001, "artistName": "Wren Evans", "trackName": "To Te"}
            mode_by_term["Wren Evans To Te"] = [
                httpx.Response(200, json={"resultCount": 1, "results": [hit_payload]})
            ]
            hit_res = await client.search_songs("Wren Evans To Te", country="VN", limit=5)
            assert hit_res == ITunesSearchResult(status="hit", results=[hit_payload], country="VN")
            assert http_calls[-1] == {
                "term": "Wren Evans To Te",
                "media": "music",
                "entity": "song",
                "country": "VN",
                "limit": "5",
            }
            calls_after_hit = len(http_calls)

            # Normalized second call and cache_only=True skip transport
            hit_cached = await client.search_songs("  wren  evans   to te ", country="vn", limit=5)
            assert hit_cached == hit_res
            hit_cache_only = await client.search_songs("Wren Evans To Te", cache_only=True)
            assert hit_cache_only == hit_res
            assert len(http_calls) == calls_after_hit

            # Clean HTTP 200 results: [] -> status="miss", cached 3d
            mode_by_term["Unknown Track"] = [
                httpx.Response(200, json={"resultCount": 0, "results": []})
            ]
            miss_res = await client.search_songs("Unknown Track", country="US", limit=5)
            assert miss_res == ITunesSearchResult(status="miss", results=[], country="US")
            calls_after_miss = len(http_calls)

            miss_cached = await client.search_songs("unknown track", country="us", limit=5)
            assert miss_cached == miss_res
            miss_cache_only = await client.search_songs("Unknown Track", country="US", cache_only=True)
            assert miss_cache_only == miss_res
            assert len(http_calls) == calls_after_miss

            # Verify TTLs for hit (14d) and miss (3d)
            rows = {
                r["cache_key"]: int(r["expires_at"]) - int(r["fetched_at"])
                for r in store._conn.execute(
                    "SELECT cache_key, fetched_at, expires_at FROM api_cache"
                ).fetchall()
            }
            assert rows["itunes:search:VN:wren evans to te:5"] == 14 * DAY_SECS * 1000
            assert rows["itunes:search:US:unknown track:5"] == 3 * DAY_SECS * 1000

            # HTTP 429 retries 2 times (3 total attempts) and never caches error
            sleep_calls.clear()
            before_429 = len(http_calls)
            mode_by_term["Rate Limited Song"] = [
                httpx.Response(429, text="Too Many Requests"),
                httpx.Response(429, text="Too Many Requests"),
                httpx.Response(429, text="Too Many Requests"),
                httpx.Response(200, json={"resultCount": 1, "results": [{"trackId": 2001}]}),
            ]
            err_429 = await client.search_songs("Rate Limited Song")
            assert err_429 == ITunesSearchResult(status="error", results=[], country="VN")
            assert len(http_calls) - before_429 == 3
            assert [d for d in sleep_calls if d >= 1.0] == [1.0, 2.0]
            # Subsequent call with healthy transport succeeds -> error was NOT cached
            ok_after_429 = await client.search_songs("Rate Limited Song")
            assert ok_after_429 == ITunesSearchResult(
                status="hit", results=[{"trackId": 2001}], country="VN"
            )

            # HTTP 403 returns error immediately without retry and never caches
            sleep_calls.clear()
            before_403 = len(http_calls)
            mode_by_term["Forbidden Song"] = [
                httpx.Response(403, text="Forbidden"),
                httpx.Response(200, json={"resultCount": 1, "results": [{"trackId": 2002}]}),
            ]
            err_403 = await client.search_songs("Forbidden Song")
            assert err_403 == ITunesSearchResult(status="error", results=[], country="VN")
            assert len(http_calls) - before_403 == 1
            assert [d for d in sleep_calls if d >= 1.0] == []
            ok_after_403 = await client.search_songs("Forbidden Song")
            assert ok_after_403 == ITunesSearchResult(
                status="hit", results=[{"trackId": 2002}], country="VN"
            )

            # HTTP 5xx retries 2 times and never caches
            before_5xx = len(http_calls)
            mode_by_term["Server Error Song"] = [
                httpx.Response(503, text="Unavailable"),
                httpx.Response(502, text="Bad Gateway"),
                httpx.Response(500, text="Internal Error"),
                httpx.Response(200, json={"resultCount": 1, "results": [{"trackId": 2003}]}),
            ]
            err_5xx = await client.search_songs("Server Error Song")
            assert err_5xx == ITunesSearchResult(status="error", results=[], country="VN")
            assert len(http_calls) - before_5xx == 3
            ok_after_5xx = await client.search_songs("Server Error Song")
            assert ok_after_5xx == ITunesSearchResult(
                status="hit", results=[{"trackId": 2003}], country="VN"
            )

            # httpx.RequestError retries 2 times and never caches
            before_net = len(http_calls)
            dummy_req = httpx.Request("GET", "https://itunes.apple.com/search")
            mode_by_term["Network Error Song"] = [
                httpx.ConnectError("boom 1", request=dummy_req),
                httpx.ConnectError("boom 2", request=dummy_req),
                httpx.ConnectError("boom 3", request=dummy_req),
                httpx.Response(200, json={"resultCount": 1, "results": [{"trackId": 2004}]}),
            ]
            err_net = await client.search_songs("Network Error Song")
            assert err_net == ITunesSearchResult(status="error", results=[], country="VN")
            assert len(http_calls) - before_net == 3
            ok_after_net = await client.search_songs("Network Error Song")
            assert ok_after_net == ITunesSearchResult(
                status="hit", results=[{"trackId": 2004}], country="VN"
            )
    finally:
        store.close()


@pytest.mark.asyncio
async def test_itunes_client_enforces_safe_default_rps_and_rate_spacing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    fake_now = 100.0
    monkeypatch.setattr("mochy_discover.clients.itunes.time.monotonic", lambda: fake_now)

    async def fake_sleep(delay: float) -> None:
        nonlocal fake_now
        waits.append(delay)
        fake_now += delay

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"resultCount": 0, "results": []})

    store = StateStore(tmp_path / "state.db")
    try:
        async with ITunesClient(store) as owned_client:
            assert owned_client._rps == 0.30
            assert owned_client._rps * 60 <= 18.0
            internal_http = owned_client._http
            assert internal_http.is_closed is False
        assert internal_http.is_closed is True

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ITunesClient(store, http=http)
            assert client._rps == 0.30

            await client.search_songs("First Uncached Song")
            await client.search_songs("Second Uncached Song")

            assert len(waits) == 1
            assert waits[0] >= (1.0 / 0.30) - 1e-9
            assert waits[0] == pytest.approx(1.0 / 0.30)
            assert http.is_closed is False
    finally:
        store.close()
