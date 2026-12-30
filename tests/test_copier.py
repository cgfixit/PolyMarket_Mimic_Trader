"""Tests for the v2 copy-trade engine (paper-mode orchestration)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock

import pytest

from polymarket_copier.api.clob_client import ClobClient, gross_buy_fill_price
from polymarket_copier.config import AppConfig
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.monitor import TradeEvent, TradeType
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import ExitReason, RiskConfig, RiskManager
from polymarket_copier.models.types import Market


@pytest.fixture
def config() -> AppConfig:
    return AppConfig(mode="paper", bankroll=10_000)


@pytest.fixture
async def portfolio(tmp_path):
    pm = PortfolioManager(db_path=str(tmp_path / "copier_test.db"))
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
    clob = ClobClient(config)
    return CopyTrader(risk, portfolio, clob, gamma, config)


def buy_event(price=0.50, size=100.0, market="mkt-a", token="tok-a", wallet="0xwhale") -> TradeEvent:
    return TradeEvent(
        event_id="e1",
        wallet_address=wallet,
        market_id=market,
        token_id=token,
        outcome_label="Yes",
        trade_type=TradeType.BUY,
        price=price,
        size_usdc=size,
        timestamp=time.time(),
        transaction_hash="0xhash",
    )


class TestHandleTradeEvent:
    @pytest.mark.asyncio
    async def test_buy_opens_position(self, copier):
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_copy_size_is_conservative(self, copier):
        # size_multiplier 0.5 gives a $50 all-in budget, including costs.
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0))
        positions = await copier.portfolio.get_open_positions()
        assert len(positions) == 1
        assert positions[0].entry_price * positions[0].size_shares == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_copy_size_capped_at_bankroll_pct(self, copier):
        # Large source trade is capped at a $200 all-in budget.
        await copier.handle_trade_event(buy_event(price=0.50, size=100_000.0))
        positions = await copier.portfolio.get_open_positions()
        assert positions[0].entry_price * positions[0].size_shares == pytest.approx(200.0)

    @pytest.mark.asyncio
    async def test_sell_event_skipped(self, copier):
        event = buy_event()
        sell = TradeEvent(**{**event.__dict__, "trade_type": TradeType.SELL})
        await copier.handle_trade_event(sell)
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_price_deviation_skip(self, copier, gamma):
        # Current price 0.60 vs event 0.50 → 20% deviation > 2% max
        gamma.get_market_price = AsyncMock(return_value=0.60)
        await copier.handle_trade_event(buy_event(price=0.50))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_low_volume_skip(self, copier, gamma):
        gamma.get_market = AsyncMock(
            return_value=Market(
                condition_id="mkt-a",
                volume_24h=100,
                active=True,
                resolve_time=None,
            )
        )
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_resolution_blackout_skip(self, copier, gamma):
        from datetime import datetime, timezone, timedelta

        soon = datetime.now(timezone.utc) + timedelta(hours=6)
        gamma.get_market = AsyncMock(
            return_value=Market(
                condition_id="mkt-a",
                volume_24h=50_000,
                active=True,
                resolve_time=soon,
            )
        )
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.parametrize(
        "field,value",
        [
            ("active", False),
            ("closed", True),
            ("archived", True),
            ("restricted", True),
            ("accepting_orders", False),
            ("enable_order_book", False),
        ],
    )
    @pytest.mark.asyncio
    async def test_untradable_market_skip(self, copier, gamma, field, value):
        market = Market(condition_id="mkt-a", volume_24h=50_000, token_id_yes="tok-a", token_id_no="tok-b")
        setattr(market, field, value)
        gamma.get_market = AsyncMock(return_value=market)
        await copier.handle_trade_event(buy_event(market="mkt-a", token="tok-a"))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_max_concurrent_positions(self, copier):
        copier.config.copy_trading.max_concurrent_positions = 1
        await copier.handle_trade_event(buy_event(market="mkt-a", token="tok-a"))
        await copier.handle_trade_event(buy_event(market="mkt-b", token="tok-b"))
        assert await copier.portfolio.position_count() == 1


class TestMaxPositionsPerToken:
    """M9: cap concurrent open positions on a single token. Two tracked traders
    buying the same token must not pile unbounded copies onto one outcome."""

    @pytest.mark.asyncio
    async def test_per_token_cap_blocks_excess_copies(self, copier):
        copier.config.copy_trading.max_positions_per_token = 2
        # Three different traders all buy the SAME token. Only 2 should open.
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale1"))
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale2"))
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale3"))
        positions = await copier.portfolio.get_positions_by_token("tok-a")
        assert len(positions) == 2

    @pytest.mark.asyncio
    async def test_per_token_cap_independent_across_tokens(self, copier):
        # A full token does not block copies on a DIFFERENT token.
        copier.config.copy_trading.max_positions_per_token = 1
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale1"))
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale2"))
        await copier.handle_trade_event(buy_event(token="tok-b", wallet="0xwhale3"))
        assert len(await copier.portfolio.get_positions_by_token("tok-a")) == 1
        assert len(await copier.portfolio.get_positions_by_token("tok-b")) == 1

    @pytest.mark.asyncio
    async def test_per_token_cap_zero_disables(self, copier):
        # 0 disables the per-token cap entirely (only global cap applies).
        copier.config.copy_trading.max_positions_per_token = 0
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale1"))
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale2"))
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale3"))
        assert len(await copier.portfolio.get_positions_by_token("tok-a")) == 3


class TestOrderFailureExposureRelease:
    """When a copy order fails after exposure is reserved, that reservation must
    be released — otherwise a never-opened position permanently consumes the
    per-market exposure cap and silently blocks future copies in that market."""

    @pytest.mark.asyncio
    async def test_generic_order_failure_releases_exposure(self, copier):
        copier.clob.place_order = AsyncMock(side_effect=RuntimeError("exchange down"))
        await copier.handle_trade_event(buy_event(market="mkt-x", token="tok-x"))
        assert await copier.portfolio.position_count() == 0
        assert copier.risk.market_exposure("mkt-x") == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_insufficient_liquidity_releases_exposure(self, copier):
        from polymarket_copier.api.clob_client import InsufficientLiquidityError

        copier.clob.place_order = AsyncMock(side_effect=InsufficientLiquidityError("thin book"))
        await copier.handle_trade_event(buy_event(market="mkt-y", token="tok-y"))
        assert await copier.portfolio.position_count() == 0
        assert copier.risk.market_exposure("mkt-y") == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_market_reusable_after_failed_order(self, copier):
        # A failed order must not poison the market: a subsequent good order in
        # the same market should still open (exposure was fully released).
        copier.clob.place_order = AsyncMock(side_effect=RuntimeError("boom"))
        await copier.handle_trade_event(buy_event(market="mkt-z", token="tok-z"))
        assert await copier.portfolio.position_count() == 0

        copier.clob.place_order = AsyncMock(return_value={"status": "PAPER"})
        await copier.handle_trade_event(buy_event(market="mkt-z", token="tok-z"))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_pending_entries_zero_after_failed_entry(self, copier):
        """A failed build_position should not leak _pending_entries and should release exposure."""
        copier.risk.build_position = AsyncMock(side_effect=RuntimeError("build_position failed"))  # type: ignore[assignment]

        try:
            await copier.handle_trade_event(buy_event(price=0.50))
        except RuntimeError:
            pass

        assert copier._pending_entries == 0, f"Counter leaked: {copier._pending_entries}"
        assert copier.risk.market_exposure("mkt-a") == pytest.approx(0.0)


class TestEdgeRevalidation:
    """Final quote checks run before exposure reservation and paper order submission."""

    @pytest.mark.parametrize(
        ("source", "first", "final", "reason"),
        [
            (0.950, 0.950, 0.968, "entry_price_band"),
            (0.050, 0.050, 0.049, "entry_price_band"),
            (0.50, 0.509, 0.515, "adverse_price_move"),
            (0.50, 0.50, 0.40, "favorable_collapse"),
        ],
    )
    async def test_rejected_final_quote(self, copier, gamma, caplog, source, first, final, reason):
        """A refreshed quote must still qualify before the copier reserves or submits (#179)."""
        gamma.get_market_price.side_effect = [first, final]
        reserve = AsyncMock(wraps=copier.risk.build_position)
        submit = AsyncMock(wraps=copier.clob.place_order_with_timeout)
        copier.risk.build_position = reserve
        copier.clob.place_order_with_timeout = submit

        with caplog.at_level(logging.INFO, logger="polymarket_copier"):
            await copier.handle_trade_event(buy_event(price=source))

        assert await copier.portfolio.position_count() == 0
        reserve.assert_not_awaited()
        submit.assert_not_awaited()
        assert copier.risk.total_exposure() == 0
        skips = [r.data for r in caplog.records if getattr(r, "data", {}).get("event") == "copy_skipped"]
        assert [(s["reason"], s["current_price"]) for s in skips] == [(reason, final)]

    @pytest.mark.parametrize(
        ("first", "final", "fee_rate", "reason"),
        [
            (0.885, 0.898, 0.25, "post_fee_edge"),
            (0.950, 0.968, 0.08, "reward_risk_floor"),
        ],
    )
    async def test_recheck_uses_final_entry_economics(self, copier, gamma, caplog, first, final, fee_rate, reason):
        """An in-band quote can exhaust the edge or leave too little achievable upside."""
        copier.config.copy_trading.max_entry_price = 0.99
        gamma.get_market_fee_rate.return_value = fee_rate
        gamma.get_market_price.side_effect = [first, final]
        with caplog.at_level(logging.INFO, logger="polymarket_copier"):
            await copier.handle_trade_event(buy_event(price=first))
        skips = [r.data for r in caplog.records if getattr(r, "data", {}).get("event") == "copy_skipped"]
        assert [(s["reason"], s["current_price"]) for s in skips] == [(reason, final)]
        assert await copier.portfolio.position_count() == 0
        assert copier.risk.total_exposure() == 0

    async def test_rounded_uncapped_thresholds_allow_entry(self, copier, gamma):
        """Rounding TP and SL separately must not reject an ordinary in-band fill."""
        gamma.get_market_price.side_effect = [0.59, 0.5939]
        await copier.handle_trade_event(buy_event(price=0.59))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_edge_collapse_skips_entry(self, copier, gamma):
        # Detection price 0.50 (passes H6 gate vs event 0.50), but the refreshed
        # quote jumped to 0.60 (+20% adverse) → skip.
        gamma.get_market_price = AsyncMock(side_effect=[0.50, 0.60])
        await copier.handle_trade_event(buy_event(price=0.50))
        assert await copier.portfolio.position_count() == 0
        # No phantom exposure left behind (skip ran before build_position).
        assert copier.risk.market_exposure("mkt-a") == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_favorable_move_still_enters(self, copier, gamma):
        # Price dropped 0.50 → 0.45 between detection and order: favorable, more
        # upside to the same TP. Revalidation must NOT skip a favorable move.
        gamma.get_market_price = AsyncMock(side_effect=[0.50, 0.45])
        await copier.handle_trade_event(buy_event(price=0.50))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_small_adverse_move_within_tolerance_enters(self, copier, gamma):
        # +1% move (0.50 → 0.505) is within max_price_deviation (2%) → still enters.
        gamma.get_market_price = AsyncMock(side_effect=[0.50, 0.505])
        await copier.handle_trade_event(buy_event(price=0.50))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_revalidation_disabled_skips_second_fetch(self, copier, gamma):
        # With revalidation OFF, the adverse 0.60 second value is never consumed —
        # the position opens at the detection price (proves no second fetch ran).
        copier.config.copy_trading.revalidate_edge_before_order = False
        gamma.get_market_price = AsyncMock(side_effect=[0.50, 0.60])
        await copier.handle_trade_event(buy_event(price=0.50))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_revalidation_price_unavailable_fails_closed(self, copier, gamma):
        # Second fetch returns None → fail-closed skip (no trading on missing data).
        gamma.get_market_price = AsyncMock(side_effect=[0.50, None])
        await copier.handle_trade_event(buy_event(price=0.50))
        assert await copier.portfolio.position_count() == 0


class TestOrderTypeSelection:
    """M5: entries use FOK (all-or-nothing immediate), exits use FAK (take available
    liquidity now). Both are configurable; verify the correct type reaches the CLOB."""

    @pytest.mark.asyncio
    async def test_entry_places_fok_order(self, copier):
        captured = []
        orig = copier.clob.place_order

        async def spy(order):
            captured.append(order)
            return await orig(order)

        copier.clob.place_order = spy
        await copier.handle_trade_event(buy_event())
        buys = [o for o in captured if o.side == "BUY"]
        assert buys, "no entry order placed"
        assert buys[0].order_type == "FOK"

    @pytest.mark.asyncio
    async def test_exit_places_fak_order(self, copier):
        from polymarket_copier.core.monitor import PriceTick

        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        captured = []
        orig = copier.clob.place_order

        async def spy(order):
            captured.append(order)
            return await orig(order)

        copier.clob.place_order = spy
        # Price jumps to TP (0.70 for entry 0.50) → exit fires.
        await copier.handle_price_tick(PriceTick(token_id="tok-a", price=0.72))
        sells = [o for o in captured if o.side == "SELL"]
        assert sells, "no exit order placed"
        assert sells[0].order_type == "FAK"
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_entry_order_type_is_configurable(self, copier):
        copier.config.copy_trading.entry_order_type = "GTC"
        captured = []
        orig = copier.clob.place_order

        async def spy(order):
            captured.append(order)
            return await orig(order)

        copier.clob.place_order = spy
        await copier.handle_trade_event(buy_event())
        buys = [o for o in captured if o.side == "BUY"]
        assert buys and buys[0].order_type == "GTC"


class TestHandlePriceTick:
    @pytest.mark.asyncio
    async def test_take_profit_exit(self, copier):
        from polymarket_copier.core.monitor import PriceTick

        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        assert await copier.portfolio.position_count() == 1
        # Price jumps to TP (0.70 for entry 0.50) → position closes
        await copier.handle_price_tick(PriceTick(token_id="tok-a", price=0.72))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_hold_no_exit(self, copier):
        from polymarket_copier.core.monitor import PriceTick

        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        await copier.handle_price_tick(PriceTick(token_id="tok-a", price=0.55))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_unknown_token_ignored(self, copier):
        from polymarket_copier.core.monitor import PriceTick

        # No position for this token → no error
        await copier.handle_price_tick(PriceTick(token_id="ghost", price=0.55))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_multiple_positions_same_token_both_exit(self, copier):
        from polymarket_copier.core.monitor import PriceTick

        # Two tracked traders both buy the SAME token → two separate positions.
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a", wallet="0xwhale"))
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a", wallet="0xother"))
        assert await copier.portfolio.position_count() == 2

        # A single tick that crosses both stops (SL=0.375 for entry 0.50) must
        # close BOTH positions — the second must not be orphaned.
        await copier.handle_price_tick(PriceTick(token_id="tok-a", price=0.20))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_poll_exit_fetches_each_token_once(self, copier, gamma):
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a", wallet="0xwhale"))
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a", wallet="0xother"))
        gamma.get_market_price = AsyncMock(return_value=0.72)

        await copier.check_all_exits()

        gamma.get_market_price.assert_awaited_once_with("tok-a")
        assert await copier.portfolio.position_count() == 0


class TestStalenessGate:
    @pytest.mark.asyncio
    async def test_stale_trade_skipped(self, copier):
        copier.config.copy_trading.max_trade_age_seconds = 12
        event = buy_event()
        # 60s old → past the 12s budget, alpha decayed.
        stale = TradeEvent(**{**event.__dict__, "timestamp": time.time() - 60})
        await copier.handle_trade_event(stale)
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_fresh_trade_passes(self, copier):
        copier.config.copy_trading.max_trade_age_seconds = 12
        await copier.handle_trade_event(buy_event())  # timestamp = now
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_zero_disables_gate(self, copier):
        copier.config.copy_trading.max_trade_age_seconds = 0
        event = buy_event()
        old = TradeEvent(**{**event.__dict__, "timestamp": time.time() - 10_000})
        await copier.handle_trade_event(old)
        assert await copier.portfolio.position_count() == 1


class TestTradingHaltOnEntry:
    @pytest.mark.asyncio
    async def test_entry_blocked_when_halted(self, copier):
        # Daily-loss breaker can no longer be bypassed by opening a new position.
        from unittest.mock import MagicMock

        copier.risk.is_trading_halted = MagicMock(return_value="daily loss limit")
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 0


class TestFailClosed:
    @pytest.mark.asyncio
    async def test_skip_when_market_unavailable(self, copier, gamma):
        gamma.get_market = AsyncMock(return_value=None)
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_skip_when_price_unavailable(self, copier, gamma):
        gamma.get_market_price = AsyncMock(return_value=None)
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_fail_open_when_disabled(self, copier, gamma):
        copier.config.risk_management.fail_closed_on_missing_data = False
        gamma.get_market_price = AsyncMock(return_value=None)
        # With fail-open, falls back to event price and proceeds.
        await copier.handle_trade_event(buy_event())
        assert await copier.portfolio.position_count() == 1


class TestPerTraderAllocationOnCopy:
    @pytest.mark.asyncio
    async def test_trader_cap_blocks_excess_copies(self, copier):
        # Cap a trader at a tiny allocation; a normal copy should breach it.
        copier.risk.cfg.max_trader_allocation = 0.001  # $10 on $10k bankroll
        # Copy size = min(0.5*100, 0.02*10000)= $50 > $10 cap → blocked.
        await copier.handle_trade_event(buy_event(size=100.0))
        assert await copier.portfolio.position_count() == 0
        # And exposure was released (market not poisoned).
        assert copier.risk.trader_exposure("0xwhale") == pytest.approx(0.0)


# ─── Kelly position sizing (opt-in) ───────────────────────────────────────────


async def _seed_closed_trades(portfolio, trader: str, wins: int, losses: int) -> None:
    """Insert N closed winning/losing positions for a trader directly into the DB."""
    db = portfolio._require_db()
    n = 0
    for is_win, count in ((True, wins), (False, losses)):
        for _ in range(count):
            n += 1
            await db.execute(
                """INSERT INTO positions
                   (position_id, market_id, token_id, trader_address, entry_price,
                    tp_price, sl_price, peak_price, size_shares, entry_time,
                    resolve_time, status, exit_price, exit_reason, realized_pnl, closed_at)
                   VALUES (?, 'm', 't', ?, 0.5, 0.7, 0.4, 0.5, 100, 0, NULL,
                           'closed', 0.6, 'TAKE_PROFIT', ?, 0)""",
                (f"seed-{trader}-{n}", trader, 10.0 if is_win else -10.0),
            )
    await db.commit()


class TestKellySizing:
    @pytest.mark.asyncio
    async def test_flat_fallback_when_kelly_disabled(self, copier):
        """kelly_enabled=False → flat size_multiplier formula, even with samples."""
        copier.config.copy_trading.kelly_enabled = False
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=80, losses=20)
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        # Flat sizing uses a $50 all-in budget.
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_flat_fallback_when_sample_too_small(self, copier):
        """kelly_enabled=True but sample < kelly_min_trades → flat formula."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=5, losses=0)  # 5 < 20
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_kelly_path_when_enabled_with_sample(self, copier):
        """kelly_enabled=True and enough sample → Kelly sizing (differs from flat)."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_fraction_multiplier = 0.25
        copier.config.copy_trading.max_trade_pct = 0.02
        # 70 wins / 100 → win_rate 0.70 at price 0.50.
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=70, losses=30)
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        # f* = 0.7 - 0.3 = 0.4; raw = 10000*0.4*0.25 = 1000; cap = 2% of 10k = 200.
        # Kelly sizing is clamped to a $200 all-in budget.
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(200.0)

    @pytest.mark.asyncio
    async def test_kelly_no_edge_skips_when_enabled(self, copier):
        """Kelly with no edge (win_rate == price) sizes to 0 → no position opened."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        # 50 wins / 100 → win_rate 0.50 == price 0.50 → f*=0 → size 0 → no copy.
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=50, losses=50)
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 0


# ─── Source exit mirroring ────────────────────────────────────────────────────


def sell_event(token="tok-a", wallet="0xwhale") -> TradeEvent:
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


class TestSourceExitMirroring:
    @pytest.mark.asyncio
    async def test_source_sell_exits_our_copy_position(self, copier):
        """When the tracked trader sells a token we hold, we must close our copy."""
        copier.config.copy_trading.mirror_source_exits = True
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 1

        await copier.handle_trade_event(sell_event(token="tok-a", wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_source_sell_from_different_trader_not_mirrored(self, copier):
        """A sale by a different wallet sharing the same token must NOT close our copy."""
        copier.config.copy_trading.mirror_source_exits = True
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 1

        await copier.handle_trade_event(sell_event(token="tok-a", wallet="0xother"))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_source_exit_closes_only_selling_traders_copy(self, copier):
        """With two traders holding the same token, a SELL from trader A closes
        only A's copy and leaves trader B's position on that token open."""
        copier.config.copy_trading.mirror_source_exits = True
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale"))
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xother"))
        assert await copier.portfolio.position_count() == 2

        await copier.handle_trade_event(sell_event(token="tok-a", wallet="0xwhale"))
        remaining = await copier.portfolio.get_open_positions()
        assert len(remaining) == 1
        assert remaining[0].trader_address == "0xother"

    @pytest.mark.asyncio
    async def test_source_sell_with_no_open_position_is_noop(self, copier):
        """A source exit with no matching position must not error or open anything."""
        copier.config.copy_trading.mirror_source_exits = True
        await copier.handle_trade_event(sell_event(token="tok-a", wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_mirror_source_exits_disabled(self, copier):
        """When mirror_source_exits is False, tracked-trader SELLs produce no action."""
        copier.config.copy_trading.mirror_source_exits = False
        await copier.handle_trade_event(buy_event(token="tok-a", wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 1

        await copier.handle_trade_event(sell_event(token="tok-a", wallet="0xwhale"))
        assert await copier.portfolio.position_count() == 1


# ─── Paper fill price propagated to position entry ────────────────────────────


class TestPaperFillPriceInPosition:
    @pytest.mark.asyncio
    async def test_position_entry_price_reflects_fill_slippage(self, copier):
        """Paper BUY fill_price (slippage+fee) should become the position entry_price."""
        await copier.handle_trade_event(buy_event(price=0.50))
        positions = await copier.portfolio.get_open_positions()
        assert len(positions) == 1
        # Mid-price fee curve: slip plus the price-shaped taker fee at the
        # 0.08 fallback rate: 0.5*1.005 + 0.08*0.5025*(1-0.5025).
        assert positions[0].entry_price > 0.50
        assert positions[0].entry_price == pytest.approx(0.5224995)

    @pytest.mark.asyncio
    async def test_zero_slippage_keeps_entry_at_current_price(self, copier):
        """With slippage and fee both zero, entry_price equals the order price."""
        copier.config.copy_trading.paper_fill_slippage_pct = 0.0
        copier.config.copy_trading.paper_taker_fee_pct = 0.0
        await copier.handle_trade_event(buy_event(price=0.50))
        positions = await copier.portfolio.get_open_positions()
        assert positions[0].entry_price == pytest.approx(0.50)


# ─── Live fill reconciliation ─────────────────────────────────────────────────


class TestFillReconciliation:
    """After place_order, the opened position and reserved exposure must reflect
    the ACTUAL fill, not an assumed full fill. Paper = full fill (no-op)."""

    @pytest.mark.asyncio
    async def test_paper_full_fill_opens_full_position(self, copier):
        """PAPER reconciliation is a no-op: full position at the paper fill_price."""
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0))
        positions = await copier.portfolio.get_open_positions()
        assert len(positions) == 1
        # The full fill stays within the $50 all-in copy budget.
        assert positions[0].entry_price * positions[0].size_shares == pytest.approx(50.0)
        # The full $50 budget remains reserved.
        assert copier.risk.market_exposure("mkt-a") == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_partial_fill_halves_size_and_releases_half_exposure(self, copier):
        """A 50% fill → position size halved and half the registered exposure freed."""
        # Half of the shares derived from the $50 all-in budget fill.
        copier.clob.place_order = AsyncMock(
            return_value={
                "status": "LIVE",
                "filled_size": 25.0 / gross_buy_fill_price(0.50, 0.005, 0.08),
                "avg_price": 0.50,
            }
        )
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-p"))
        positions = await copier.portfolio.get_open_positions()
        assert len(positions) == 1
        assert positions[0].size_shares == pytest.approx(25.0 / gross_buy_fill_price(0.50, 0.005, 0.08))
        # Half the $50 notional released → $25 remains reserved.
        assert copier.risk.market_exposure("mkt-p") == pytest.approx(25.0)
        assert copier.risk.trader_exposure("0xwhale") == pytest.approx(25.0)

    @pytest.mark.asyncio
    async def test_zero_fill_releases_all_exposure_and_opens_no_position(self, copier):
        """A no-fill order opens NO position, subscribes NO token, frees all exposure."""
        from unittest.mock import MagicMock

        copier.monitor = MagicMock()
        copier.clob.place_order = AsyncMock(
            return_value={
                "status": "LIVE",
                "filled_size": 0.0,
                "avg_price": 0.50,
            }
        )
        before = await copier.portfolio.position_count()
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-0"))
        assert await copier.portfolio.position_count() == before
        # All registered exposure released — market not poisoned.
        assert copier.risk.market_exposure("mkt-0") == pytest.approx(0.0)
        assert copier.risk.trader_exposure("0xwhale") == pytest.approx(0.0)
        # Token must NOT be subscribed for a position that never opened.
        copier.monitor.subscribe_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_matched_amount_field_used_as_fill_size_fallback(self, copier):
        """When filled_size is absent, matched_amount supplies the filled shares."""
        copier.clob.place_order = AsyncMock(
            return_value={
                "status": "LIVE",
                "matched_amount": 75.0,
                "price": 0.50,
            }
        )
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-m"))
        positions = await copier.portfolio.get_open_positions()
        assert positions[0].size_shares == pytest.approx(75.0)

    @pytest.mark.asyncio
    async def test_near_full_fill_not_treated_as_partial(self, copier):
        """Float drift of 1e-10 shares under the intended size must NOT trigger the
        partial-fill path.  Before the math.isclose fix, `100.0 - 1e-10 < 100.0`
        was True, releasing a fractional amount of exposure and corrupting cap
        accounting for an effectively-full fill.
        Event: $100 source size gives a $50 all-in copy budget.
        Venue reports intended shares minus 1e-10 (fee-rounding float drift)."""
        copier.clob.place_order = AsyncMock(
            return_value={
                "status": "LIVE",
                "filled_size": 50.0 / gross_buy_fill_price(0.50, 0.005, 0.08) - 1e-10,
                "avg_price": 0.50,
            }
        )
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-fp"))
        positions = await copier.portfolio.get_open_positions()
        assert len(positions) == 1
        # The intended share count remains unchanged.
        assert positions[0].size_shares == pytest.approx(50.0 / gross_buy_fill_price(0.50, 0.005, 0.08), rel=1e-6)
        # The full $50 budget remains reserved.
        assert copier.risk.market_exposure("mkt-fp") == pytest.approx(50.0, rel=1e-6)

    def test_reconcile_fill_near_full_returns_reported_value(self):
        """_reconcile_fill must pass the raw fill value through; the caller
        uses math.isclose to decide whether the shortfall is meaningful."""
        import math as _math

        reported = 100.0 - 1e-10
        filled, price = CopyTrader._reconcile_fill(
            {"status": "LIVE", "filled_size": reported, "avg_price": 0.50},
            size_shares=100.0,
            current_price=0.50,
        )
        assert filled == pytest.approx(reported, rel=1e-12)
        assert _math.isclose(filled, 100.0, rel_tol=1e-6), (
            "fill is within rel_tol=1e-6 of size_shares — should be treated as full"
        )


# ─── Kelly tracker-prior seeding ─────────────────────────────────────────────


class TestKellyTrackerPrior:
    """H18: Kelly sizing uses the tracker's DEMONSTRATED edge (from mean per-trade
    ROI) as a warm-up prior when the bot's own closed-trade sample is too small."""

    @pytest.mark.asyncio
    async def test_tracker_prior_used_when_sample_too_small(self, copier):
        """With sample < min_trades and a tracker ROI, Kelly sizes from the edge."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = True
        copier.config.copy_trading.kelly_fraction_multiplier = 0.25
        copier.config.copy_trading.max_trade_pct = 0.02
        copier.config.copy_trading.kelly_edge_shrink = 0.5
        copier.config.copy_trading.kelly_max_edge = 0.20
        # 5 closed trades (<20 min), but tracker shows a strong +40% mean ROI.
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=5, losses=0)
        copier.update_tracker_mean_pnl({"0xwhale": 0.40})

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        # edge = roi_to_edge(0.40, 0.50) = 0.20; decay≈1 (just updated).
        # edge_to_win_prob: 0.20*0.5=0.10 (≤max_edge) → p = 0.50+0.10 = 0.60.
        # f* = 0.20; raw sizing is $500 and the all-in budget caps it at $200.
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(200.0)

    @pytest.mark.asyncio
    async def test_flat_fallback_when_seeding_disabled(self, copier):
        """kelly_seed_from_tracker=False → flat formula even when a tracker ROI exists."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = False
        copier.update_tracker_mean_pnl({"0xwhale": 0.40})

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        # Flat sizing uses a $50 all-in budget.
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_flat_fallback_when_wallet_not_in_tracker(self, copier):
        """Seeding enabled but no tracker ROI for this wallet → flat formula."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = True
        # Tracker ROI for a *different* wallet only.
        copier.update_tracker_mean_pnl({"0xother": 0.40})

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_favorite_buyer_not_oversized(self, copier):
        """H18 core: a trader with zero ROI (favorite-buyer) has ~0 edge → p ≈ price →
        no Kelly edge → size 0 → no position. The OLD win-rate bug would oversize here."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = True
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=5, losses=0)
        copier.update_tracker_mean_pnl({"0xwhale": 0.0})  # no demonstrated edge

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        # Kelly enabled + zero edge → size 0 → skipped (no position opened).
        assert await copier.portfolio.position_count() == 0

    @pytest.mark.asyncio
    async def test_stale_tracker_prior_decays_size(self, copier):
        """M4: an aged tracker prior decays the edge toward zero → far smaller size
        than the same prior fresh."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = True
        copier.config.copy_trading.tracker_prior_decay_enabled = True
        copier.config.copy_trading.kelly_fraction_multiplier = 0.25
        copier.config.copy_trading.max_trade_pct = 0.02
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=5, losses=0)
        copier.update_tracker_mean_pnl({"0xwhale": 0.40})
        # Backdate the update ~1000h → decay = 1/(1+1000) ≈ 0.001 → edge ≈ 0.
        copier._tracker_updated_at = time.time() - 1000 * 3600

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        # The decayed prior produces a tiny position, proving it was down-weighted.
        assert len(open_pos) == 1
        assert open_pos[0].size_shares < 10.0

    @pytest.mark.asyncio
    async def test_decay_disabled_keeps_full_prior(self, copier):
        """M4 kill-switch: disabling decay keeps the stale prior at the full $200 budget."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = True
        copier.config.copy_trading.tracker_prior_decay_enabled = False
        copier.config.copy_trading.kelly_fraction_multiplier = 0.25
        copier.config.copy_trading.max_trade_pct = 0.02
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=5, losses=0)
        copier.update_tracker_mean_pnl({"0xwhale": 0.40})
        copier._tracker_updated_at = time.time() - 1000 * 3600  # stale, but decay off

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        open_pos = await copier.portfolio.get_open_positions()
        assert len(open_pos) == 1
        assert open_pos[0].entry_price * open_pos[0].size_shares == pytest.approx(200.0)

    @pytest.mark.asyncio
    async def test_own_sample_takes_over_once_sufficient(self, copier):
        """When bot's own sample >= min_trades, own rate wins over tracker prior."""
        copier.config.copy_trading.kelly_enabled = True
        copier.config.copy_trading.kelly_min_trades = 20
        copier.config.copy_trading.kelly_seed_from_tracker = True
        copier.config.copy_trading.kelly_fraction_multiplier = 0.25
        copier.config.copy_trading.max_trade_pct = 0.02
        # Bot's own: 50 wins / 50 losses → win_rate=0.50=price → no edge → size=0.
        # Tracker rate=0.70 → Kelly $200 (400 shares), but own sample wins.
        await _seed_closed_trades(copier.portfolio, "0xwhale", wins=50, losses=50)
        copier.update_tracker_win_rates({"0xwhale": 0.70})

        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, token="tok-a"))
        # Own win_rate=0.50 == price → f*=0 → no position opened.
        assert await copier.portfolio.position_count() == 0

    def test_update_tracker_win_rates_replaces_prior_mapping(self, copier):
        """update_tracker_win_rates() fully replaces the previous dict (not merges)."""
        copier.update_tracker_win_rates({"0xold": 0.60})
        copier.update_tracker_win_rates({"0xnew": 0.75})
        assert "0xold" not in copier._tracker_win_rates
        assert copier._tracker_win_rates == {"0xnew": 0.75}


