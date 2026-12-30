"""Demotion keeps a wallet out of new paper copies across a tracker refresh.

Guards issue #179 finding 4 and DD-09. `_demoted_traders` used to drop Kelly
priors only, so a later refresh put the wallet back on the monitor and a
flat-size BUY opened again. Startup recomputes the set from closed-copy win
rates. A recovered Wilson bound reinstates the wallet. Open lots can still
close through RiskManager exits.
"""

from __future__ import annotations

import inspect
import logging
import time
from unittest.mock import AsyncMock

import pytest

from polymarket_copier.api.clob_client import ClobClient
from polymarket_copier.config import AppConfig
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.monitor import TradeEvent, TradeMonitor, TradeType
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import ExitReason, RiskConfig, RiskManager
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
        assert "check_trader_demotion()" in source
        startup = source.split("monitor = TradeMonitor", 1)[0]
        assert "await copier.check_trader_demotion()" in startup


async def _seed_closed_copies(portfolio, risk, wallet: str, n: int, exit_price: float, prefix: str) -> None:
    reason = ExitReason.TAKE_PROFIT if exit_price > 0.50 else ExitReason.STOP_LOSS
    for i in range(n):
        pos = await risk.build_position(
            position_id=f"{prefix}-{i}",
            market_id=f"{prefix}-m{i}",
            token_id=f"{prefix}-t{i}",
            trader_address=wallet,
            entry_price=0.50,
            size_shares=10.0,
        )
        await portfolio.open_position(pos, mode="paper")
        await portfolio.close_position(pos.position_id, exit_price, reason)


