"""Async Deezer Public API client with rate limiting, quota backoff, and SQLite caching."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Self

import httpx

from mochy_discover.db import StateStore

DEEZER_BASE_URL = "https://api.deezer.com"
_DAY_SECS = 86_400
_TTL_3D = 3 * _DAY_SECS
_TTL_14D = 14 * _DAY_SECS
_TTL_30D = 30 * _DAY_SECS
_MAX_RETRIES = 2
_DEFAULT_TIMEOUT_SECS = 15.0
_QUOTA_ERROR_CODE = 4


def _now_ms() -> int:
    """Return current Unix epoch timestamp in milliseconds."""
    return int(time.time() * 1000)


class DeezerClient:
    """Async client for unauthenticated Deezer Public API endpoints."""

    def __init__(
        self,
        store: StateStore,
        http: httpx.AsyncClient | None = None,
        rps: float = 4.0,
        retry_base_delay: float = 0.5,
    ) -> None:
        if rps <= 0:
            raise ValueError("rps must be positive")
        if retry_base_delay < 0:
            raise ValueError("retry_base_delay must be non-negative")
        self._store = store
        self._owns_http = http is None
        self._http = (
            http
            if http is not None
            else httpx.AsyncClient(timeout=httpx.Timeout(_DEFAULT_TIMEOUT_SECS))
        )
        self._rps = float(rps)
        self._retry_base_delay = float(retry_base_delay)
        self._rate_lock = asyncio.Lock()
        self._next_allowed_at = 0.0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP client only if owned by this instance."""
        if self._owns_http and not self._http.is_closed:
            await self._http.aclose()

    async def _acquire_rate_slot(self) -> None:
        """Reserve the next evenly spaced request slot according to configured RPS."""
        interval = 1.0 / self._rps
        async with self._rate_lock:
            now = time.monotonic()
            if now < self._next_allowed_at:
                wait = self._next_allowed_at - now
                self._next_allowed_at = self._next_allowed_at + interval
            else:
                wait = 0.0
                self._next_allowed_at = now + interval
        if wait > 0:
            await asyncio.sleep(wait)

    async def _get_json(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Perform a GET request with rate limiting and exponential-backoff retries."""
        url = f"{DEEZER_BASE_URL}{path}"
        for attempt in range(_MAX_RETRIES + 1):
            await self._acquire_rate_slot()
            should_retry = False
            try:
                resp = await self._http.get(url, params=params)
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    should_retry = True
                elif resp.status_code >= 400:
                    return None
                else:
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        return None
                    err = payload.get("error")
                    if isinstance(err, dict):
                        if err.get("code") == _QUOTA_ERROR_CODE:
                            should_retry = True
                        else:
                            return None
                    else:
                        return payload
            except (httpx.RequestError, ValueError):
                should_retry = True

            if not should_retry or attempt >= _MAX_RETRIES:
                return None
            await asyncio.sleep(self._retry_base_delay * (2**attempt))
        return None

    async def _cached_list(
        self,
        cache_key: str,
        path: str,
        params: dict[str, Any],
        ttl_secs: int,
    ) -> list[dict[str, Any]]:
        """Fetch a Deezer `{"data": [...]}` collection endpoint with SQLite caching."""
        now_ms = _now_ms()
        cached = self._store.get_cache(cache_key, now_ms)
        if isinstance(cached, list):
            return [item for item in cached if isinstance(item, dict)]

        payload = await self._get_json(path, params=params)
        if payload is None:
            return []
        data = payload.get("data")
        if not isinstance(data, list):
            return []
        items = [item for item in data if isinstance(item, dict)]
        self._store.set_cache(cache_key, items, ttl_secs, _now_ms())
        return items

    async def _cached_dict(
        self, cache_key: str, path: str, ttl_secs: int
    ) -> dict[str, Any] | None:
        """Fetch a single Deezer resource object endpoint with SQLite caching."""
        now_ms = _now_ms()
        cached = self._store.get_cache(cache_key, now_ms)
        if isinstance(cached, dict):
            return cached

        payload = await self._get_json(path)
        if payload is None or not payload:
            return None
        self._store.set_cache(cache_key, payload, ttl_secs, _now_ms())
        return payload

    async def search_artist(self, name: str) -> dict[str, Any] | None:
        """Search Deezer for an artist by name (14d TTL cache)."""
        cleaned = name.strip()
        if not cleaned:
            return None

        target = cleaned.lower()
        cache_key = f"deezer:search_artist:{target}"
        now_ms = _now_ms()
        cached = self._store.get_cache(cache_key, now_ms)
        if isinstance(cached, dict):
            return None if cached.get("_miss") else cached

        payload = await self._get_json("/search/artist", params={"q": cleaned, "limit": 5})
        if payload is None:
            return None
        data = payload.get("data")
        if not isinstance(data, list):
            return None

        candidates = [item for item in data if isinstance(item, dict)]
        if not candidates:
            self._store.set_cache(cache_key, {"_miss": True}, _TTL_14D, _now_ms())
            return None

        best = next(
            (
                item
                for item in candidates
                if str(item.get("name") or "").strip().lower() == target
            ),
            candidates[0],
        )
        self._store.set_cache(cache_key, best, _TTL_14D, _now_ms())
        return best

    async def artist_related(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
        """Fetch related artists for a Deezer artist ID (14d TTL cache)."""
        aid = int(artist_id)
        lim = max(1, int(limit))
        return await self._cached_list(
            f"deezer:artist_related:{aid}:{lim}",
            f"/artist/{aid}/related",
            {"limit": lim},
            _TTL_14D,
        )

    async def artist_radio(self, artist_id: int, limit: int = 25) -> list[dict[str, Any]]:
        """Fetch radio tracks for a Deezer artist ID (3d TTL cache)."""
        aid = int(artist_id)
        lim = max(1, int(limit))
        return await self._cached_list(
            f"deezer:artist_radio:{aid}:{lim}",
            f"/artist/{aid}/radio",
            {"limit": lim},
            _TTL_3D,
        )

    async def artist_top(self, artist_id: int, limit: int = 15) -> list[dict[str, Any]]:
        """Fetch top tracks for a Deezer artist ID (14d TTL cache)."""
        aid = int(artist_id)
        lim = max(1, int(limit))
        return await self._cached_list(
            f"deezer:artist_top:{aid}:{lim}",
            f"/artist/{aid}/top",
            {"limit": lim},
            _TTL_14D,
        )

    async def artist_albums(self, artist_id: int, limit: int = 10) -> list[dict[str, Any]]:
        """Fetch albums/singles for a Deezer artist ID (3d TTL cache)."""
        aid = int(artist_id)
        lim = max(1, int(limit))
        return await self._cached_list(
            f"deezer:artist_albums:{aid}:{lim}",
            f"/artist/{aid}/albums",
            {"limit": lim},
            _TTL_3D,
        )

    async def album_details(self, album_id: int) -> dict[str, Any] | None:
        """Fetch album metadata including genre_id, genres, release_date, and tracks (30d TTL)."""
        aid = int(album_id)
        return await self._cached_dict(
            f"deezer:album:{aid}",
            f"/album/{aid}",
            _TTL_30D,
        )

    async def track_details(self, track_id: int) -> dict[str, Any] | None:
        """Fetch track metadata including bpm, rank, release_date, duration, explicit_lyrics (30d TTL)."""
        tid = int(track_id)
        return await self._cached_dict(
            f"deezer:track:{tid}",
            f"/track/{tid}",
            _TTL_30D,
        )

    async def search_tracks(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Search Deezer for tracks matching a query string (14d TTL cache)."""
        cleaned = " ".join(query.strip().split())
        if not cleaned:
            return []
        lim = max(1, int(limit))
        return await self._cached_list(
            f"deezer:search_track:{cleaned.lower()}:{lim}",
            "/search/track",
            {"q": cleaned, "limit": lim},
            _TTL_14D,
        )

    async def artist_details(self, artist_id: int) -> dict[str, Any] | None:
        """Fetch artist metadata including nb_fan and nb_album (14d TTL cache)."""
        aid = int(artist_id)
        return await self._cached_dict(
            f"deezer:artist:{aid}",
            f"/artist/{aid}",
            _TTL_14D,
        )