# ─── Latency logging ─────────────────────────────────────────────────────────


class TestLatencyLogging:
    @pytest.mark.asyncio
    async def test_age_at_detection_logged_for_buy(self, copier, caplog):
        import logging

        with caplog.at_level(logging.INFO, logger="polymarket_copier"):
            await copier.handle_trade_event(buy_event())
        age_logged = any("age=" in r.message for r in caplog.records)
        assert age_logged, "age_at_detection was not logged for BUY event"

    @pytest.mark.asyncio
    async def test_decision_latency_logged_after_successful_copy(self, copier, caplog):
        import logging

        with caplog.at_level(logging.INFO, logger="polymarket_copier"):
            await copier.handle_trade_event(buy_event())
        latency_logged = any("decision_latency" in r.message for r in caplog.records)
        assert latency_logged, "decision_latency was not logged after order placement"


# ─── Entry-path TOCTOU lock ───────────────────────────────────────────────────


class TestEntryTocTouLock:
    """Concurrent wallet polls must not both pass the position-count gate and
    both open positions when max_concurrent_positions == 1."""

    @pytest.mark.asyncio
    async def test_concurrent_buys_respect_max_positions(self, copier):
        """Two simultaneous handle_trade_event calls for different markets must
        not both open when max_concurrent_positions == 1."""
        import asyncio

        copier.config.copy_trading.max_concurrent_positions = 1

        event_a = buy_event(market="mkt-a", token="tok-a", wallet="0xwhale")
        event_b = buy_event(market="mkt-b", token="tok-b", wallet="0xother")

        # Run both concurrently — the _entry_lock ensures only one wins.
        await asyncio.gather(
            copier.handle_trade_event(event_a),
            copier.handle_trade_event(event_b),
        )

        count = await copier.portfolio.position_count()
        assert count == 1, f"Expected exactly 1 position, got {count} (TOCTOU race)"

    @pytest.mark.asyncio
    async def test_serial_buys_still_open_up_to_cap(self, copier):
        """Serial calls (no concurrency) should still accumulate up to the cap."""
        copier.config.copy_trading.max_concurrent_positions = 2
        await copier.handle_trade_event(buy_event(market="mkt-a", token="tok-a"))
        await copier.handle_trade_event(buy_event(market="mkt-b", token="tok-b"))
        await copier.handle_trade_event(buy_event(market="mkt-c", token="tok-c"))
        count = await copier.portfolio.position_count()
        assert count == 2, "Should be capped at 2 even with serial calls"


