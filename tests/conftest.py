"""Shared test fixtures for the Polymarket copy trading bot v2."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from polymarket_copier.api.clob_client import ClobClient
from polymarket_copier.config import AppConfig
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.monitor import TradeMonitor
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import RiskConfig, RiskManager
from polymarket_copier.models.types import Market

# One BUY both the integration and chaos monitor paths poll. The timestamp is
# historical, so paper_flow_config turns the staleness gate off.
PAPER_BUY_ACTIVITY = [
    {
        "id": "trade-1",
        "type": "trade",
        "side": "BUY",
        "market": "mkt-a",
        "asset": "tok-a",
        "price": "0.50",
        "size": "100",
        "timestamp": 1_700_000_000,
    }
]


@pytest.fixture
def eastern_host(monkeypatch):
    """Force US Eastern so a naive timestamp read as host-local fails the assertion."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset() is unavailable on this platform")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def paper_flow_config() -> AppConfig:
    cfg = AppConfig(mode="paper", bankroll=10_000)
    cfg.copy_trading.max_trade_age_seconds = 0
    return cfg


@pytest.fixture
async def paper_flow_portfolio(tmp_path):
    pm = PortfolioManager(db_path=str(tmp_path / "paper_flow.db"))
    await pm.init()
    yield pm
    await pm.close()


@pytest.fixture
def paper_flow_gamma():
    g = AsyncMock()
    g.get_market = AsyncMock(
        return_value=Market(
            condition_id="mkt-a",
            question="Q?",
            volume_24h=50_000,
            active=True,
            resolve_time=None,
        )
    )
    g.get_market_price = AsyncMock(return_value=0.50)
    return g


@pytest.fixture
def paper_wired(paper_flow_config, paper_flow_portfolio, paper_flow_gamma):
    """Monitor to copier graph. The wallet is uppercase so construction must lowercase it."""
    risk = RiskManager(config=RiskConfig(), bankroll=paper_flow_config.bankroll)
    clob = ClobClient(paper_flow_config)
    copier = CopyTrader(risk, paper_flow_portfolio, clob, paper_flow_gamma, paper_flow_config)
    monitor = TradeMonitor(
        tracked_wallets=["0xWHALE"],
        on_trade=copier.handle_trade_event,
        on_price=copier.handle_price_tick,
        prime_on_start=False,
    )
    copier.monitor = monitor
    return monitor, copier


@pytest.fixture
def sample_activity() -> list[dict]:
    """A round-trip BUY then SELL on the same market/token (a winning trade)."""
    return [
        {
            "id": "t1",
            "type": "trade",
            "side": "BUY",
            "market": "mkt-a",
            "asset": "tok-a",
            "price": "0.50",
            "size": "100",
            "timestamp": 1_700_000_000,
        },
        {
            "id": "t2",
            "type": "trade",
            "side": "SELL",
            "market": "mkt-a",
            "asset": "tok-a",
            "price": "0.65",
            "size": "65",
            "timestamp": 1_700_001_000,
        },
    ]


class FakeResp:
    """aiohttp response stand-in for ``async with session.get(...) as resp``.

    ``enter_exc`` is raised on entering the context, mimicking a request that
    fails after ``get()`` returns (connection error, timeout).
    """

    def __init__(self, data=None, *, status=200, reason="OK", enter_exc: Exception | None = None):
        self._data = data
        self.status = status
        self.reason = reason
        self._enter_exc = enter_exc

    async def __aenter__(self):
        if self._enter_exc:
            raise self._enter_exc
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    async def json(self):
        return self._data


class FakeSession:
    """Minimal aiohttp.ClientSession stand-in: every ``get()`` returns the same canned response.

    Shared by the API, monitor, chaos, integration and main tests (Ponytail audit P2).
    ``get_exc`` raises from ``get()`` itself; ``enter_exc`` raises on entering the
    response context. Requested URLs are recorded in ``urls``.
    """

    def __init__(
        self,
        data=None,
        *,
        status=200,
        reason="OK",
        get_exc: Exception | None = None,
        enter_exc: Exception | None = None,
    ):
        self._data = data
        self._status = status
        self._reason = reason
        self._get_exc = get_exc
        self._enter_exc = enter_exc
        self.urls: list[str] = []

    def get(self, url, params=None):
        self.urls.append(url)
        if self._get_exc:
            raise self._get_exc
        return FakeResp(self._data, status=self._status, reason=self._reason, enter_exc=self._enter_exc)


def activity_page(rows, wallet):
    """Put synthetic trade rows on the wire as one wallet's v2 activity page."""
    return {
        "data": [{"proxy_wallet": wallet, **r} if isinstance(r, dict) else r for r in rows],
        "pagination": {"next_cursor": None},
    }


class ActivitySession(FakeSession):
    def get(self, url, params=None):
        response = super().get(url, params)
        if isinstance(response._data, list):
            response._data = activity_page(response._data, params["user"])
        return response
