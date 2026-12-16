"""Async iTunes Search API client with rate limiting, retries, and SQLite caching."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Literal, Self

import httpx

from mochy_discover.db import StateStore

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
_DAY_SECS = 86_400
_TTL_3D = 3 * _DAY_SECS
_TTL_14D = 14 * _DAY_SECS
_MAX_RETRIES = 2
_DEFAULT_TIMEOUT_SECS = 15.0


def _now_ms() -> int:
    """Return current Unix epoch timestamp in milliseconds."""
    return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class ITunesSearchResult:
    """Outcome of an iTunes Search API song lookup."""

    status: Literal["hit", "miss", "error"]
    results: list[dict[str, Any]]
    country: str


class ITunesClient:
    """Async client for the public iTunes Search API with SQLite caching."""

    def __init__(
        self,
        store: StateStore,
        http: httpx.AsyncClient | None = None,
        rps: float = 0.30,
        retry_base_delay: float = 1.0,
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

    async def search_songs(
        self,
        term: str,
        *,
        country: str = "VN",
        limit: int = 5,
        cache_only: bool = False,
    ) -> ITunesSearchResult:
        """Search iTunes songs by term with rate limiting and SQLite caching."""
        clean_term = " ".join(term.strip().split())
        ctry = (country or "VN").strip().upper() or "VN"
        lim = max(1, int(limit))
        if not clean_term:
            return ITunesSearchResult(status="miss", results=[], country=ctry)

        cache_key = f"itunes:search:{ctry}:{clean_term.lower()}:{lim}"
        cached = self._store.get_cache(cache_key, _now_ms())
        if isinstance(cached, dict) and isinstance(cached.get("results"), list):
            items = [item for item in cached["results"] if isinstance(item, dict)]
            return ITunesSearchResult(
                status="hit" if items else "miss",
                results=items,
                country=ctry,
            )

        if cache_only:
            return ITunesSearchResult(status="error", results=[], country=ctry)

        params = {
            "term": clean_term,
            "media": "music",
            "entity": "song",
            "country": ctry,
            "limit": lim,
        }
        for attempt in range(_MAX_RETRIES + 1):
            await self._acquire_rate_slot()
            should_retry = False
            try:
                resp = await self._http.get(ITUNES_SEARCH_URL, params=params)
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    should_retry = True
                elif resp.status_code >= 400 or resp.status_code != 200:
                    return ITunesSearchResult(status="error", results=[], country=ctry)
                else:
                    payload = resp.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                        return ITunesSearchResult(status="error", results=[], country=ctry)
                    items = [item for item in payload["results"] if isinstance(item, dict)]
                    if items:
                        self._store.set_cache(
                            cache_key, {"results": items}, _TTL_14D, _now_ms()
                        )
                        return ITunesSearchResult(status="hit", results=items, country=ctry)
                    self._store.set_cache(cache_key, {"results": []}, _TTL_3D, _now_ms())
                    return ITunesSearchResult(status="miss", results=[], country=ctry)
            except (httpx.RequestError, ValueError):
                should_retry = True

            if not should_retry or attempt >= _MAX_RETRIES:
                return ITunesSearchResult(status="error", results=[], country=ctry)
            await asyncio.sleep(self._retry_base_delay * (2**attempt))

        return ITunesSearchResult(status="error", results=[], country=ctry)