class TestStructuredEvents:
    """M16/M17: lifecycle events emit machine-readable structured records through
    the logging 'data' channel, and the skip counter is exercised on every skip."""

    @staticmethod
    def _capture_events():
        """Attach a capturing handler to the copier logger and lower its level so
        INFO-level structured events are not filtered (setup_logger is not called in
        tests, so the logger's effective level would otherwise be WARNING). Returns
        (records, cleanup) where cleanup() detaches the handler and restores level."""
        import logging

        records = []

        class _Cap(logging.Handler):
            def emit(self, record):
                if hasattr(record, "data"):
                    records.append(record.data)

        lg = logging.getLogger("polymarket_copier")
        prev_level = lg.level
        lg.setLevel(logging.DEBUG)
        handler = _Cap()
        lg.addHandler(handler)

        def cleanup():
            lg.removeHandler(handler)
            lg.setLevel(prev_level)

        return records, cleanup

    @pytest.mark.asyncio
    @pytest.mark.parametrize("detection_delay", [0.0, 10.0])
    async def test_position_opened_event_emitted(self, copier, monkeypatch, detection_delay):
        """Pin each latency to its own origin, including delayed event delivery."""
        from dataclasses import replace

        event = replace(buy_event(price=0.50, token="tok-a"), detected_at=100.0 - detection_delay)
        ticks = iter([100.0, 101.0, 102.0, 103.0])
        monkeypatch.setattr(
            "polymarket_copier.core.copier.time",
            SimpleNamespace(time=time.time, monotonic=lambda: next(ticks)),
        )
        records, cleanup = self._capture_events()
        try:
            await copier.handle_trade_event(event)
        finally:
            cleanup()
        opened = [r for r in records if r.get("event") == "position_opened"]
        assert len(opened) == 1
        ev = opened[0]
        assert ev["side"] == "BUY"
        assert ev["token_id"] == "tok-a"
        assert ev["trader"] == "0xwhale"
        assert ev["mode"] == "paper"
        assert "tp_price" in ev and "sl_price" in ev
        assert ev["fee_source"] == "config"
        assert ev["source_price"] == pytest.approx(0.50)
        assert ev["source_timestamp"] > 0
        assert ev["order_submitted_at"] > 0
        assert ev["order_filled_at"] >= ev["order_submitted_at"]
        assert ev["wall_age_seconds"] >= 0
        assert ev["detection_latency_seconds"] == detection_delay
        assert ev["submit_latency_seconds"] == detection_delay + 1.0
        assert ev["fill_latency_seconds"] == detection_delay + 2.0
        # Decision duration starts at handler entry; the other durations start at detection.
        assert ev["decision_latency_seconds"] == 3.0

    @pytest.mark.asyncio
    async def test_position_opened_event_uses_clob_fee_rate(self, copier, gamma):
        gamma.get_market_fee_rate = AsyncMock(return_value=0.07)
        records, cleanup = self._capture_events()
        try:
            await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        finally:
            cleanup()

        opened = [r for r in records if r.get("event") == "position_opened"]
        assert len(opened) == 1
        assert opened[0]["fee_rate"] == pytest.approx(0.07)
        assert opened[0]["fee_source"] == "clob_market_info"

    @pytest.mark.asyncio
    async def test_position_opened_event_falls_back_on_invalid_fee_rate(self, copier, gamma):
        gamma.get_market_fee_rate = AsyncMock(return_value=object())
        records, cleanup = self._capture_events()
        try:
            await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        finally:
            cleanup()

        opened = [r for r in records if r.get("event") == "position_opened"]
        assert len(opened) == 1
        assert opened[0]["fee_rate"] == pytest.approx(copier.config.copy_trading.taker_fee_rate())
        assert opened[0]["fee_source"] == "config"

    @pytest.mark.asyncio
    async def test_copy_skipped_event_carries_reason(self, copier, gamma):
        # Force a low-volume skip and assert the structured copy_skipped event fires.
        gamma.get_market = AsyncMock(
            return_value=Market(
                condition_id="mkt-a",
                volume_24h=100,
                active=True,
                resolve_time=None,
            )
        )
        records, cleanup = self._capture_events()
        try:
            await copier.handle_trade_event(buy_event())
        finally:
            cleanup()
        skips = [r for r in records if r.get("event") == "copy_skipped"]
        assert skips and skips[0]["reason"] == "low_volume"
        assert skips[0]["trader"] == "0xwhale"
        assert skips[0]["mode"] == "paper"
        assert skips[0]["event_id"]
        assert skips[0]["source_timestamp"] > 0
        assert skips[0]["wall_age_seconds"] >= 0
        assert skips[0]["detection_latency_seconds"] >= 0
        assert skips[0]["decision_latency_seconds"] >= 0

    @pytest.mark.asyncio
    async def test_position_closed_event_emitted_on_exit(self, copier):
        from polymarket_copier.core.monitor import PriceTick

        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        records, cleanup = self._capture_events()
        try:
            # Jump to TP (0.70 for entry 0.50) → exit fires.
            await copier.handle_price_tick(PriceTick(token_id="tok-a", price=0.72))
        finally:
            cleanup()
        closed = [r for r in records if r.get("event") == "position_closed"]
        assert len(closed) == 1
        assert closed[0]["reason"] == "TAKE_PROFIT"
        assert "pnl" in closed[0]

    @pytest.mark.asyncio
    async def test_circuit_breaker_event_emitted_when_halted(self, copier):
        # Drive daily PnL below the loss limit so the entry path halts.
        from decimal import Decimal

        copier.risk._daily_pnl = Decimal(str(-(copier.risk.bankroll * copier.risk.cfg.daily_loss_limit_pct) - 1.0))
        records, cleanup = self._capture_events()
        try:
            await copier.handle_trade_event(buy_event())
        finally:
            cleanup()
        cb = [r for r in records if r.get("event") == "circuit_breaker_tripped"]
        assert cb, "expected a circuit_breaker_tripped event"
        skips = [r for r in records if r.get("event") == "copy_skipped"]
        assert len(skips) == 1
        assert skips[0]["reason"] == "trading_halted"
        assert cb[0]["event_id"] == skips[0]["event_id"]
        assert cb[0]["wall_age_seconds"] == skips[0]["wall_age_seconds"]
        assert await copier.portfolio.position_count() == 0


