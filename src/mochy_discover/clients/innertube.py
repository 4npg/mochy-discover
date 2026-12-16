"""Async unauthenticated YouTube Music InnerTube (WEB_REMIX) client and renderer parsers."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Self

import httpx

from mochy_discover.db import StateStore
from mochy_discover.models import AlbumRef, ArtistRef, SongItem

YTM_BASE_URL = "https://music.youtube.com/youtubei/v1"
YTM_SW_JS_DATA_URL = "https://music.youtube.com/sw.js_data"
YTM_ORIGIN = "https://music.youtube.com"
YTM_CLIENT_NAME = "WEB_REMIX"
YTM_CLIENT_ID = "67"
YTM_CLIENT_VERSION = "1.20260707.12.00"
YTM_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

PARAMS_SEARCH_SONGS = "EgWKAQIIAWoKEAkQBRAKEAMQBA=="
PARAMS_SEARCH_PLAYLISTS = "EgeKAQQoAEABagoQAxAEEAoQCRAF"

_DAY_SECS = 86_400
_TTL_3D = 3 * _DAY_SECS
_TTL_7D = 7 * _DAY_SECS
_TTL_30D = 30 * _DAY_SECS
_MAX_RETRIES = 2
_RETRY_BASE_DELAY = 0.5
_DEFAULT_TIMEOUT_SECS = 15.0

_ARTIST_PAGE_TYPES = frozenset(
    {
        "MUSIC_PAGE_TYPE_ARTIST",
        "MUSIC_PAGE_TYPE_LIBRARY_ARTIST",
        "MUSIC_PAGE_TYPE_USER_CHANNEL",
    }
)
_ALBUM_PAGE_TYPES = frozenset({"MUSIC_PAGE_TYPE_ALBUM", "MUSIC_PAGE_TYPE_AUDIOBOOK"})
_META_WORDS = frozenset(
    {"song", "video", "album", "single", "ep", "playlist", "artist", "podcast", "episode"}
)
_POPULARITY_RE = re.compile(
    r"^[\d.,]+\s*[kmb]?\s*(?:plays?|views?|listeners?|subscribers?)$", re.IGNORECASE
)


def _now_ms() -> int:
    """Return current Unix epoch timestamp in milliseconds."""
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Renderer Navigation & Parsing Helpers (aligned with Mochy renderers.rs)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Run:
    text: str
    endpoint: dict[str, Any]

    def browse_id(self) -> str | None:
        bid = _dict(self.endpoint.get("browseEndpoint")).get("browseId")
        return bid if isinstance(bid, str) and bid else None

    def video_id(self) -> str | None:
        vid = _dict(self.endpoint.get("watchEndpoint")).get("videoId")
        return vid if isinstance(vid, str) and vid else None

    def page_type(self) -> str | None:
        return _endpoint_page_type(self.endpoint)

    def music_video_type(self) -> str | None:
        return _endpoint_music_video_type(self.endpoint)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _endpoint_page_type(endpoint: dict[str, Any]) -> str | None:
    pt = (
        _dict(endpoint.get("browseEndpoint"))
        .get("browseEndpointContextSupportedConfigs", {})
    )
    if not isinstance(pt, dict):
        return None
    val = _dict(pt.get("browseEndpointContextMusicConfig")).get("pageType")
    return val if isinstance(val, str) and val else None


def _endpoint_music_video_type(endpoint: dict[str, Any]) -> str | None:
    watch = _dict(endpoint.get("watchEndpoint"))
    if not watch:
        watch = _dict(endpoint.get("watchPlaylistEndpoint"))
    cfg = _dict(watch.get("watchEndpointMusicSupportedConfigs"))
    val = _dict(cfg.get("watchEndpointMusicConfig")).get("musicVideoType")
    return val if isinstance(val, str) and val else None


def _runs(node: Any) -> list[_Run]:
    result: list[_Run] = []
    for item in _list(_dict(node).get("runs")):
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if isinstance(text, str):
            result.append(_Run(text=text, endpoint=_dict(item.get("navigationEndpoint"))))
    return result


def _text(node: Any) -> str | None:
    runs = _runs(node)
    if runs:
        joined = "".join(r.text for r in runs)
        if joined:
            return joined
    simple = _dict(node).get("simpleText")
    return simple if isinstance(simple, str) and simple else None


def _thumbnail_url(node: Any) -> str | None:
    d = _dict(node)
    thumbs = _list(_dict(_dict(d.get("musicThumbnailRenderer")).get("thumbnail")).get("thumbnails"))
    if not thumbs:
        thumbs = _list(_dict(d.get("thumbnail")).get("thumbnails"))
    if not thumbs:
        thumbs = _list(d.get("thumbnails"))
    candidates = [t for t in thumbs if isinstance(t, dict) and isinstance(t.get("url"), str) and t.get("url")]
    if not candidates:
        return None
    best = max(
        enumerate(candidates),
        key=lambda pair: (
            int(pair[1].get("width") or 0) * int(pair[1].get("height") or 0),
            int(pair[1].get("width") or 0),
            pair[0],
        ),
    )[1]
    return str(best["url"])


def _has_explicit_badge(badges: Any) -> bool:
    for badge in _list(badges):
        icon = _dict(_dict(_dict(badge).get("musicInlineBadgeRenderer")).get("icon")).get("iconType")
        if icon == "MUSIC_EXPLICIT_BADGE":
            return True
    return False


def _play_button_endpoint(overlay: Any) -> dict[str, Any]:
    play = _dict(
        _dict(
            _dict(_dict(overlay).get("musicItemThumbnailOverlayRenderer"))
            .get("content")
        )
        .get("musicPlayButtonRenderer")
    ).get("playNavigationEndpoint")
    play_d = _dict(play)
    if "watchPlaylistEndpoint" in play_d:
        return _dict(play_d.get("watchPlaylistEndpoint"))
    return _dict(play_d.get("watchEndpoint"))


def _split_by_separator(runs: list[_Run]) -> list[list[_Run]]:
    parts: list[list[_Run]] = [[]]
    for run in runs:
        if run.text == " • " or run.text.strip() == "•":
            parts.append([])
        else:
            parts[-1].append(run)
    return [p for p in parts if p]


def _names_only(runs: list[_Run]) -> list[_Run]:
    return [r for idx, r in enumerate(runs) if idx % 2 == 0]


def parse_duration(raw: str) -> int | None:
    """Parse an `mm:ss` or `hh:mm:ss` duration string into total seconds."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    parts = cleaned.split(":")
    if not (2 <= len(parts) <= 3):
        return None
    total = 0
    for part in parts:
        if not part.isdigit():
            return None
        total = total * 60 + int(part)
    return total


