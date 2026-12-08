"""Paper close must sell once and commit the position row with its disposal.

Issue #168: a price tick can close a position while a sweep is still awaiting
its quote, and the sweep then submits a second paper SELL. Separately, a peer
writer on the shared SQLite connection can commit the position update before
the tax-lot insert, so another connection observes a closed row with zero
disposals.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from polymarket_copier.api.clob_client import ClobClient
from polymarket_copier.config import AppConfig
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.monitor import PriceTick, TradeEvent, TradeMonitor, TradeType
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import ExitReason, RiskConfig, RiskManager
from polymarket_copier.models.types import Market


def _read_position_state(db_path: Path, position_id: str) -> dict:
    """Read committed position and disposal rows from a second connection."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            "SELECT status, size_shares FROM positions WHERE position_id=?",
            (position_id,),
        ).fetchone()
        lots = conn.execute(
            "SELECT shares FROM realized_lots WHERE position_id=? ORDER BY lot_id",
            (position_id,),
        ).fetchall()
        return {
            "status": None if row is None else row[0],
            "size_shares": None if row is None else row[1],
            "disposals": len(lots),
            "lot_shares": [lot[0] for lot in lots],
        }
    finally:
        conn.close()


async def _position(rm: RiskManager, position_id: str, *, size: float = 100.0, entry: float = 0.5):
    return await rm.build_position(
        position_id=position_id,
        market_id="mkt-a",
        token_id="tok-a",
        trader_address="0xtrader",
        entry_price=entry,
        size_shares=size,
    )