class TestSkipReasons:
    """M16/M17: each early-return abandons the copy with a stable skip reason.
    Capturing the structured copy_skipped events validates the reason codes and
    covers the instrumented skip branches."""

    @staticmethod
    def _skips(records):
        return [r for r in records if r.get("event") == "copy_skipped"]

    @staticmethod
    def _capture():
        import logging

        records = []

        class _Cap(logging.Handler):
            def emit(self, record):
                if hasattr(record, "data"):
                    records.append(record.data)

        lg = logging.getLogger("polymarket_copier")
        prev = lg.level
        lg.setLevel(logging.DEBUG)
        h = _Cap()
        lg.addHandler(h)
        return records, lambda: (lg.removeHandler(h), lg.setLevel(prev))

    @pytest.mark.asyncio
    async def test_adverse_price_move_reason(self, copier, gamma):
        gamma.get_market_price = AsyncMock(return_value=0.60)  # +20% vs whale 0.50
        records, cleanup = self._capture()
        try:
            await copier.handle_trade_event(buy_event(price=0.50))
        finally:
            cleanup()
        assert any(s["reason"] == "adverse_price_move" for s in self._skips(records))

    @pytest.mark.asyncio
    async def test_entry_price_band_reason(self, copier, gamma):
        # Price at 0.99 is outside the default [0.05, 0.95] band; keep it within
        # max_price_deviation of the whale entry so the band gate is what fires.
        gamma.get_market_price = AsyncMock(return_value=0.99)
        records, cleanup = self._capture()
        try:
            await copier.handle_trade_event(buy_event(price=0.99))
        finally:
            cleanup()
        assert any(s["reason"] == "entry_price_band" for s in self._skips(records))

    @pytest.mark.asyncio
    async def test_price_shaped_fee_curve_allows_high_price_when_edge_survives(self, copier, gamma):
        copier.config.copy_trading.max_entry_price = 0.99
        gamma.get_market_price = AsyncMock(return_value=0.96)
        await copier.handle_trade_event(buy_event(price=0.96))
        assert await copier.portfolio.position_count() == 1

    @pytest.mark.asyncio
    async def test_stale_trade_reason(self, copier):
        copier.config.copy_trading.max_trade_age_seconds = 5.0
        stale = buy_event()
        object.__setattr__(stale, "timestamp", time.time() - 60)  # 60s old > 5s max
        records, cleanup = self._capture()
        try:
            await copier.handle_trade_event(stale)
        finally:
            cleanup()
        assert any(s["reason"] == "stale_trade" for s in self._skips(records))

    @pytest.mark.asyncio
    async def test_exposure_cap_reason(self, copier):
        # Tiny per-market cap so the first copy's reservation breaches it.
        copier.risk.cfg.max_market_exposure_pct = 0.0001  # ~$1 cap on $10k bankroll
        records, cleanup = self._capture()
        try:
            await copier.handle_trade_event(buy_event(price=0.50, size=100.0))
        finally:
            cleanup()
        assert any(s["reason"] == "exposure_cap" for s in self._skips(records))

    @pytest.mark.asyncio
    async def test_missing_market_data_reason(self, copier, gamma):
        gamma.get_market = AsyncMock(return_value=None)
        records, cleanup = self._capture()
        try:
            await copier.handle_trade_event(buy_event())
        finally:
            cleanup()
        assert any(s["reason"] == "missing_market_data" for s in self._skips(records))