def _is_meta_token(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return True
    if cleaned.lower() in _META_WORDS:
        return True
    if parse_duration(cleaned) is not None:
        return True
    if _POPULARITY_RE.match(cleaned):
        return True
    if cleaned in {"•", "&", ",", "|", "-"}:
        return True
    return False


def _is_artist_page(page_type: str | None) -> bool:
    return page_type in _ARTIST_PAGE_TYPES


def _is_album_page(page_type: str | None) -> bool:
    return page_type in _ALBUM_PAGE_TYPES


def _is_artist_run(run: _Run) -> bool:
    pt = run.page_type()
    bid = run.browse_id() or ""
    return _is_artist_page(pt) or (pt is None and bid.startswith("UC"))


def _is_album_run(run: _Run) -> bool:
    pt = run.page_type()
    bid = run.browse_id() or ""
    return _is_album_page(pt) or (pt is None and bid.startswith("MPREb_"))


def _is_non_artist_browse_run(run: _Run) -> bool:
    """Return True if a run carries a browseId for a non-artist page (album, playlist, etc.)."""
    return run.browse_id() is not None and not _is_artist_run(run)


def _parse_year(runs: list[_Run]) -> int | None:
    for run in reversed(runs):
        txt = run.text.strip()
        if txt.isdigit() and len(txt) == 4:
            year = int(txt)
            if 1900 <= year <= 2100:
                return year
    return None


def _parse_list_item(
    renderer: dict[str, Any],
    fallback_artist: ArtistRef | None = None,
) -> tuple[str, Any] | None:
    """Parse a `musicResponsiveListItemRenderer` into a typed `(kind, value)` tuple."""
    columns = [
        _dict(_dict(c).get("musicResponsiveListItemFlexColumnRenderer")).get("text")
        for c in _list(renderer.get("flexColumns"))
    ]
    if not columns:
        return None
    title_runs = _runs(columns[0])
    if not title_runs:
        return None
    title_run = title_runs[0]
    second_line = _runs(columns[1]) if len(columns) > 1 else []
    thumbnail = _thumbnail_url(renderer.get("thumbnail")) or ""
    explicit = _has_explicit_badge(renderer.get("badges"))

    endpoint = _dict(renderer.get("navigationEndpoint"))
    browse_id = _str(_dict(endpoint.get("browseEndpoint")).get("browseId"))
    page_type = _endpoint_page_type(endpoint)

    if browse_id is not None:
        parts = _split_by_separator(second_line)
        if _is_artist_page(page_type) or (page_type is None and browse_id.startswith("UC")):
            return ("artist", ArtistRef(name=title_run.text, id=browse_id))

        if _is_album_page(page_type) or (page_type is None and browse_id.startswith("MPREb_")):
            linked = [r for r in second_line if r.browse_id() is not None]
            if linked:
                artists = [ArtistRef(name=r.text, id=r.browse_id()) for r in linked]
            elif len(parts) > 1:
                artists = [ArtistRef(name=r.text, id=r.browse_id()) for r in _names_only(parts[1])]
            else:
                artists = []
            return (
                "album",
                {
                    "browse_id": browse_id,
                    "playlist_id": _str(_play_button_endpoint(renderer.get("overlay")).get("playlistId")),
                    "title": title_run.text,
                    "artists": [a.to_mochy_dict() for a in artists],
                    "year": _parse_year(second_line),
                    "thumbnail": thumbnail,
                    "explicit": explicit,
                },
            )

        if page_type == "MUSIC_PAGE_TYPE_PLAYLIST" or (page_type is None and browse_id.startswith("VL")):
            pl_id = browse_id[2:] if browse_id.startswith("VL") else browse_id
            author: str | None = None
            if len(parts) > 1:
                first_tok = parts[0][0].text.strip().lower()
                author_part = parts[1] if first_tok == "playlist" else parts[0]
                author = author_part[0].text if author_part else None
            elif parts:
                author = parts[0][0].text
            song_count_text = parts[-1][-1].text if len(parts) > 1 else None
            return (
                "playlist",
                {
                    "id": pl_id,
                    "title": title_run.text,
                    "author": author,
                    "song_count_text": song_count_text,
                    "thumbnail": thumbnail,
                },
            )
        return None

    play_ep = _play_button_endpoint(renderer.get("overlay"))
    video_id = (
        _str(_dict(renderer.get("playlistItemData")).get("videoId"))
        or title_run.video_id()
        or _str(play_ep.get("videoId"))
    )
    if video_id is None:
        return None

    all_runs = [run for col in columns for run in _runs(col)]
    artists = [
        ArtistRef(name=r.text, id=r.browse_id())
        for r in all_runs
        if _is_artist_run(r)
    ]
    if not artists:
        for part in _split_by_separator(second_line):
            clean = [
                ArtistRef(name=r.text, id=r.browse_id())
                for r in _names_only(part)
                if not _is_meta_token(r.text) and not _is_non_artist_browse_run(r)
            ]
            if clean:
                artists = clean
                break
    if not artists and fallback_artist is not None and fallback_artist.name:
        artists = [fallback_artist]

    album_run = next((r for r in all_runs if _is_album_run(r)), None)
    album = (
        AlbumRef(name=album_run.text, id=album_run.browse_id())
        if album_run is not None and album_run.browse_id() is not None
        else None
    )

    fixed_cols = _list(renderer.get("fixedColumns"))
    fixed_text = (
        _text(_dict(_dict(fixed_cols[0]).get("musicResponsiveListItemFixedColumnRenderer")).get("text"))
        if fixed_cols
        else None
    )
    duration = parse_duration(fixed_text) if fixed_text else None
    if duration is None:
        for run in reversed(all_runs):
            parsed = parse_duration(run.text)
            if parsed is not None:
                duration = parsed
                break

    play_music_cfg = _dict(
        _dict(play_ep.get("watchEndpointMusicSupportedConfigs")).get("watchEndpointMusicConfig")
    )
    music_video_type = _str(play_music_cfg.get("musicVideoType")) or title_run.music_video_type()

    return (
        "song",
        SongItem(
            id=video_id,
            title=title_run.text,
            artists=artists,
            album=album,
            duration=duration,
            thumbnail=thumbnail,
            explicit=explicit,
            music_video_type=music_video_type,
            source=None,
        ),
    )


def _parse_two_row_item(renderer: dict[str, Any]) -> tuple[str, Any] | None:
    """Parse a `musicTwoRowItemRenderer` into a typed `(kind, value)` tuple."""
    title_runs = _runs(renderer.get("title"))
    if not title_runs:
        return None
    title = title_runs[0].text
    endpoint = _dict(renderer.get("navigationEndpoint"))
    thumbnail = _thumbnail_url(renderer.get("thumbnailRenderer")) or ""
    subtitle = _runs(renderer.get("subtitle"))
    explicit = _has_explicit_badge(renderer.get("subtitleBadges"))

    watch_ep = _dict(endpoint.get("watchEndpoint"))
    video_id = _str(watch_ep.get("videoId"))
    if video_id is not None:
        parts = _names_only(subtitle)
        artists = [
            ArtistRef(name=r.text, id=r.browse_id())
            for r in parts
            if _is_artist_run(r)
        ]
        if not artists and subtitle:
            first_clean = next(
                (
                    r
                    for r in parts
                    if not _is_meta_token(r.text) and not _is_non_artist_browse_run(r)
                ),
                None,
            )
            if first_clean is not None:
                artists = [ArtistRef(name=first_clean.text, id=None)]
        album_run = next((r for r in parts if _is_album_run(r)), None)
        album = (
            AlbumRef(name=album_run.text, id=album_run.browse_id())
            if album_run is not None and album_run.browse_id() is not None
            else None
        )
        music_video_type = _endpoint_music_video_type(endpoint)
        return (
            "song",
            SongItem(
                id=video_id,
                title=title,
                artists=artists,
                album=album,
                duration=None,
                thumbnail=thumbnail,
                explicit=explicit,
                music_video_type=music_video_type,
                source=None,
            ),
        )

    browse_id = _str(_dict(endpoint.get("browseEndpoint")).get("browseId"))
    if browse_id is None:
        return None
    page_type = _endpoint_page_type(endpoint)

    if _is_album_page(page_type) or (page_type is None and browse_id.startswith("MPREb_")):
        names = _names_only(subtitle)
        linked = [r for r in names if r.browse_id() is not None]
        if linked:
            artists = [ArtistRef(name=r.text, id=r.browse_id()) for r in linked]
        else:
            start_idx = 1 if names and _is_meta_token(names[0].text) else 0
            artists = [
                ArtistRef(name=r.text, id=None)
                for r in names[start_idx:]
                if not _is_meta_token(r.text) and not r.text.strip().isdigit()
            ]
        return (
            "album",
            {
                "browse_id": browse_id,
                "playlist_id": _str(_play_button_endpoint(renderer.get("thumbnailOverlay")).get("playlistId")),
                "title": title,
                "artists": [a.to_mochy_dict() for a in artists],
                "year": _parse_year(subtitle),
                "thumbnail": thumbnail,
                "explicit": explicit,
            },
        )

    if _is_artist_page(page_type) or (page_type is None and browse_id.startswith("UC")):
        return ("artist", ArtistRef(name=title_runs[-1].text, id=browse_id))

    if page_type == "MUSIC_PAGE_TYPE_PLAYLIST" or (page_type is None and browse_id.startswith("VL")):
        pl_id = browse_id[2:] if browse_id.startswith("VL") else browse_id
        return (
            "playlist",
            {
                "id": pl_id,
                "title": title,
                "author": subtitle[0].text if subtitle else None,
                "song_count_text": subtitle[-1].text if len(subtitle) > 2 else None,
                "thumbnail": thumbnail,
            },
        )

    return None


def _parse_queue_item(renderer: dict[str, Any]) -> SongItem | None:
    """Parse a `playlistPanelVideoRenderer` from `next` into a `SongItem`."""
    video_id = _str(renderer.get("videoId"))
    title_runs = _runs(renderer.get("title"))
    if video_id is None or not title_runs:
        return None

    byline_runs = _runs(renderer.get("longBylineText")) or _runs(renderer.get("shortBylineText"))
    byline = _split_by_separator(byline_runs)
    artists = (
        [
            ArtistRef(name=r.text, id=r.browse_id())
            for r in _names_only(byline[0])
            if parse_duration(r.text) is None
        ]
        if byline
        else []
    )
    album_run = byline[1][0] if len(byline) > 1 and byline[1] else None
    album = (
        AlbumRef(name=album_run.text, id=album_run.browse_id())
        if album_run is not None and album_run.browse_id() is not None
        else None
    )
    length_txt = _text(renderer.get("lengthText"))
    duration = parse_duration(length_txt) if length_txt else None
    thumbnail = _thumbnail_url(renderer.get("thumbnail")) or ""
    explicit = _has_explicit_badge(renderer.get("badges"))
    music_video_type = _endpoint_music_video_type(_dict(renderer.get("navigationEndpoint")))

    return SongItem(
        id=video_id,
        title=title_runs[0].text,
        artists=artists,
        album=album,
        duration=duration,
        thumbnail=thumbnail,
        explicit=explicit,
        music_video_type=music_video_type,
        source=None,
    )


def _extract_section_items(
    section: dict[str, Any],
    fallback_artist: ArtistRef | None = None,
) -> list[tuple[str, Any]]:
    """Extract parsed items from either `musicCarouselShelfRenderer` or `musicShelfRenderer`."""
    shelf = _dict(section.get("musicCarouselShelfRenderer")) or _dict(
        section.get("musicShelfRenderer")
    )
    if not shelf:
        return []
    parsed: list[tuple[str, Any]] = []
    for entry in _list(shelf.get("contents")):
        entry_d = _dict(entry)
        if "musicTwoRowItemRenderer" in entry_d:
            item = _parse_two_row_item(_dict(entry_d.get("musicTwoRowItemRenderer")))
        elif "musicResponsiveListItemRenderer" in entry_d:
            item = _parse_list_item(
                _dict(entry_d.get("musicResponsiveListItemRenderer")),
                fallback_artist=fallback_artist,
            )
        else:
            item = None
        if item is not None:
            parsed.append(item)
    return parsed


def _watch_next_tabs(response: dict[str, Any]) -> list[Any]:
    """Extract `watchNextTabbedResultsRenderer.tabs` from a `next` response."""
    return _list(
        _dict(
            _dict(
                _dict(
                    _dict(response.get("contents")).get(
                        "singleColumnMusicWatchNextResultsRenderer"
                    )
                ).get("tabbedRenderer")
            ).get("watchNextTabbedResultsRenderer")
        ).get("tabs")
    )


def _browse_section_contents(response: dict[str, Any]) -> list[Any]:
    """Extract `sectionListRenderer.contents` from single-column or direct browse payloads."""
    contents = _dict(response.get("contents"))
    direct = _list(_dict(contents.get("sectionListRenderer")).get("contents"))
    if direct:
        return direct
    tabs = _list(_dict(contents.get("singleColumnBrowseResultsRenderer")).get("tabs"))
    if not tabs:
        return []
    return _list(
        _dict(
            _dict(_dict(_dict(tabs[0]).get("tabRenderer")).get("content")).get(
                "sectionListRenderer"
            )
        ).get("contents")
    )


def _has_search_container(response: dict[str, Any]) -> bool:
    """Return True if a search response carries the expected `tabbedSearchResultsRenderer.tabs` container."""
    return bool(
        _list(_dict(_dict(response.get("contents")).get("tabbedSearchResultsRenderer")).get("tabs"))
    )


def _has_browse_section_container(response: dict[str, Any]) -> bool:
    """Return True if a browse response carries a non-empty `sectionListRenderer` container."""
    contents = _dict(response.get("contents"))
    if _dict(contents.get("sectionListRenderer")):
        return True
    tabs = _list(_dict(contents.get("singleColumnBrowseResultsRenderer")).get("tabs"))
    if tabs and _dict(
        _dict(_dict(_dict(tabs[0]).get("tabRenderer")).get("content")).get("sectionListRenderer")
    ):
        return True
    return False


def _first_search_shelf_items(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Navigate `tabbedSearchResultsRenderer` to the first `musicShelfRenderer` contents."""
    tabs = _list(
        _dict(_dict(response.get("contents")).get("tabbedSearchResultsRenderer")).get("tabs")
    )
    if not tabs:
        return []
    sec_contents = _list(
        _dict(
            _dict(_dict(_dict(tabs[0]).get("tabRenderer")).get("content")).get("sectionListRenderer")
        ).get("contents")
    )
    for entry in sec_contents:
        shelf = _dict(_dict(entry).get("musicShelfRenderer"))
        if shelf:
            return [
                _dict(item.get("musicResponsiveListItemRenderer"))
                for item in _list(shelf.get("contents"))
                if isinstance(item, dict) and "musicResponsiveListItemRenderer" in item
            ]
    return []


# ---------------------------------------------------------------------------
# InnerTubeClient
# ---------------------------------------------------------------------------


class InnerTubeClient:
    """Async unauthenticated YouTube Music WEB_REMIX InnerTube client."""

    def __init__(
        self,
        store: StateStore,
        http: httpx.AsyncClient | None = None,
        max_concurrency: int = 4,
        visitor_data: str | None = None,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._store = store
        self._owns_http = http is None
        self._http = (
            http
            if http is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(_DEFAULT_TIMEOUT_SECS))
        )
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._visitor_lock = asyncio.Lock()
        self._visitor_data: str | None = visitor_data
        self._visitor_attempted = visitor_data is not None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP client only if owned by this instance."""
        if self._owns_http and not self._http.is_closed:
            await self._http.aclose()

    async def ensure_visitor_data(self) -> str | None:
        """Fetch and cache `visitorData` from `/sw.js_data` once per client session."""
        if self._visitor_attempted:
            return self._visitor_data
        async with self._visitor_lock:
            if self._visitor_attempted:
                return self._visitor_data
            self._visitor_attempted = True
            self._visitor_data = await self._fetch_visitor_data()
            return self._visitor_data

    async def _fetch_visitor_data(self) -> str | None:
        try:
            resp = await self._http.get(
                YTM_SW_JS_DATA_URL,
                headers={"User-Agent": YTM_USER_AGENT},
            )
            if resp.status_code != 200:
                return None
            text = resp.text
            if text.startswith(")]}'"):
                text = text[4:].lstrip()
            if not text:
                return None
            data = json.loads(text)
            if (
                isinstance(data, list)
                and data
                and isinstance(data[0], list)
                and len(data[0]) > 2
                and isinstance(data[0][2], list)
            ):
                for val in data[0][2]:
                    if isinstance(val, str) and (val.startswith("Cgt") or val.startswith("Cgs")):
                        return val
        except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError):
            return None
        return None

    async def _post(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """Send an InnerTube `WEB_REMIX` POST request gated by `Semaphore(max_concurrency)`."""
        visitor = await self.ensure_visitor_data()
        url = f"{YTM_BASE_URL}/{endpoint}?prettyPrint=false"

        client_ctx: dict[str, Any] = {
            "clientName": YTM_CLIENT_NAME,
            "clientVersion": YTM_CLIENT_VERSION,
            "hl": "en",
            "gl": "US",
        }
        if visitor:
            client_ctx["visitorData"] = visitor

        payload = dict(body)
        payload["context"] = {"client": client_ctx}

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": YTM_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": YTM_ORIGIN,
            "X-Origin": YTM_ORIGIN,
            "Referer": f"{YTM_ORIGIN}/",
            "X-Goog-Api-Format-Version": "1",
            "X-YouTube-Client-Name": YTM_CLIENT_ID,
            "X-YouTube-Client-Version": YTM_CLIENT_VERSION,
        }
        if visitor:
            headers["X-Goog-Visitor-Id"] = visitor

        for attempt in range(_MAX_RETRIES + 1):
            should_retry = False
            try:
                async with self._semaphore:
                    resp = await self._http.post(url, json=payload, headers=headers)
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    should_retry = True
                elif resp.status_code >= 400:
                    return None
                else:
                    data = resp.json()
                    if not isinstance(data, dict):
                        return None
                    resp_visitor = _str(_dict(data.get("responseContext")).get("visitorData"))
                    if resp_visitor and self._visitor_data is None:
                        self._visitor_data = resp_visitor
                    return data
            except (httpx.RequestError, ValueError):
                should_retry = True

            if not should_retry or attempt >= _MAX_RETRIES:
                return None
            await asyncio.sleep(_RETRY_BASE_DELAY * (2**attempt))
        return None

    async def search_songs(
        self,
        query: str,
        limit: int = 10,
        *,
        is_genre: bool = False,
        ttl_secs: int | None = None,
    ) -> list[SongItem]:
        """Search YouTube Music Songs (30d TTL for exact queries, 3d TTL for genre queries)."""
        cleaned = query.strip()
        if not cleaned or limit <= 0:
            return []

        effective_ttl = (
            int(ttl_secs)
            if ttl_secs is not None
            else (_TTL_3D if is_genre else _TTL_30D)
        )
        kind_tag = "genre" if is_genre else "exact"
        cache_key = f"ytm:search_songs:{kind_tag}:{cleaned.lower()}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, list):
            return [SongItem.from_mochy_dict(d) for d in cached if isinstance(d, dict)][:limit]

        resp = await self._post(
            "search",
            {"query": cleaned, "params": PARAMS_SEARCH_SONGS},
        )
        if resp is None:
            return []

        songs: list[SongItem] = []
        for renderer in _first_search_shelf_items(resp):
            parsed = _parse_list_item(renderer)
            if parsed is not None and parsed[0] == "song":
                songs.append(parsed[1])

        if songs or _has_search_container(resp):
            self._store.set_cache(
                cache_key,
                [s.to_mochy_dict() for s in songs],
                effective_ttl,
                _now_ms(),
            )
        return songs[:limit]

    async def search_playlists(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Search YouTube Music community playlists (3d TTL cache)."""
        cleaned = query.strip()
        if not cleaned or limit <= 0:
            return []

        cache_key = f"ytm:search_playlists:{cleaned.lower()}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, list):
            return [item for item in cached if isinstance(item, dict)][:limit]

        resp = await self._post(
            "search",
            {"query": cleaned, "params": PARAMS_SEARCH_PLAYLISTS},
        )
        if resp is None:
            return []

        playlists: list[dict[str, Any]] = []
        for renderer in _first_search_shelf_items(resp):
            parsed = _parse_list_item(renderer)
            if parsed is not None and parsed[0] == "playlist":
                playlists.append(parsed[1])

        if playlists or _has_search_container(resp):
            self._store.set_cache(cache_key, playlists, _TTL_3D, _now_ms())
        return playlists[:limit]

    async def playlist_songs(self, playlist_id: str, limit: int = 30) -> list[SongItem]:
        """Fetch songs from a YouTube Music playlist browse page (3d TTL cache)."""
        cleaned = playlist_id.strip()
        if not cleaned or limit <= 0:
            return []
        plain_id = cleaned[2:] if cleaned.startswith("VL") else cleaned
        browse_id = f"VL{plain_id}"

        cache_key = f"ytm:playlist:{plain_id}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, list):
            return [SongItem.from_mochy_dict(d) for d in cached if isinstance(d, dict)][:limit]

        resp = await self._post("browse", {"browseId": browse_id})
        if resp is None:
            return []

        contents = _dict(resp.get("contents"))
        two_col_sec = _dict(
            _dict(_dict(contents.get("twoColumnBrowseResultsRenderer")).get("secondaryContents"))
            .get("sectionListRenderer")
        )
        sec_contents = _list(two_col_sec.get("contents"))
        has_container = bool(two_col_sec)
        if not sec_contents:
            tabs = _list(_dict(contents.get("singleColumnBrowseResultsRenderer")).get("tabs"))
            if tabs:
                single_sec = _dict(
                    _dict(
                        _dict(_dict(tabs[0]).get("tabRenderer")).get("content")
                    ).get("sectionListRenderer")
                )
                sec_contents = _list(single_sec.get("contents"))
                has_container = has_container or bool(single_sec)

        songs: list[SongItem] = []
        for entry in sec_contents:
            entry_d = _dict(entry)
            shelf = _dict(entry_d.get("musicPlaylistShelfRenderer")) or _dict(
                entry_d.get("musicShelfRenderer")
            )
            if not shelf:
                continue
            for item in _list(shelf.get("contents")):
                r = _dict(_dict(item).get("musicResponsiveListItemRenderer"))
                if not r:
                    continue
                parsed = _parse_list_item(r)
                if parsed is not None and parsed[0] == "song":
                    songs.append(parsed[1])

        if songs or has_container:
            self._store.set_cache(
                cache_key,
                [s.to_mochy_dict() for s in songs],
                _TTL_3D,
                _now_ms(),
            )
        return songs[:limit]

    async def watch_next(self, video_id: str) -> tuple[list[SongItem], str | None]:
        """Fetch watch-next radio queue (`RDAMVM`) and `related` browseId (3d TTL cache)."""
        vid = video_id.strip()
        if not vid:
            return ([], None)

        cache_key = f"ytm:next:{vid}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, dict):
            songs = [
                SongItem.from_mochy_dict(d)
                for d in _list(cached.get("songs"))
                if isinstance(d, dict)
            ]
            rel_id = _str(cached.get("related_browse_id"))
            return (songs, rel_id)

        resp = await self._post(
            "next",
            {
                "videoId": vid,
                "playlistId": f"RDAMVM{vid}",
                "enablePersistentPlaylistPanel": True,
                "isAudioOnly": True,
            },
        )
        if resp is None:
            return ([], None)

        tabs = _watch_next_tabs(resp)

        radio_songs, automix_ep = self._extract_queue_panel(resp, tabs)
        related_browse_id = self._extract_related_browse_id(tabs)

        # If initial watch_next only returned the seed + an automix entry, follow automix once
        if len(radio_songs) <= 1 and automix_ep is not None:
            mix_body: dict[str, Any] = {
                "enablePersistentPlaylistPanel": True,
                "isAudioOnly": True,
                "playlistId": automix_ep["playlistId"],
            }
            if automix_ep.get("params"):
                mix_body["params"] = automix_ep["params"]
            mix_resp = await self._post("next", mix_body)
            if mix_resp is not None:
                mix_songs, _ = self._extract_queue_panel(mix_resp, _watch_next_tabs(mix_resp))
                known = {s.id for s in radio_songs}
                radio_songs.extend(s for s in mix_songs if s.id not in known)

        has_container = (
            bool(tabs)
            or bool(_dict(_dict(resp.get("continuationContents")).get("playlistPanelContinuation")))
            or bool(radio_songs)
            or related_browse_id is not None
        )
        if has_container:
            self._store.set_cache(
                cache_key,
                {
                    "songs": [s.to_mochy_dict() for s in radio_songs],
                    "related_browse_id": related_browse_id,
                },
                _TTL_3D,
                _now_ms(),
            )
        return (radio_songs, related_browse_id)

    def _extract_queue_panel(
        self, resp: dict[str, Any], tabs: list[Any]
    ) -> tuple[list[SongItem], dict[str, str] | None]:
        panel = _dict(
            _dict(resp.get("continuationContents")).get("playlistPanelContinuation")
        )
        if not panel and tabs:
            panel = _dict(
                _dict(
                    _dict(
                        _dict(_dict(_dict(tabs[0]).get("tabRenderer")).get("content")).get(
                            "musicQueueRenderer"
                        )
                    ).get("content")
                ).get("playlistPanelRenderer")
            )

        panel_contents = _list(panel.get("contents"))
        songs: list[SongItem] = []
        for entry in panel_contents:
            entry_d = _dict(entry)
            if "playlistPanelVideoRenderer" in entry_d:
                renderer = _dict(entry_d.get("playlistPanelVideoRenderer"))
            else:
                renderer = _dict(
                    _dict(
                        _dict(entry_d.get("playlistPanelVideoWrapperRenderer")).get("primaryRenderer")
                    ).get("playlistPanelVideoRenderer")
                )
            if renderer:
                song = _parse_queue_item(renderer)
                if song is not None:
                    songs.append(song)

        automix_ep: dict[str, str] | None = None
        if panel_contents:
            last_entry = _dict(panel_contents[-1])
            ep = _dict(
                _dict(
                    _dict(
                        _dict(_dict(last_entry.get("automixPreviewVideoRenderer")).get("content"))
                        .get("automixPlaylistVideoRenderer")
                    ).get("navigationEndpoint")
                ).get("watchPlaylistEndpoint")
            )
            pid = _str(ep.get("playlistId"))
            if pid:
                automix_ep = {"playlistId": pid}
                params = _str(ep.get("params"))
                if params:
                    automix_ep["params"] = params

        return (songs, automix_ep)

    def _extract_related_browse_id(self, tabs: list[Any]) -> str | None:
        if len(tabs) > 2:
            bid = _str(
                _dict(
                    _dict(_dict(_dict(tabs[2]).get("tabRenderer")).get("endpoint")).get(
                        "browseEndpoint"
                    )
                ).get("browseId")
            )
            if bid:
                return bid
        for tab in tabs:
            tr = _dict(_dict(tab).get("tabRenderer"))
            title = str(tr.get("title") or "").strip().lower()
            bid = _str(_dict(_dict(tr.get("endpoint")).get("browseEndpoint")).get("browseId"))
            if bid and (title == "related" or bid.startswith("MPTRt_")):
                return bid
        return None

    async def related_songs(self, related_browse_id: str) -> list[SongItem]:
        """Fetch songs from a song's `related` browse page (3d TTL cache)."""
        bid = related_browse_id.strip()
        if not bid:
            return []

        cache_key = f"ytm:related:{bid}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, list):
            return [SongItem.from_mochy_dict(d) for d in cached if isinstance(d, dict)]

        resp = await self._post("browse", {"browseId": bid})
        if resp is None:
            return []

        sec_contents = _browse_section_contents(resp)

        songs: list[SongItem] = []
        seen_ids: set[str] = set()
        for sec in sec_contents:
            for kind, value in _extract_section_items(_dict(sec)):
                if kind == "song" and value.id not in seen_ids:
                    seen_ids.add(value.id)
                    songs.append(value)

        if songs or _has_browse_section_container(resp):
            self._store.set_cache(
                cache_key,
                [s.to_mochy_dict() for s in songs],
                _TTL_3D,
                _now_ms(),
            )
        return songs

    async def artist_page(self, channel_id: str) -> dict[str, Any]:
        """Fetch artist name, top songs, albums/singles, and similar artists (7d TTL cache)."""
        empty: dict[str, Any] = {
            "name": "",
            "songs": [],
            "albums": [],
            "similar_artists": [],
        }
        cid = channel_id.strip()
        if not cid:
            return empty

        cache_key = f"ytm:artist:{cid}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, dict):
            return {
                "name": str(cached.get("name") or ""),
                "songs": [
                    SongItem.from_mochy_dict(d)
                    for d in _list(cached.get("songs"))
                    if isinstance(d, dict)
                ],
                "albums": [a for a in _list(cached.get("albums")) if isinstance(a, dict)],
                "similar_artists": [
                    ArtistRef.from_mochy_dict(a)
                    for a in _list(cached.get("similar_artists"))
                    if isinstance(a, dict)
                ],
            }

        resp = await self._post("browse", {"browseId": cid})
        if resp is None:
            return empty

        header_root = _dict(resp.get("header"))
        header = (
            _dict(header_root.get("musicImmersiveHeaderRenderer"))
            or _dict(header_root.get("musicVisualHeaderRenderer"))
            or _dict(header_root.get("musicHeaderRenderer"))
        )
        name = _text(header.get("title")) or ""

        sec_contents = _browse_section_contents(resp)

        songs: list[SongItem] = []
        albums: list[dict[str, Any]] = []
        similar_artists: list[ArtistRef] = []
        seen_songs: set[str] = set()
        seen_albums: set[str] = set()
        seen_artists: set[str] = set()

        fallback_artist = ArtistRef(name=name, id=cid) if name else None
        for sec in sec_contents:
            for kind, value in _extract_section_items(
                _dict(sec), fallback_artist=fallback_artist
            ):
                if kind == "song":
                    if value.id not in seen_songs:
                        seen_songs.add(value.id)
                        songs.append(value)
                elif kind == "album":
                    bid = str(value.get("browse_id") or "")
                    if bid and bid not in seen_albums:
                        seen_albums.add(bid)
                        albums.append(value)
                elif kind == "artist":
                    aid = value.id or value.name
                    if aid and aid not in seen_artists and value.id != cid:
                        seen_artists.add(aid)
                        similar_artists.append(value)

        result: dict[str, Any] = {
            "name": name,
            "songs": songs,
            "albums": albums,
            "similar_artists": similar_artists,
        }
        if name or songs or albums or similar_artists:
            self._store.set_cache(
                cache_key,
                {
                    "name": name,
                    "songs": [s.to_mochy_dict() for s in songs],
                    "albums": albums,
                    "similar_artists": [a.to_mochy_dict() for a in similar_artists],
                },
                _TTL_7D,
                _now_ms(),
            )
        return result