class TestPaperExitSubmitsOneSell:
    """Overlapping paper exits share the exit lock, which does not cover a sweep
    still awaiting a quote. The locked path must see that the row is still open
    before it submits a paper SELL (issue #168)."""

    @pytest.fixture
    def config(self) -> AppConfig:
        return AppConfig(mode="paper", bankroll=10_000)

    @pytest.fixture
    async def portfolio(self, tmp_path):
        pm = PortfolioManager(db_path=str(tmp_path / "paper_close.db"))
        await pm.init()
        yield pm
        await pm.close()

    @pytest.fixture
    def gamma(self):
        client = AsyncMock()
        client.get_market = AsyncMock(
            return_value=Market(
                condition_id="mkt-a",
                question="Q?",
                volume_24h=50_000,
                active=True,
                resolve_time=None,
            )
        )
        client.get_market_price = AsyncMock(return_value=0.50)
        client.get_market_fee_rate = AsyncMock(return_value=None)
        return client

    @pytest.fixture
    def copier(self, config, portfolio, gamma):
        risk = RiskManager(config=RiskConfig(), bankroll=config.bankroll)
        return CopyTrader(risk, portfolio, ClobClient(config), gamma, config)

    async def _open(self, copier: CopyTrader, wallet: str = "0xwhale"):
        await copier.handle_trade_event(
            TradeEvent(
                event_id=f"e-open-{wallet}",
                wallet_address=wallet,
                market_id="mkt-a",
                token_id="tok-a",
                outcome_label="Yes",
                trade_type=TradeType.BUY,
                price=0.50,
                size_usdc=100.0,
                timestamp=time.time(),
                transaction_hash="0xhash",
            )
        )
        positions = await copier.portfolio.get_open_positions()
        (position,) = [pos for pos in positions if pos.trader_address == wallet]
        return position

    def _count_sells(self, copier: CopyTrader) -> list:
        sells: list = []
        place_order = copier.clob.place_order

        async def _place(order, *args, **kwargs):
            if order.side == "SELL":
                sells.append(order)
            return await place_order(order, *args, **kwargs)

        copier.clob.place_order = _place
        return sells

    async def test_missing_ws_price_keeps_paper_position_open(self, copier):
        pos = await self._open(copier)
        monitor = TradeMonitor(["0xwhale"], on_trade=copier.handle_trade_event, on_price=copier.handle_price_tick)
        monitor.subscribe_token(pos.token_id)

        await monitor._handle_ws_message(json.dumps({"event_type": "last_trade_price", "asset_id": pos.token_id}))

        assert await copier.portfolio.is_position_open(pos.position_id)

    async def test_ws_keeps_price_coverage_until_last_shared_token_position_closes(self, copier):
        monitor = TradeMonitor(["0xwhale"], on_trade=copier.handle_trade_event, on_price=copier.handle_price_tick)
        copier.monitor = monitor
        first = await self._open(copier)
        second = await self._open(copier, "0xsibling")
        await copier.handle_trade_event(
            TradeEvent(
                event_id="e-sell-whale",
                wallet_address=first.trader_address,
                market_id=first.market_id,
                token_id=first.token_id,
                outcome_label="Yes",
                trade_type=TradeType.SELL,
                price=0.50,
                size_usdc=100.0,
                timestamp=time.time(),
                transaction_hash="0xsell",
            )
        )
        assert not await copier.portfolio.is_position_open(first.position_id)
        assert await copier.portfolio.is_position_open(second.position_id)

        await monitor._handle_ws_message(
            json.dumps({"event_type": "last_trade_price", "asset_id": second.token_id, "price": "0.90"})
        )

        assert not await copier.portfolio.is_position_open(second.position_id)
        assert second.token_id not in monitor._subscribed_tokens

    @pytest.mark.parametrize("fail_at", ["insert", "commit"])
    async def test_failed_paper_entry_does_not_keep_token_routed(self, copier, monkeypatch, fail_at):
        monitor = TradeMonitor(["0xwhale"], on_trade=copier.handle_trade_event, on_price=copier.handle_price_tick)
        copier.monitor = monitor
        first = await self._open(copier)
        portfolio = copier.portfolio
        exposure = copier.risk.market_exposure(first.market_id)
        db = portfolio._db
        assert db is not None

        async def reject_commit():
            raise sqlite3.OperationalError("paper entry rejected")

        with monkeypatch.context() as patch:
            if fail_at == "insert":
                await db.execute(
                    "CREATE TRIGGER reject_sibling BEFORE INSERT ON positions WHEN NEW.trader_address = '0xsibling' "
                    "BEGIN SELECT RAISE(ABORT, 'paper entry rejected'); END"
                )
            else:
                patch.setattr(db, "commit", reject_commit)
            with pytest.raises(sqlite3.Error, match="paper entry rejected"):
                await self._open(copier, "0xsibling")

        assert await portfolio.position_count() == 1
        assert copier.risk.market_exposure(first.market_id) == pytest.approx(exposure)

        await monitor._handle_ws_message(
            json.dumps({"event_type": "last_trade_price", "asset_id": first.token_id, "price": "0.90"})
        )
        assert await portfolio.position_count() == 0
        assert first.token_id not in monitor._subscribed_tokens

    async def test_overlapping_sweep_and_tick_place_one_paper_sell(self, copier):
        """A sweep that already loaded the open row, then waits on a quote, must
        not sell again after a tick closes that row. Fails on main: the quote
        returns into a second simulated SELL while SQLite keeps one disposal."""
        pos = await self._open(copier)
        sells = self._count_sells(copier)
        exit_price = pos.sl_price
        quote_started = asyncio.Event()
        release_quote = asyncio.Event()

        async def get_market_price(_token_id: str) -> float:
            quote_started.set()
            await release_quote.wait()
            return exit_price

        copier.gamma.get_market_price = get_market_price
        sweep = asyncio.create_task(copier.check_all_exits())
        await quote_started.wait()

        await copier.handle_price_tick(PriceTick(token_id=pos.token_id, price=exit_price))
        assert len(sells) == 1

        release_quote.set()
        await sweep

        assert len(sells) == 1
        assert await copier.portfolio.position_count() == 0
        report = await copier.portfolio.realized_pnl_report()
        assert report["disposals"] == 1
        # Historical lookup still returns the closed row.
        assert await copier.portfolio.get_position(pos.position_id) is not None
        assert pos.token_id not in copier._pos_cache

    async def test_stale_position_after_full_close_does_not_sell_again(self, copier):
        """A caller that still holds the pre-close object (the sweep's copy once
        its quote arrives) must not submit another paper SELL."""
        pos = await self._open(copier)
        sells = self._count_sells(copier)
        exit_price = pos.sl_price

        await copier._exit_position(pos, exit_price, ExitReason.STOP_LOSS)
        await copier._exit_position(pos, exit_price, ExitReason.STOP_LOSS)

        assert len(sells) == 1
        assert (await copier.portfolio.realized_pnl_report())["disposals"] == 1
        assert await copier.portfolio.get_position(pos.position_id) is not None

    async def test_partial_fill_sells_only_the_remaining_shares(self, copier):
        """A later paper exit must size itself to the shares still open, not the
        pre-fill size cached by an overlapping caller."""
        pos = await self._open(copier)
        initial_shares = pos.size_shares
        filled_shares = initial_shares * 0.25
        exit_price = pos.tp_price
        await copier.portfolio.close_position(
            pos.position_id,
            exit_price,
            ExitReason.TAKE_PROFIT,
            filled_shares=filled_shares,
        )
        remainder = initial_shares - filled_shares
        # The cached object still carries the pre-fill size, as a sweep's copy would.
        assert pos.size_shares == initial_shares

        sells = self._count_sells(copier)
        await copier._exit_position(pos, exit_price, ExitReason.TAKE_PROFIT)

        assert len(sells) == 1
        assert sells[0].size_usdc == pytest.approx(exit_price * remainder)
        assert pos.size_shares == remainder
        assert await copier.portfolio.position_count() == 0
        cursor = await copier.portfolio._db.execute(
            "SELECT shares FROM realized_lots WHERE position_id=? ORDER BY lot_id",
            (pos.position_id,),
        )
        assert [row[0] for row in await cursor.fetchall()] == [filled_shares, remainder]