class TestRehydratePositionCache:
    """rehydrate_position_cache() can accept a pre-fetched list to avoid a
    redundant DB round-trip at startup."""

    @pytest.mark.asyncio
    async def test_rehydrate_with_prefetched_positions_skips_db(self, copier):
        """Passing open_positions= directly must populate _pos_cache without
        calling portfolio.get_open_positions()."""
        from unittest.mock import AsyncMock, patch

        from polymarket_copier.core.risk_manager import Position

        pos = Position(
            position_id="p1",
            market_id="mkt-a",
            token_id="tok-a",
            trader_address="0xwhale",
            entry_price=0.50,
            size_shares=100.0,
            peak_price=0.50,
            side="YES",
            tp_price=0.70,
            sl_price=0.375,
        )

        with patch.object(copier.portfolio, "get_open_positions", new=AsyncMock()) as mock_db:
            await copier.rehydrate_position_cache(open_positions=[pos])
            mock_db.assert_not_called()

        assert "tok-a" in copier._pos_cache
        assert copier._pos_cache["tok-a"][0] is pos

    @pytest.mark.asyncio
    async def test_rehydrate_without_prefetch_queries_db(self, copier):
        """Calling without open_positions= must fall back to the DB query."""
        await copier.handle_trade_event(buy_event(token="tok-b"))
        # Clear in-memory cache to simulate restart state.
        copier._pos_cache.clear()
        await copier.rehydrate_position_cache()
        assert "tok-b" in copier._pos_cache