class TestWilsonDemotionAndReinstatement:
    """Closed-copy Wilson bounds drive demotion, startup recompute, and reinstatement."""

    @pytest.fixture
    def risk(self):
        return RiskManager(config=RiskConfig(max_trader_allocation=1.0, max_total_exposure_pct=1.0), bankroll=10_000)

    async def test_ten_losses_demote_and_nine_losses_do_not(self, copier, portfolio, risk):
        await _seed_closed_copies(portfolio, risk, "0xsmall", 9, 0.40, "small")
        await _seed_closed_copies(portfolio, risk, "0xweak", 10, 0.40, "weak")
        copier.update_tracker_win_rates({"0xsmall": 0.4, "0xweak": 0.4, "0xkeep": 0.7})

        demoted = await copier.check_trader_demotion()

        assert demoted == ["0xweak"]
        assert copier.is_demoted("0xWEAK")
        assert not copier.is_demoted("0xsmall")
        assert "0xweak" not in copier._tracker_win_rates
        assert "0xsmall" in copier._tracker_win_rates

    async def test_wallet_above_wilson_threshold_is_not_demoted(self, copier, portfolio, risk):
        await _seed_closed_copies(portfolio, risk, "0xgood", 10, 0.60, "good")
        copier.update_tracker_win_rates({"0xgood": 0.7})

        demoted = await copier.check_trader_demotion()

        assert demoted == []
        assert not copier.is_demoted("0xgood")

    async def test_recompute_without_tracker_priors_still_demotes_from_sqlite(self, copier, portfolio, risk):
        """Startup has an empty prior map; closed rows alone must seed demotion."""
        await _seed_closed_copies(portfolio, risk, "0xweak", 10, 0.40, "restart")

        demoted = await copier.check_trader_demotion()

        assert demoted == ["0xweak"]
        assert copier.is_demoted("0xweak")

    async def test_open_lots_closing_as_wins_reinstate_when_wilson_recovers(self, copier, portfolio, risk, caplog):
        await _seed_closed_copies(portfolio, risk, "0xwhale", 10, 0.40, "loss")
        await copier.check_trader_demotion()
        assert copier.is_demoted("0xwhale")

        opens = []
        for i in range(6):
            pos = await risk.build_position(
                position_id=f"recover-{i}",
                market_id=f"recover-m{i}",
                token_id=f"recover-t{i}",
                trader_address="0xwhale",
                entry_price=0.50,
                size_shares=10.0,
            )
            await portfolio.open_position(pos, mode="paper")
            opens.append(pos)

        with caplog.at_level(logging.INFO, logger="polymarket_copier"):
            # 10 losses + 5 wins: Wilson upper is still below 0.55.
            for pos in opens[:5]:
                await portfolio.close_position(pos.position_id, 0.80, ExitReason.TAKE_PROFIT)
            await copier.check_trader_demotion()
            assert copier.is_demoted("0xwhale")

            await portfolio.close_position(opens[5].position_id, 0.80, ExitReason.TAKE_PROFIT)
            await copier.check_trader_demotion()

        assert not copier.is_demoted("0xwhale")
        reinstated = [r.data for r in caplog.records if getattr(r, "data", {}).get("event") == "trader_reinstated"]
        assert reinstated
        assert reinstated[-1]["trader"] == "0xwhale"
        assert reinstated[-1]["reason"] == "wilson_recovered_to_min_win_rate"
        assert reinstated[-1]["sample"] == 16

    async def test_risk_manager_take_profit_on_remaining_lots_reinstates(self, copier, portfolio, risk, caplog):
        await _seed_closed_copies(portfolio, risk, "0xwhale", 10, 0.40, "tp-loss")
        await copier.check_trader_demotion()
        assert copier.is_demoted("0xwhale")

        for i in range(6):
            pos = await risk.build_position(
                position_id=f"tp-open-{i}",
                market_id=f"tp-open-m{i}",
                token_id=f"tp-open-t{i}",
                trader_address="0xwhale",
                entry_price=0.50,
                size_shares=10.0,
            )
            await portfolio.open_position(pos, mode="paper")
        await copier.rehydrate_position_cache()
        copier.gamma.get_market_price = AsyncMock(return_value=0.80)

        with caplog.at_level(logging.INFO, logger="polymarket_copier"):
            await copier.check_all_exits()

        assert await portfolio.position_count() == 0
        assert not copier.is_demoted("0xwhale")
        events = [getattr(r, "data", {}).get("event") for r in caplog.records]
        assert "trader_reinstated" in events

    async def test_rebalance_reincludes_wallet_only_after_reinstatement(self, copier, portfolio, risk):
        await _seed_closed_copies(portfolio, risk, "0xabcd", 10, 0.40, "reb")
        await copier.check_trader_demotion()
        monitor = TradeMonitor(["0xkeep"], on_trade=AsyncMock(), prime_on_start=False)
        leaderboard = ["0xABCD", "0xkeep"]

        remaining = [w for w in monitor._wallets if not copier.is_demoted(w)]
        monitored = {w.lower() for w in remaining}
        for addr in leaderboard:
            if copier.is_demoted(addr):
                continue
            if addr.lower() not in monitored:
                remaining.append(addr)
                monitored.add(addr.lower())
        await monitor.set_wallets(remaining)
        assert monitor._wallets == ["0xkeep"]

        await _seed_closed_copies(portfolio, risk, "0xabcd", 6, 0.80, "reb-win")
        await copier.check_trader_demotion()
        assert not copier.is_demoted("0xabcd")

        remaining = [w for w in monitor._wallets if not copier.is_demoted(w)]
        monitored = {w.lower() for w in remaining}
        for addr in leaderboard:
            if copier.is_demoted(addr):
                continue
            if addr.lower() not in monitored:
                remaining.append(addr)
                monitored.add(addr.lower())
        await monitor.set_wallets(remaining)
        assert monitor._wallets == ["0xkeep", "0xabcd"]

        source = inspect.getsource(run_bot)
        rebalance = source.split("async def rebalance_loop", 1)[1]
        assert "tracker.top_wallet_addresses()" in rebalance
        assert "is_demoted(" in rebalance

    async def test_reinstatement_restores_kelly_priors_before_next_copy(self, copier, portfolio, risk):
        """Demotion pops Kelly priors; reinstatement must put them back.

        Reproduces the kelly_enabled path: sample stays below kelly_min_trades,
        so a missing _tracker_mean_pnl entry would silently fall back to flat size.
        """
        copier.update_tracker_win_rates({"0xwhale": 0.62, "0xkeep": 0.70})
        copier.update_tracker_mean_pnl({"0xwhale": 0.11, "0xkeep": 0.08})
        await _seed_closed_copies(portfolio, risk, "0xwhale", 10, 0.40, "kelly-loss")

        await copier.check_trader_demotion()
        assert copier.is_demoted("0xwhale")
        assert "0xwhale" not in copier._tracker_win_rates
        assert "0xwhale" not in copier._tracker_mean_pnl

        # A leaderboard refresh while the wallet is demoted must keep the cached
        # ranking so reinstatement can restore the same priors.
        copier.update_tracker_win_rates({"0xWHALE": 0.62, "0xkeep": 0.70})
        copier.update_tracker_mean_pnl({"0xWHALE": 0.11, "0xkeep": 0.08})
        assert "0xwhale" not in copier._tracker_win_rates
        assert "0xwhale" not in copier._tracker_mean_pnl

        await _seed_closed_copies(portfolio, risk, "0xwhale", 6, 0.80, "kelly-win")
        await copier.check_trader_demotion()

        assert not copier.is_demoted("0xwhale")
        assert copier._tracker_win_rates["0xwhale"] == 0.62
        assert copier._tracker_mean_pnl["0xwhale"] == 0.11
        win_rate, sample = await portfolio.get_trader_win_rate("0xwhale")
        assert sample < copier.config.copy_trading.kelly_min_trades
        assert win_rate == pytest.approx(6 / 16)
