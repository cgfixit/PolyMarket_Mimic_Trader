"""Client for the Polymarket Data API (no authentication required)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from typing import Any, Optional

import aiohttp
from aiolimiter import AsyncLimiter

logger = logging.getLogger("polymarket_copier")

DATA_API_BASE = "https://data-api.polymarket.com"

# Reuse keep-alive connections across the steady stream of leaderboard/activity
# polls instead of re-handshaking TLS on every request.
_CONN_LIMIT = 20
_KEEPALIVE_TIMEOUT = 30


class DataAPIError(RuntimeError):
    """The venue did not supply a usable page."""


async def _read_rows(session, base_url, path, params, limit, limiter=None) -> list[dict]:
    params = {**params, "limit": min(limit, 1000)}
    rows: list[dict] = []
    cursors: set[str] = set()
    remaining = limit
    while remaining > 0:
        async with limiter if limiter is not None else nullcontext():
            async with session.get(base_url + path, params=dict(params)) as response:
                if response.status != 200:
                    raise DataAPIError(f"{path} returned HTTP {response.status}")
                page = await response.json()
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise DataAPIError(f"Invalid {path} data envelope")
        batch = page["data"][:remaining]
        remaining -= len(batch)
        rows.extend(row for row in batch if isinstance(row, dict))
        paging = page.get("pagination")
        if not isinstance(paging, dict) or "next_cursor" not in paging:
            raise DataAPIError(f"Invalid {path} pagination")
        cursor = paging["next_cursor"]
        if cursor is None or remaining == 0:
            break
        if not isinstance(cursor, str) or not cursor or cursor in cursors or not batch:
            raise DataAPIError(f"Invalid {path} continuation")
        cursors.add(cursor)
        params["cursor"] = cursor
    return rows


async def leaderboard_rows(session, base_url, window, limit, limiter=None) -> list[dict]:
    params = {"time_period": window.lower(), "category": "overall", "sort_by": "PNL"}
    return await _read_rows(session, base_url, "/v2/leaderboard", params, limit, limiter)


async def wallet_rows(session, base_url, wallet, limit, activity_types, limiter=None) -> list[dict]:
    params = {"user": wallet, "type": activity_types, "sort_direction": "DESC"}
    rows = await _read_rows(session, base_url, "/v2/activity", params, limit, limiter)
    # An account query can include linked wallets; the caller tracks one wallet.
    return [row for row in rows if str(row.get("proxy_wallet", "")).lower() == wallet.lower()]


class DataClient:
    """Wraps the Polymarket Data API for leaderboard, trades, and activity data."""

    def __init__(self, base_url: str = DATA_API_BASE, session: Optional[aiohttp.ClientSession] = None):
        self.base_url = base_url.rstrip("/")
        self._external_session = session is not None
        self._session = session
        self._limiter = AsyncLimiter(30, 60)  # 30 requests per 60 seconds
        # Guards lazy session creation against concurrent first-callers (see
        # GammaClient for the orphaned-session race this prevents).
        self._session_lock = asyncio.Lock()

    async def _get_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session, lazily creating it under a lock to avoid orphaned sessions."""
        # Fast path: an open session already exists, no lock needed.
        if self._session is not None and not self._session.closed:
            return self._session
        async with self._session_lock:
            # Re-check inside the lock — a racing caller may have just built it.
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=10),
                    connector=aiohttp.TCPConnector(limit=_CONN_LIMIT, keepalive_timeout=_KEEPALIVE_TIMEOUT),
                )
                self._external_session = False
        return self._session

    async def close(self) -> None:
        """Close the aiohttp session unless it was supplied externally by the caller."""
        if self._session and not self._external_session:
            await self._session.close()

    async def get_leaderboard(self, limit: int = 50) -> list[dict[str, Any]]:
        return await leaderboard_rows(await self._get_session(), self.base_url, "all", limit, self._limiter)

    async def get_wallet_activity(self, address: str, limit: int = 100) -> list[dict[str, Any]]:
        return await wallet_rows(await self._get_session(), self.base_url, address, limit, "TRADE", self._limiter)
