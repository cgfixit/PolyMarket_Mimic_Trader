"""Demotion keeps a wallet out of new paper copies across a tracker refresh.

Guards issue #179 finding 4 and DD-09. `_demoted_traders` used to drop Kelly
priors only, so a later refresh put the wallet back on the monitor and a
flat-size BUY opened again. Demotion lasts for this process. Open lots can
still close. There is no reinstatement.
"""

from __future__ import annotations

import inspect
import time
from unittest.mock import AsyncMock

import pytest

from polymarket_copier.api.clob_client import ClobClient
from polymarket_copier.config import AppConfig
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.monitor import TradeEvent, TradeMonitor, TradeType
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import RiskConfig, RiskManager
from polymarket_copier.main import run_bot
from polymarket_copier.models.types import Market


@pytest.fixture
def config() -> AppConfig:
    return AppConfig(mode="paper", bankroll=10_000)


@pytest.fixture
async def portfolio(tmp_path):
    pm = PortfolioManager(db_path=str(tmp_path / "demotion.db"))
    await pm.init()
    yield pm
    await pm.close()


@pytest.fixture
def gamma():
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
    g.get_market_fee_rate = AsyncMock(return_value=None)
    return g


@pytest.fixture
def copier(config, portfolio, gamma):
    risk = RiskManager(config=RiskConfig(), bankroll=config.bankroll)
    return CopyTrader(risk, portfolio, ClobClient(config), gamma, config)


def buy_event(*, wallet: str, market: str = "mkt-a", token: str = "tok-a", event_id: str = "buy-1") -> TradeEvent:
    return TradeEvent(
        event_id=event_id,
        wallet_address=wallet,
        market_id=market,
        token_id=token,
        outcome_label="Yes",
        trade_type=TradeType.BUY,
        price=0.50,
        size_usdc=100.0,
        timestamp=time.time(),
        transaction_hash="0xhash",
    )


def sell_event(*, wallet: str, token: str = "tok-a") -> TradeEvent:
    return TradeEvent(
        event_id="sell-1",
        wallet_address=wallet,
        market_id="mkt-a",
        token_id=token,
        outcome_label="Yes",
        trade_type=TradeType.SELL,
        price=0.65,
        size_usdc=100.0,
        timestamp=time.time(),
        transaction_hash="0xsell",
    )


class TestDemotedWalletStaysOut:
    """A demoted wallet cannot open another paper copy. An open lot can still close."""

    async def test_flat_buy_is_skipped_and_another_wallet_still_opens(self, copier):
        copier._demoted_traders.add("0xabcd")

        await copier.handle_trade_event(buy_event(wallet="0xABCD"))
        assert await copier.portfolio.position_count() == 0

        await copier.handle_trade_event(buy_event(wallet="0xkeep", market="mkt-b", token="tok-b", event_id="buy-2"))
        assert await copier.portfolio.position_count() == 1

    async def test_kelly_buy_is_skipped(self, copier):
        copier.config.copy_trading.kelly_enabled = True
        copier._demoted_traders.add("0xabcd")

        await copier.handle_trade_event(buy_event(wallet="0xAbCd"))
        assert await copier.portfolio.position_count() == 0

    async def test_source_sell_still_closes_then_a_new_buy_does_not_reopen(self, copier):
        copier.config.copy_trading.mirror_source_exits = True
        await copier.handle_trade_event(buy_event(wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 1

        copier._demoted_traders.add("0xwhale")
        await copier.handle_trade_event(sell_event(wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 0

        await copier.handle_trade_event(buy_event(wallet="0xwhale", event_id="buy-again"))
        assert await copier.portfolio.position_count() == 0

    async def test_take_profit_still_closes_an_open_lot(self, copier):
        await copier.handle_trade_event(buy_event(wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 1

        copier._demoted_traders.add("0xwhale")
        copier.gamma.get_market_price = AsyncMock(return_value=0.80)
        await copier.check_all_exits()
        assert await copier.portfolio.position_count() == 0

    async def test_second_refresh_list_still_omits_the_demoted_wallet(self, copier):
        copier._demoted_traders.add("0xabcd")
        monitor = TradeMonitor(["0xabcd", "0xkeep"], on_trade=AsyncMock(), prime_on_start=False)
        refreshed = ["0xABCD", "0xkeep"]

        for _ in range(2):
            await monitor.set_wallets([addr for addr in refreshed if not copier.is_demoted(addr)])

        assert monitor._wallets == ["0xkeep"]

    def test_rebalance_filters_refresh_and_removal_with_is_demoted(self):
        source = inspect.getsource(run_bot)
        assert source.count("is_demoted(") >= 2