class TestLiveExitSubmitsOneSell:
    """The open-row recheck is not paper-only. A live sweep that resumes after a
    tick has closed the row must not submit a second SELL (issue #179). The
    CLOB here is a fake: it records the order and reports a full fill. This
    does not start live trading."""

    @pytest.fixture
    async def portfolio(self, tmp_path):
        pm = PortfolioManager(db_path=str(tmp_path / "live_close.db"))
        await pm.init()
        yield pm
        await pm.close()

    async def test_overlapping_sweep_and_tick_place_one_live_sell(self, portfolio):
        """Same overlap as the paper test, with mode live and a fake CLOB fill."""
        config = AppConfig(mode="live", bankroll=10_000)
        gamma = AsyncMock()
        gamma.get_market_fee_rate = AsyncMock(return_value=None)
        risk = RiskManager(config=RiskConfig(), bankroll=config.bankroll)
        copier = CopyTrader(risk, portfolio, ClobClient(config), gamma, config)
        pos = await risk.build_position(
            position_id="live-1",
            market_id="mkt-a",
            token_id="tok-a",
            trader_address="0xtrader",
            entry_price=0.50,
            size_shares=100.0,
        )
        await portfolio.open_position(pos, mode="live")
        await copier.rehydrate_position_cache()

        sells: list = []

        async def place_order_with_timeout(order, *args, **kwargs):
            sells.append(order)
            shares = order.size_usdc / order.price
            return {"filled_size": shares, "avg_price": order.price}

        copier.clob.place_order_with_timeout = place_order_with_timeout
        exit_price = pos.sl_price
        quote_started = asyncio.Event()
        release_quote = asyncio.Event()

        async def get_market_price(_token_id: str) -> float:
            quote_started.set()
            await release_quote.wait()
            return exit_price

        copier.gamma.get_market_price = get_market_price
        sweep = asyncio.create_task(copier.check_all_exits())
        await quote_started.wait()

        await copier.handle_price_tick(PriceTick(token_id=pos.token_id, price=exit_price))
        assert len(sells) == 1

        release_quote.set()
        await sweep

        assert len(sells) == 1
        assert await portfolio.position_count() == 0
        assert (await portfolio.realized_pnl_report())["disposals"] == 1


