"""Tests for startup preflight behavior in main.py."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from polymarket_copier.config import AppConfig, ConfigError
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import ExitReason, RiskConfig, RiskManager
from polymarket_copier.main import (
    POLYMARKET_GEOBLOCK_URL,
    _enforce_live_geoblock_preflight,
    _install_shutdown_handlers,
    enforce_forward_paper_gate,
    run_bot,
)
from tests.conftest import FakeSession


@pytest.fixture
def logger():
    return SimpleNamespace(info=lambda *args, **kwargs: None, log=lambda *args, **kwargs: None)


@pytest.mark.asyncio
async def test_geoblock_preflight_skips_paper_mode(logger):
    session = FakeSession({"blocked": True, "country": "US", "region": "GA"})

    await _enforce_live_geoblock_preflight(AppConfig(mode="paper"), session, logger)

    assert session.urls == []


@pytest.mark.asyncio
async def test_geoblock_preflight_passes_allowed_live_region(logger):
    session = FakeSession({"blocked": False, "country": "IE", "region": ""})

    await _enforce_live_geoblock_preflight(AppConfig(mode="live"), session, logger)

    assert session.urls == [POLYMARKET_GEOBLOCK_URL]


@pytest.mark.asyncio
async def test_geoblock_preflight_blocks_live_region(logger):
    session = FakeSession({"blocked": True, "country": "US", "region": "GA"})

    with pytest.raises(ConfigError, match="US-GA"):
        await _enforce_live_geoblock_preflight(AppConfig(mode="live"), session, logger)


@pytest.mark.asyncio
async def test_geoblock_preflight_fails_closed_on_invalid_response(logger):
    session = FakeSession({"country": "US"})

    with pytest.raises(ConfigError, match="invalid response"):
        await _enforce_live_geoblock_preflight(AppConfig(mode="live"), session, logger)


@pytest.mark.asyncio
async def test_geoblock_preflight_fails_closed_on_request_error(logger):
    session = FakeSession(enter_exc=TimeoutError("slow"))

    with pytest.raises(ConfigError, match="failed"):
        await _enforce_live_geoblock_preflight(AppConfig(mode="live"), session, logger)


@pytest.mark.asyncio
async def test_cli_live_override_revalidates_live_credentials(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("mode: paper\n")
    monkeypatch.delenv("POLY_PRIVATE_KEY", raising=False)

    with pytest.raises(ConfigError, match="POLY_PRIVATE_KEY required"):
        await run_bot(config_path=str(config_file), mode="live")


def test_install_shutdown_handlers_falls_back_when_add_signal_handler_missing(monkeypatch):
    """Windows ProactorEventLoop raises NotImplementedError — must not crash."""
    calls: list[str] = []

    class _Loop:
        def add_signal_handler(self, sig, callback):  # noqa: ARG002
            raise NotImplementedError("not supported on this platform")

    import signal as signal_mod

    registered: list[int] = []

    def _fake_signal(sig, handler):  # noqa: ARG002
        registered.append(sig)
        return None

    monkeypatch.setattr(signal_mod, "signal", _fake_signal)
    _install_shutdown_handlers(_Loop(), lambda: calls.append("stop"))

    assert signal_mod.SIGINT in registered
    # SIGTERM may or may not be registered depending on platform; at least one ok.
    assert registered


@pytest.mark.asyncio
async def test_live_mode_refuses_unsupported_clob_v1(monkeypatch):
    monkeypatch.setattr("polymarket_copier.main.load_config", lambda **_: AppConfig(mode="live"))

    with pytest.raises(ConfigError, match="unsupported Polymarket CLOB V1"):
        await run_bot()


class TestForwardPaperGate:
    @pytest.fixture
    async def portfolio(self, tmp_path):
        pm = PortfolioManager(db_path=str(tmp_path / "gate_test.db"))
        await pm.init()
        yield pm
        await pm.close()

    async def _close_paper_trades(self, portfolio, n: int, exit_price: float):
        rm = RiskManager(config=RiskConfig(max_trader_allocation=1.0), bankroll=10_000.0)
        for i in range(n):
            pos = await rm.build_position(
                position_id=f"p{i}",
                market_id=f"m{i}",
                token_id=f"t{i}",
                trader_address="0xw",
                entry_price=0.50,
                size_shares=100.0,
            )
            await portfolio.open_position(pos, mode="paper")
            await portfolio.close_position(pos.position_id, exit_price, ExitReason.TAKE_PROFIT)

    @pytest.mark.asyncio
    async def test_paper_mode_never_gated(self, portfolio, logger):
        config = AppConfig(mode="paper")
        await enforce_forward_paper_gate(config, portfolio, logger)  # no raise

    @pytest.mark.asyncio
    async def test_live_with_no_evidence_refused(self, portfolio, logger):
        config = AppConfig(mode="live")
        with pytest.raises(ConfigError, match="Forward-paper gate"):
            await enforce_forward_paper_gate(config, portfolio, logger)

    @pytest.mark.asyncio
    async def test_live_with_enough_profitable_paper_trades_passes(self, portfolio, logger):
        config = AppConfig(mode="live", forward_paper_min_trades=3)
        await self._close_paper_trades(portfolio, 3, exit_price=0.60)  # +$10 each
        await enforce_forward_paper_gate(config, portfolio, logger)  # no raise

    @pytest.mark.asyncio
    async def test_live_with_losing_paper_record_refused(self, portfolio, logger):
        config = AppConfig(mode="live", forward_paper_min_trades=3)
        await self._close_paper_trades(portfolio, 3, exit_price=0.40)  # -$10 each
        with pytest.raises(ConfigError, match="Forward-paper gate"):
            await enforce_forward_paper_gate(config, portfolio, logger)

    @pytest.mark.asyncio
    async def test_disabled_gate_passes_with_no_evidence(self, portfolio, logger):
        config = AppConfig(mode="live", forward_paper_gate_enabled=False)
        await enforce_forward_paper_gate(config, portfolio, logger)  # no raise


class TestRiskConfigWiring:
    """A RiskManagementConfig field silently no-ops at its dataclass default
    unless hand-wired into run_bot's RiskConfig(...) construction (CLAUDE.md
    "unwired field" rule; drawdown_stop_pct shipped unwired until PR that added
    this class). Guards every shared field, not just the one that regressed."""

    def test_every_shared_risk_field_is_wired_in_run_bot(self):
        import dataclasses
        import inspect

        from polymarket_copier.config import RiskManagementConfig

        src = inspect.getsource(run_bot)
        shared = {f.name for f in dataclasses.fields(RiskConfig)} & set(RiskManagementConfig.model_fields)
        missing = [n for n in sorted(shared) if f"{n}=config.risk_management.{n}" not in src]
        assert missing == [], f"RiskConfig fields not wired from config.risk_management in run_bot: {missing}"

    def test_drawdown_stop_dataclass_default_matches_pydantic_default(self):
        assert RiskConfig().drawdown_stop_pct == AppConfig().risk_management.drawdown_stop_pct


class TestBotShutdown:
    async def test_signal_joins_sibling_loops_before_closing_database(self, tmp_path, monkeypatch):
        """Paper-mode shutdown must not leave loops using already-closed resources."""
        monkeypatch.chdir(tmp_path)
        config = AppConfig(mode="paper")
        monkeypatch.setattr("polymarket_copier.main.load_config", lambda **_: config)
        mock_logger = MagicMock()
        monkeypatch.setattr("polymarket_copier.main.setup_logger", lambda **_: mock_logger)
        trader = SimpleNamespace(stats=SimpleNamespace(address="0xabc", win_rate=0.6, mean_pnl=0.1), score=1, rank=1)
        tracker = MagicMock(top_traders=[trader])
        tracker.refresh = AsyncMock(return_value=[trader])
        tracker.top_wallet_addresses.return_value = ["0xabc"]
        tracker.last_refresh.return_value = 0
        monkeypatch.setattr("polymarket_copier.main.TrackerClient", lambda **_: tracker)
        clob = MagicMock(preload_credentials=AsyncMock(), close=AsyncMock())
        monkeypatch.setattr("polymarket_copier.main.ClobClient", lambda _: clob)
        copier = MagicMock(
            rehydrate_position_cache=AsyncMock(),
            check_all_exits=AsyncMock(),
            check_trader_demotion=AsyncMock(return_value=[]),
        )
        copier.is_demoted.return_value = False
        monkeypatch.setattr("polymarket_copier.main.CopyTrader", lambda *args: copier)
        stop = asyncio.Event()
        signal_callback = None

        def install(loop, callback):
            nonlocal signal_callback
            signal_callback = callback

        async def monitor_run():
            asyncio.get_running_loop().call_soon(signal_callback)
            await stop.wait()
            # Real TradeMonitor.stop cancels its child tasks; gather propagates this.
            raise asyncio.CancelledError

        monitor = MagicMock(run=monitor_run, stop=AsyncMock(side_effect=stop.set))
        monkeypatch.setattr("polymarket_copier.main.TradeMonitor", lambda **_: monitor)
        monkeypatch.setattr("polymarket_copier.main._install_shutdown_handlers", install)
        pm = PortfolioManager(str(tmp_path / "shutdown.db"))
        original_close = pm.close
        baseline_tasks = asyncio.all_tasks()
        pending_at_close = []

        async def close():
            pending_at_close.extend(
                task.get_coro().__qualname__
                for task in asyncio.all_tasks() - baseline_tasks
                if task is not asyncio.current_task()
            )
            await original_close()

        monkeypatch.setattr(pm, "close", close)
        monkeypatch.setattr("polymarket_copier.main.PortfolioManager", lambda **_: pm)
        try:
            await asyncio.wait_for(run_bot(mode="paper"), timeout=1)
            assert pending_at_close == []
            clob.close.assert_awaited_once()
            assert copier.check_all_exits.await_count == 1
            # Code-scanning #25: gather-level CancelledError must be logged, not bare-pass.
            mock_logger.debug.assert_called()
            assert mock_logger.debug.call_args.kwargs.get("exc_info") is True
        finally:
            remaining = asyncio.all_tasks() - baseline_tasks
            for task in remaining:
                task.cancel()
            await asyncio.gather(*remaining, return_exceptions=True)
            await original_close()


@pytest.mark.parametrize("status", [200, 503])
async def test_discovery_without_wallets_still_supervises_open_lot(tmp_path, monkeypatch, status):
    from polymarket_copier.core.monitor import TradeMonitor

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("polymarket_copier.main.load_config", lambda **_: AppConfig(mode="paper"))
    store = PortfolioManager("data/positions.db")
    await store.init()
    risk = RiskManager(RiskConfig(), 500)
    lot = await risk.build_position("paper-lot", "condition", "outcome", "demo", 0.5, 1)
    await store.open_position(lot)
    await store.close()
    session = FakeSession({"data": [], "pagination": {"next_cursor": None}}, status=status)
    session.closed = False
    session.close = AsyncMock()
    monkeypatch.setattr("polymarket_copier.main.aiohttp.ClientSession", lambda **_: session)
    monkeypatch.setattr("polymarket_copier.main.aiohttp.TCPConnector", MagicMock())
    monkeypatch.setattr("polymarket_copier.main._install_shutdown_handlers", lambda *_: None)
    observed = []

    async def observe(monitor):
        observed.append((list(monitor._wallets), set(monitor._subscribed_tokens)))
        raise asyncio.CancelledError

    monkeypatch.setattr(TradeMonitor, "run", observe)
    await asyncio.wait_for(run_bot(mode="paper"), timeout=3)
    assert observed == [([], {"outcome"})]
    session.close.assert_awaited_once()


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


class TestStartupDemotionRecompute:
    """Startup reseeds demotion from SQLite before the first poll."""

    async def _run_until_first_poll(self, tmp_path, monkeypatch, wallets: list[str]):
        from polymarket_copier.core.monitor import TradeMonitor

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("polymarket_copier.main.load_config", lambda **_: AppConfig(mode="paper"))
        traders = [
            SimpleNamespace(stats=SimpleNamespace(address=addr, win_rate=0.6, mean_pnl=0.1), score=1, rank=i + 1)
            for i, addr in enumerate(wallets)
        ]
        tracker = MagicMock(top_traders=traders)
        tracker.refresh = AsyncMock(return_value=traders)
        tracker.top_wallet_addresses.return_value = list(wallets)
        tracker.last_refresh.return_value = 0
        monkeypatch.setattr("polymarket_copier.main.TrackerClient", lambda **_: tracker)
        session = FakeSession({"data": [], "pagination": {"next_cursor": None}})
        session.closed = False
        session.close = AsyncMock()
        monkeypatch.setattr("polymarket_copier.main.aiohttp.ClientSession", lambda **_: session)
        monkeypatch.setattr("polymarket_copier.main.aiohttp.TCPConnector", MagicMock())
        monkeypatch.setattr("polymarket_copier.main._install_shutdown_handlers", lambda *_: None)

        captured: dict[str, object] = {}
        real_copy_trader = CopyTrader

        def _capture_copier(*args, **kwargs):
            inst = real_copy_trader(*args, **kwargs)
            captured["copier"] = inst
            return inst

        monkeypatch.setattr("polymarket_copier.main.CopyTrader", _capture_copier)
        observed = []

        async def observe(monitor):
            copier = captured["copier"]
            observed.append(
                {
                    "wallets": list(monitor._wallets),
                    "priors": dict(copier._tracker_win_rates),
                    "demoted": set(copier._demoted_traders),
                }
            )
            raise asyncio.CancelledError

        monkeypatch.setattr(TradeMonitor, "run", observe)
        await asyncio.wait_for(run_bot(mode="paper"), timeout=3)
        assert observed, "monitor.run was not reached"
        return observed[0]

    async def test_startup_redemotes_underperforming_wallet_before_first_poll(self, tmp_path, monkeypatch):
        store = PortfolioManager(str(tmp_path / "data" / "positions.db"))
        (tmp_path / "data").mkdir()
        await store.init()
        risk = RiskManager(RiskConfig(max_trader_allocation=1.0, max_total_exposure_pct=1.0), 10_000)
        await _seed_closed_copies(store, risk, "0xweak", 10, 0.40, "weak")
        await store.close()

        observed = await self._run_until_first_poll(tmp_path, monkeypatch, ["0xweak", "0xkeep"])

        assert observed["wallets"] == ["0xkeep"]
        assert "0xweak" in observed["demoted"]
        assert "0xweak" not in observed["priors"]
        assert "0xkeep" in observed["priors"]

    async def test_startup_does_not_demote_below_min_sample_or_above_threshold(self, tmp_path, monkeypatch):
        store = PortfolioManager(str(tmp_path / "data" / "positions.db"))
        (tmp_path / "data").mkdir()
        await store.init()
        risk = RiskManager(RiskConfig(max_trader_allocation=1.0, max_total_exposure_pct=1.0), 10_000)
        await _seed_closed_copies(store, risk, "0xsmall", 9, 0.40, "small")
        await _seed_closed_copies(store, risk, "0xgood", 10, 0.60, "good")
        await store.close()

        observed = await self._run_until_first_poll(tmp_path, monkeypatch, ["0xsmall", "0xgood"])

        assert observed["wallets"] == ["0xsmall", "0xgood"]
        assert observed["demoted"] == set()
        assert "0xsmall" in observed["priors"]
        assert "0xgood" in observed["priors"]

    async def test_startup_does_not_redemote_wallet_whose_wilson_bound_recovered(self, tmp_path, monkeypatch):
        store = PortfolioManager(str(tmp_path / "data" / "positions.db"))
        (tmp_path / "data").mkdir()
        await store.init()
        risk = RiskManager(RiskConfig(max_trader_allocation=1.0, max_total_exposure_pct=1.0), 10_000)
        await _seed_closed_copies(store, risk, "0xwhale", 10, 0.40, "loss")
        await _seed_closed_copies(store, risk, "0xwhale", 6, 0.80, "win")
        await store.close()

        observed = await self._run_until_first_poll(tmp_path, monkeypatch, ["0xwhale"])

        assert observed["wallets"] == ["0xwhale"]
        assert observed["demoted"] == set()
        assert "0xwhale" in observed["priors"]


async def _run_bot_until_monitor(tmp_path, monkeypatch):
    from polymarket_copier.core.monitor import TradeMonitor

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("polymarket_copier.main.load_config", lambda **_: AppConfig(mode="paper"))
    session = FakeSession({"data": [], "pagination": {"next_cursor": None}}, status=200)
    session.closed = False
    session.close = AsyncMock()
    monkeypatch.setattr("polymarket_copier.main.aiohttp.ClientSession", lambda **_: session)
    monkeypatch.setattr("polymarket_copier.main.aiohttp.TCPConnector", MagicMock())
    monkeypatch.setattr("polymarket_copier.main._install_shutdown_handlers", lambda *_: None)
    restored = []
    original = RiskManager.rehydrate_exposure

    def capture(self, market_id, trader_address, value):
        restored.append(value)
        return original(self, market_id, trader_address, value)

    monkeypatch.setattr(RiskManager, "rehydrate_exposure", capture)

    async def observe(monitor):
        raise asyncio.CancelledError

    monkeypatch.setattr(TradeMonitor, "run", observe)
    await asyncio.wait_for(run_bot(mode="paper"), timeout=3)
    return restored


async def test_restart_restores_persisted_reserved_notional(tmp_path, monkeypatch):
    """Restart must restore the persisted pre-fill reservation, not fill*shares."""
    store = PortfolioManager(str(tmp_path / "data" / "positions.db"))
    (tmp_path / "data").mkdir()
    await store.init()
    risk = RiskManager(RiskConfig(), 10_000)
    lot = await risk.build_position("paper-lot", "condition", "outcome", "demo", 0.5, 100)
    reserved = lot.reserved_usdc
    lot.entry_price = 0.55  # fill-mutated after reservation
    await store.open_position(lot)
    await store.close()

    restored = await _run_bot_until_monitor(tmp_path, monkeypatch)
    assert reserved is not None
    assert len(restored) == 1
    assert restored[0] == reserved
    assert restored[0] != lot.entry_price * lot.size_shares


async def test_restart_legacy_null_reserved_falls_back_to_entry_notional(tmp_path, monkeypatch):
    """A legacy open row with NULL reserved_usdc still restores entry*shares."""
    import aiosqlite

    db_dir = tmp_path / "data"
    db_dir.mkdir()
    db_path = str(db_dir / "positions.db")
    legacy_schema = """
    CREATE TABLE positions (
        position_id TEXT PRIMARY KEY, market_id TEXT NOT NULL,
        token_id TEXT NOT NULL, trader_address TEXT NOT NULL,
        entry_price REAL NOT NULL, tp_price REAL NOT NULL,
        sl_price REAL NOT NULL, peak_price REAL NOT NULL,
        size_shares REAL NOT NULL, entry_time REAL NOT NULL,
        resolve_time REAL, status TEXT NOT NULL DEFAULT 'open',
        exit_price REAL, exit_reason TEXT, realized_pnl REAL, closed_at REAL,
        mode TEXT
    );
    """
    async with aiosqlite.connect(db_path) as db:
        await db.executescript(legacy_schema)
        await db.execute(
            """INSERT INTO positions
               (position_id, market_id, token_id, trader_address, entry_price,
                tp_price, sl_price, peak_price, size_shares, entry_time, status, mode)
               VALUES ('legacy-lot','condition','outcome','demo',0.5,0.7,0.4,0.5,100,1000,'open','paper')"""
        )
        await db.commit()

    restored = await _run_bot_until_monitor(tmp_path, monkeypatch)
    assert len(restored) == 1
    assert float(restored[0]) == pytest.approx(50.0)