class TestConcurrentExitLock:
    """C4: per-position lock must prevent two simultaneous exit triggers from
    both placing a SELL order for the same position."""

    @pytest.mark.asyncio
    async def test_concurrent_exit_triggers_place_only_one_sell(self, copier):
        """Two concurrent handle_price_tick calls at the TP level for the same
        position must not both reach _exit_position_locked."""
        import asyncio

        from polymarket_copier.core.monitor import PriceTick

        # Open a position at 0.50; TP is entry + (1−entry)*0.40 = 0.70
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        assert await copier.portfolio.position_count() == 1

        # Count how many times the underlying locked exit logic runs.
        locked_call_count = 0
        original_locked = copier._exit_position_locked

        async def counting_locked(pos, price, reason):
            nonlocal locked_call_count
            locked_call_count += 1
            await original_locked(pos, price, reason)

        copier._exit_position_locked = counting_locked

        # Fire two TP ticks simultaneously.
        tick = PriceTick(token_id="tok-a", price=0.75)
        await asyncio.gather(
            copier.handle_price_tick(tick),
            copier.handle_price_tick(tick),
        )

        assert locked_call_count == 1, (
            f"_exit_position_locked called {locked_call_count} times; "
            "concurrent exit guard should allow exactly one execution"
        )
        assert await copier.portfolio.position_count() == 0, "Position should be closed"

    @pytest.mark.asyncio
    async def test_exit_lock_cleaned_up_after_close(self, copier):
        """_exit_locks dict must be empty after a position is closed so the next
        open on the same token_id starts with a fresh lock."""
        from polymarket_copier.core.monitor import PriceTick

        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        await copier.handle_price_tick(PriceTick(token_id="tok-a", price=0.75))

        # After close the lock entry should have been popped.
        assert await copier.portfolio.position_count() == 0
        assert len(copier._exit_locks) == 0, "_exit_locks not cleaned up after close"

    @pytest.mark.asyncio
    async def test_exit_lock_cleaned_up_when_exit_raises(self, copier):
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        pos = (await copier.portfolio.get_open_positions())[0]

        async def boom(_pos, _price, _reason):
            raise RuntimeError("boom")

        original = copier._exit_position_locked
        copier._exit_position_locked = boom
        try:
            with pytest.raises(RuntimeError):
                await copier._exit_position(pos, 0.75, ExitReason.SOURCE_EXIT)
        finally:
            copier._exit_position_locked = original

        assert len(copier._exit_locks) == 0, "_exit_locks leaked on exception path"

    @pytest.mark.asyncio
    async def test_exit_uses_db_position_size_if_in_memory_mismatch(self, copier):
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        pos = (await copier.portfolio.get_open_positions())[0]
        expected_exit_size_shares = pos.size_shares + 10.0

        copier.portfolio.get_position = AsyncMock(
            return_value=SimpleNamespace(
                position_id=pos.position_id,
                size_shares=expected_exit_size_shares,
            )
        )
        copier.clob.place_order_with_timeout = AsyncMock(
            return_value={"status": "LIVE", "filled_size": 0.0, "avg_price": 0.50}
        )

        await copier._exit_position(pos, 0.75, ExitReason.SOURCE_EXIT)
        assert len(copier._exit_locks) == 0
        exit_order = copier.clob.place_order_with_timeout.await_args.args[0]
        assert exit_order.size_usdc == pytest.approx(expected_exit_size_shares * 0.75)

    @pytest.mark.asyncio
    async def test_partial_exit_keeps_remainder_open_and_tracked(self, copier):
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        pos = (await copier.portfolio.get_open_positions())[0]
        entry_price = pos.entry_price
        initial_shares = pos.size_shares
        initial_exposure = copier.risk.market_exposure(pos.market_id)
        filled_shares = initial_shares / 2
        exit_price = pos.tp_price
        copier.clob.place_order_with_timeout = AsyncMock(
            return_value={"status": "LIVE", "filled_size": filled_shares, "avg_price": exit_price}
        )

        await copier._exit_position(pos, exit_price, ExitReason.TAKE_PROFIT)

        remaining = await copier.portfolio.get_position(pos.position_id)
        assert remaining is not None
        assert remaining.size_shares == pytest.approx(filled_shares)
        assert pos.size_shares == pytest.approx(filled_shares)
        assert copier._pos_cache[pos.token_id] == [pos]
        # DD-03: a half exit releases half of the remaining reserved notional,
        # not fill-mutated entry_price * closed shares.
        assert copier.risk.market_exposure(pos.market_id) == pytest.approx(initial_exposure / 2)
        report = await copier.portfolio.realized_pnl_report()
        assert report["disposals"] == 1
        assert report["net_realized_pnl"] == pytest.approx((exit_price - entry_price) * filled_shares)

        await copier._exit_position(remaining, exit_price, ExitReason.TAKE_PROFIT)

        assert await copier.portfolio.position_count() == 0
        assert pos.token_id not in copier._pos_cache
        report = await copier.portfolio.realized_pnl_report()
        assert report["disposals"] == 2
        assert report["net_realized_pnl"] == pytest.approx((exit_price - entry_price) * initial_shares)
        assert await copier.portfolio.get_trader_pnl(pos.trader_address) == pytest.approx(
            (exit_price - entry_price) * initial_shares
        )