class TestCloseTransactionIsolation:
    """The position update and its tax-lot insert commit together. A second
    connection may see the original open row or the closed row plus its
    disposal, never a closed row with zero disposals (issue #168 / DD-11)."""

    @pytest.fixture
    def rm(self) -> RiskManager:
        return RiskManager(config=RiskConfig(max_trader_allocation=1.0), bankroll=10_000.0)

    async def test_partial_fill_keeps_the_exact_share_remainder(self, tmp_path, rm):
        db_path = tmp_path / "partial.db"
        pm = PortfolioManager(str(db_path))
        await pm.init()
        try:
            size = 10.0
            filled = 3.25
            entry = 0.5
            exit_price = 0.6
            pos = await _position(rm, "p-partial", size=size, entry=entry)
            await pm.open_position(pos)

            pnl = await pm.close_position(pos.position_id, exit_price, ExitReason.TAKE_PROFIT, filled_shares=filled)

            assert pnl == pytest.approx((exit_price - entry) * filled)
            state = await asyncio.to_thread(_read_position_state, db_path, pos.position_id)
            assert state["status"] == "open"
            assert state["size_shares"] == size - filled
            assert state["disposals"] == 1
            assert state["lot_shares"] == [filled]
            stored = await pm.get_position(pos.position_id)
            assert stored is not None
            assert stored.size_shares == size - filled

            remainder = size - filled
            rest = await pm.close_position(
                pos.position_id,
                exit_price,
                ExitReason.TAKE_PROFIT,
                filled_shares=remainder,
            )
            assert rest == pytest.approx((exit_price - entry) * remainder)
            final = await asyncio.to_thread(_read_position_state, db_path, pos.position_id)
            assert final["status"] == "closed"
            assert final["disposals"] == 2
            assert final["lot_shares"] == [filled, remainder]
            assert await pm.get_position(pos.position_id) is not None
        finally:
            await pm.close()

    async def test_peer_writer_cannot_publish_a_closed_row_without_a_disposal(self, tmp_path, rm):
        """batch_update_peak_prices commits the shared connection. If it runs
        after the close UPDATE and before the lot INSERT, a second connection
        used to observe status='closed' with zero disposals."""
        db_path = tmp_path / "peer.db"
        pm = PortfolioManager(str(db_path))
        await pm.init()
        try:
            pos = await _position(rm, "p-peer")
            await pm.open_position(pos)
            db = pm._db
            assert db is not None
            original_execute = db.execute
            observations: list[dict] = []
            peer: asyncio.Task | None = None
            armed = True

            async def execute(sql, parameters=None):
                nonlocal peer, armed
                cursor = await original_execute(sql, parameters)
                if armed and "status='closed'" in sql:
                    armed = False
                    # The peer commit is a thread hop on the shared connection.
                    # Give it one bounded wait so the unfixed code publishes the
                    # closed row; a peer blocked on the write lock hits the bound
                    # and must leave that row uncommitted. 0.1s is the cap, not a sleep.
                    peer = asyncio.create_task(pm.batch_update_peak_prices({pos.position_id: 0.42}))
                    await asyncio.wait({peer}, timeout=0.1)
                    observations.append(await asyncio.to_thread(_read_position_state, db_path, pos.position_id))
                return cursor

            db.execute = execute  # type: ignore[method-assign]
            try:
                pnl = await pm.close_position(pos.position_id, 0.6, ExitReason.TAKE_PROFIT)
            finally:
                db.execute = original_execute  # type: ignore[method-assign]

            if peer is not None:
                await peer
            assert pnl == pytest.approx(10.0)
            assert observations, "close did not update the position row"
            assert observations[0]["status"] == "open"
            assert observations[0]["disposals"] == 0
            final = await asyncio.to_thread(_read_position_state, db_path, pos.position_id)
            assert final["status"] == "closed"
            assert final["disposals"] == 1
            assert await pm.get_position(pos.position_id) is not None
            assert await pm.position_count() == 0
        finally:
            await pm.close()

    async def test_failed_disposal_insert_rolls_back_before_a_peer_can_commit(self, tmp_path, rm):
        """A failed lot insert must undo the position update. The next writer
        commits this connection; it must not persist a closed row with no disposal."""
        db_path = tmp_path / "rollback.db"
        pm = PortfolioManager(str(db_path))
        await pm.init()
        try:
            pos = await _position(rm, "p-rollback")
            await pm.open_position(pos)
            db = pm._db
            assert db is not None
            original_execute = db.execute

            async def execute(sql, parameters=None):
                if "INSERT INTO realized_lots" in sql:
                    raise RuntimeError("lot insert failed")
                return await original_execute(sql, parameters)

            db.execute = execute  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="lot insert failed"):
                    await pm.close_position(pos.position_id, 0.6, ExitReason.TAKE_PROFIT)
            finally:
                db.execute = original_execute  # type: ignore[method-assign]

            await pm.update_peak_price(pos.position_id, 0.33)
            state = await asyncio.to_thread(_read_position_state, db_path, pos.position_id)
            assert state["status"] == "open"
            assert state["disposals"] == 0
            assert state["size_shares"] == 100.0
            assert await pm.position_count() == 1

            pnl = await pm.close_position(pos.position_id, 0.6, ExitReason.TAKE_PROFIT)
            assert pnl == pytest.approx(10.0)
            final = await asyncio.to_thread(_read_position_state, db_path, pos.position_id)
            assert final["status"] == "closed"
            assert final["disposals"] == 1
            assert final["lot_shares"] == [100.0]
        finally:
            await pm.close()