class TestResolvedFeeRateReachesActualFill:
    """The pre-copy edge gate resolves a market-specific fee_rate (CLOB market
    info > Gamma > config default). Prior to this fix, Order never carried it,
    so ClobClient's paper-fill simulator silently reverted to the flat config
    default — a different number than the one the edge gate just approved the
    trade under. These tests pin the fill math to the RESOLVED rate."""

    @pytest.mark.asyncio
    async def test_entry_fill_price_uses_clob_resolved_rate_not_config_default(self, copier, gamma):
        from polymarket_copier.api.clob_client import gross_buy_fill_price

        gamma.get_market_fee_rate = AsyncMock(return_value=0.03)  # e.g. sports
        await copier.handle_trade_event(buy_event(price=0.50))
        positions = await copier.portfolio.get_open_positions()
        assert len(positions) == 1
        slip = copier.config.copy_trading.paper_fill_slippage_pct
        expected = gross_buy_fill_price(0.50, slip, 0.03)
        assert positions[0].entry_price == pytest.approx(expected)
        # Sanity: this must differ from what the flat config default would give.
        default_rate = copier.config.copy_trading.taker_fee_rate()
        assert expected != pytest.approx(gross_buy_fill_price(0.50, slip, default_rate))

    @pytest.mark.asyncio
    async def test_exit_fill_price_resolves_fee_rate_fresh(self, copier, gamma):
        from polymarket_copier.core.risk_manager import ExitReason
        from polymarket_copier.core.monitor import PriceTick

        gamma.get_market_fee_rate = AsyncMock(return_value=0.03)
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        pos = (await copier.portfolio.get_open_positions())[0]

        # A different rate is authoritative by exit time (e.g. CLOB updated it).
        # Swapping the mock (rather than mutating return_value) means its
        # await_count only reflects calls made AFTER this point — a >=1 here
        # proves the exit path re-resolved the rate rather than reusing a
        # value cached from entry.
        gamma.get_market_fee_rate = AsyncMock(return_value=0.05)
        await copier._exit_position(pos, pos.tp_price, ExitReason.TAKE_PROFIT)

        assert await copier.portfolio.position_count() == 0  # closed, not stuck open
        assert gamma.get_market_fee_rate.await_count >= 1

    @pytest.mark.asyncio
    async def test_invalid_fee_rate_at_exit_falls_back_to_config_default(self, copier, gamma):
        from polymarket_copier.core.risk_manager import ExitReason

        gamma.get_market_fee_rate = AsyncMock(return_value=0.03)
        await copier.handle_trade_event(buy_event(price=0.50, token="tok-a"))
        pos = (await copier.portfolio.get_open_positions())[0]

        gamma.get_market_fee_rate = AsyncMock(return_value=None)  # unavailable at exit
        await copier._exit_position(pos, pos.tp_price, ExitReason.TAKE_PROFIT)
        assert await copier.portfolio.position_count() == 0  # did not error out on a missing rate


class TestReservedNotionalAccounting:
    """DD-03: exposure stays tied to the pre-fill reservation across fill
    mutation, partials, and the final close."""

    @pytest.mark.asyncio
    async def test_paper_fill_above_quote_full_close_restores_zero_exposure(self, copier):
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0))
        pos = (await copier.portfolio.get_open_positions())[0]
        reserved = pos.reserved_usdc
        assert reserved is not None
        await copier._exit_position(pos, pos.tp_price, ExitReason.TAKE_PROFIT)
        assert await copier.portfolio.position_count() == 0
        assert copier.risk.market_exposure("mkt-a") == pytest.approx(0.0)
        assert copier.risk.trader_exposure("0xwhale") == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_fill_below_quote_full_close_leaves_no_reservation(self, copier):
        intended = 50.0 / gross_buy_fill_price(0.50, 0.005, 0.08)
        copier.clob.place_order = AsyncMock(return_value={"status": "LIVE", "filled_size": intended, "avg_price": 0.45})
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-below"))
        pos = (await copier.portfolio.get_open_positions())[0]
        assert pos.entry_price == pytest.approx(0.45)
        reserved = pos.reserved_usdc
        assert reserved is not None
        await copier._exit_position(pos, 0.50, ExitReason.TAKE_PROFIT)
        assert copier.risk.market_exposure("mkt-below") == pytest.approx(0.0)
        assert copier.risk.trader_exposure("0xwhale") == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_fill_above_quote_does_not_consume_sibling_reservation(self, copier):
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-sib", token="tok-1"))
        first = (await copier.portfolio.get_open_positions())[0]
        first_reserved = first.reserved_usdc
        copier.clob.place_order = AsyncMock(
            return_value={
                "status": "LIVE",
                "filled_size": first.size_shares,
                "avg_price": 0.62,
            }
        )
        await copier.handle_trade_event(
            buy_event(price=0.50, size=100.0, market="mkt-sib", token="tok-2", wallet="0xwhale")
        )
        positions = await copier.portfolio.get_positions_by_token("tok-2")
        second = positions[0]
        assert second.entry_price == pytest.approx(0.62)
        assert copier.risk.market_exposure("mkt-sib") == pytest.approx(float(first_reserved + second.reserved_usdc))
        await copier._exit_position(second, 0.70, ExitReason.TAKE_PROFIT)
        assert copier.risk.market_exposure("mkt-sib") == pytest.approx(float(first_reserved))
        await copier._exit_position(first, 0.70, ExitReason.TAKE_PROFIT)
        assert copier.risk.market_exposure("mkt-sib") == pytest.approx(0.0)

    @pytest.mark.asyncio
    async def test_partial_entry_partial_exit_then_final_exit_clears_reservation(self, copier):
        intended = 50.0 / gross_buy_fill_price(0.50, 0.005, 0.08)
        filled = intended * 0.4
        copier.clob.place_order = AsyncMock(return_value={"status": "LIVE", "filled_size": filled, "avg_price": 0.50})
        await copier.handle_trade_event(buy_event(price=0.50, size=100.0, market="mkt-part"))
        pos = (await copier.portfolio.get_open_positions())[0]
        reserved_after_entry = pos.reserved_usdc
        assert reserved_after_entry is not None
        assert copier.risk.market_exposure("mkt-part") == pytest.approx(float(reserved_after_entry))

        half = pos.size_shares / 2
        copier.clob.place_order = AsyncMock(
            return_value={"status": "LIVE", "filled_size": half, "avg_price": pos.tp_price}
        )
        copier.clob.place_order_with_timeout = AsyncMock(
            return_value={"status": "LIVE", "filled_size": half, "avg_price": pos.tp_price}
        )
        await copier._exit_position(pos, pos.tp_price, ExitReason.TAKE_PROFIT)
        remaining = await copier.portfolio.get_position(pos.position_id)
        assert remaining is not None
        assert remaining.reserved_usdc == reserved_after_entry / 2
        assert copier.risk.market_exposure("mkt-part") == pytest.approx(float(reserved_after_entry / 2))

        copier.clob.place_order = AsyncMock(
            return_value={"status": "LIVE", "filled_size": remaining.size_shares, "avg_price": remaining.tp_price}
        )
        copier.clob.place_order_with_timeout = AsyncMock(
            return_value={"status": "LIVE", "filled_size": remaining.size_shares, "avg_price": remaining.tp_price}
        )
        await copier._exit_position(remaining, remaining.tp_price, ExitReason.TAKE_PROFIT)
        assert await copier.portfolio.position_count() == 0
        assert copier.risk.market_exposure("mkt-part") == pytest.approx(0.0)
        assert copier.risk.trader_exposure("0xwhale") == pytest.approx(0.0)
