"""Main entrypoint for the Polymarket copy trading bot v2."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
import time
from typing import Literal, Optional

import aiohttp

from polymarket_copier.api.data_client import DataAPIError
from polymarket_copier.api.clob_client import ClobClient
from polymarket_copier.api.gamma_client import GammaClient
from polymarket_copier.config import ConfigError, load_config, validate_live_config
from polymarket_copier.core import metrics
from polymarket_copier.core.copier import CopyTrader
from polymarket_copier.core.monitor import TradeMonitor
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import RiskConfig, RiskManager, reserved_exposure_usdc
from polymarket_copier.core.tracker import TrackerClient, TrackerConfig
from polymarket_copier.utils.logger import setup_logger

POLYMARKET_GEOBLOCK_URL = "https://polymarket.com/api/geoblock"


def _update_tracker_metrics(tracker: TrackerClient) -> None:
    """Refresh the per-tracker Prometheus gauges after a leaderboard refresh."""
    metrics.TRACKED_TRADERS.set(len(tracker.top_traders))
    metrics.LAST_TRACKER_REFRESH.set(tracker.last_refresh())
    for t in tracker.top_traders:
        metrics.TRADER_SCORE.labels(trader_address=t.stats.address, rank=str(t.rank)).set(t.score)


async def enforce_forward_paper_gate(config, portfolio: PortfolioManager, logger=None) -> None:
    """Live-readiness gate (readiness plan "PR 4" skeleton): forward-paper evidence.

    Live mode refuses to start until the database holds a minimum sample of
    closed PAPER trades with positive net PnL. Necessary, not sufficient —
    paper fills remain a simulation. Never gates paper mode. Raises
    ConfigError (not a bare assert) so main() reports it the same clean way
    as every other startup validation failure.
    """
    if config.mode != "live" or not config.forward_paper_gate_enabled:
        return
    stats = await portfolio.get_forward_paper_stats()
    min_trades = config.forward_paper_min_trades
    min_pnl = config.forward_paper_min_net_pnl_usd
    if stats["closed_trades"] < min_trades or stats["net_pnl"] <= min_pnl:
        raise ConfigError(
            "Forward-paper gate: live mode requires >= "
            f"{min_trades} closed paper trades with net PnL > ${min_pnl:.2f}; "
            f"found {stats['closed_trades']} trades, net ${stats['net_pnl']:.2f}. "
            "Run paper mode longer, or set forward_paper_gate_enabled: false "
            "at your own risk."
        )
    if logger:
        logger.info(
            "Forward-paper gate passed: %d closed paper trades, net $%.2f (win rate %.1f%%)",
            stats["closed_trades"],
            stats["net_pnl"],
            stats["win_rate"] * 100,
        )


async def _enforce_live_geoblock_preflight(config, session: aiohttp.ClientSession, logger) -> None:
    """Fail closed before live order placement from Polymarket-blocked regions."""
    if config.mode != "live":
        return
    try:
        async with session.get(POLYMARKET_GEOBLOCK_URL) as resp:
            resp.raise_for_status()
            geo = await resp.json()
    except Exception as exc:
        raise ConfigError("Live mode geoblock preflight failed; refusing to start live trading") from exc

    if not isinstance(geo, dict) or not isinstance(geo.get("blocked"), bool):
        raise ConfigError("Live mode geoblock preflight returned an invalid response; refusing to start live trading")

    country = str(geo.get("country") or "unknown")
    region = str(geo.get("region") or "")
    if geo["blocked"]:
        location = f"{country}-{region}" if region else country
        raise ConfigError(f"Polymarket geoblock preflight blocks live order placement from {location}")

    logger.info("Polymarket geoblock preflight passed for %s%s", country, f"-{region}" if region else "")


async def run_bot(config_path: Optional[str] = None, mode: Optional[Literal["paper", "live"]] = None) -> None:
    config = load_config(config_path=config_path)
    if mode:
        config.mode = mode
        validate_live_config(config)
    if config.mode == "live":
        raise ConfigError("Live mode is disabled: this build uses unsupported Polymarket CLOB V1 orders")

    logger = setup_logger(level=config.logging.level, log_file=config.logging.file)

    logger.info("Polymarket Copy Trading Bot v2")
    logger.info(
        "Mode: %s | Bankroll: $%.2f | Max traders: %d",
        config.mode.upper(),
        config.bankroll,
        config.max_tracked_traders,
    )

    # M16: optionally expose Prometheus metrics. No-op if prometheus_client is not
    # installed (start_metrics_server logs a warning and returns False).
    if config.metrics_enabled:
        metrics.start_metrics_server(config.metrics_port)

    # Gamma and tracker REST calls share an aiohttp connector; ClobClient owns
    # the blocking SDK client used for order-book and order operations.
    shared_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15),
        connector=aiohttp.TCPConnector(limit=50, keepalive_timeout=30),
    )
    try:
        await _enforce_live_geoblock_preflight(config, shared_session, logger)
    except Exception:
        await shared_session.close()
        raise

    risk_cfg = RiskConfig(
        tp_range_fraction=config.risk_management.tp_range_fraction,
        sl_range_fraction=config.risk_management.sl_range_fraction,
        low_entry_threshold=config.risk_management.low_entry_threshold,
        low_entry_tp_fraction=config.risk_management.low_entry_tp_fraction,
        min_tp_abs=config.risk_management.min_tp_abs,
        min_sl_abs=config.risk_management.min_sl_abs,
        min_reward_risk=config.risk_management.min_reward_risk,
        trailing_stop_fraction=config.risk_management.trailing_stop_fraction,
        time_exit_hours=config.risk_management.time_exit_hours,
        time_exit_min_range_move=config.risk_management.time_exit_min_range_move,
        daily_loss_limit_pct=config.risk_management.daily_loss_limit_pct,
        drawdown_stop_pct=config.risk_management.drawdown_stop_pct,
        max_market_exposure_pct=config.risk_management.max_market_exposure_pct,
        max_trader_allocation=config.copy_trading.max_trader_allocation,
        cooldown_after_losses=config.risk_management.cooldown_after_losses,
        cooldown_minutes=config.risk_management.cooldown_minutes,
        resolution_blackout_hours=config.risk_management.resolution_blackout_hours,
        max_total_exposure_pct=config.risk_management.max_total_exposure_pct,
    )
    risk_manager = RiskManager(config=risk_cfg, bankroll=config.bankroll)

    portfolio = PortfolioManager(db_path="data/positions.db")
    await portfolio.init()

    try:
        await enforce_forward_paper_gate(config, portfolio, logger)
    except Exception:
        await portfolio.close()
        await shared_session.close()
        raise
    startup_positions = await portfolio.get_open_positions()

    gamma_client = GammaClient(session=shared_session)
    clob_client = ClobClient(config)
    # L3: warm up blocking credential derivation in the thread pool while the
    # tracker fetch is running so the first live order pays no extra latency.
    await clob_client.preload_credentials()

    tracker_cfg = TrackerConfig(
        min_total_pnl=config.trader_selection.min_pnl,
        min_win_rate=config.trader_selection.min_win_rate,
        min_trade_count=config.trader_selection.min_trades,
        min_expectancy=config.trader_selection.min_expectancy,
        half_life_days=config.trader_selection.half_life_days,
        max_top_traders=config.trader_selection.max_top_traders,
        sharpe_cap=config.trader_selection.sharpe_cap,
        sharpe_shrink_min_trades=config.trader_selection.sharpe_shrink_min_trades,
        rebalance_interval_days=config.trader_selection.rebalance_days,
        recent_window_days=config.trader_selection.recent_window_days,
    )
    tracker = TrackerClient(config=tracker_cfg, session=shared_session)
    try:
        top_traders = await tracker.refresh()
    except (DataAPIError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.error("Trader discovery unavailable: %s", exc)
        if not startup_positions:
            await portfolio.close()
            await gamma_client.close()
            await clob_client.close()
            await shared_session.close()
            raise
        top_traders = []
    _update_tracker_metrics(tracker)

    if not top_traders and not startup_positions:
        logger.error("No suitable traders found. Check trader_selection thresholds.")
        await portfolio.close()
        await gamma_client.close()
        await clob_client.close()
        await shared_session.close()
        return

    wallets = tracker.top_wallet_addresses()

    copier = CopyTrader(risk_manager, portfolio, clob_client, gamma_client, config)
    # Recompute demotion from closed-copy win rates before priors, monitor
    # membership, or the first poll. A restart must not copy a wallet whose
    # Wilson bound is still below min_win_rate, and a recovered wallet must
    # not stay excluded solely because the previous process demoted it.
    await copier.check_trader_demotion()
    wallets = [addr for addr in wallets if not copier.is_demoted(addr)]
    logger.info("Tracking %d wallets", len(wallets))
    copier.update_tracker_win_rates({t.stats.address: t.stats.win_rate for t in top_traders})
    # H18: feed the demonstrated-edge signal (mean per-trade ROI) for Kelly seeding.
    copier.update_tracker_mean_pnl({t.stats.address: t.stats.mean_pnl for t in top_traders})

    monitor = TradeMonitor(
        tracked_wallets=wallets,
        open_tokens=tuple(p.token_id for p in startup_positions),
        on_trade=copier.handle_trade_event,
        on_price=copier.handle_price_tick,
        poll_interval=config.polling_interval_seconds,
        ws_max_backoff=config.risk_management.ws_max_backoff_seconds,
        poll_jitter=config.poll_jitter_seconds,
    )
    copier.monitor = monitor
    copier._peak_persist_interval = config.peak_persist_interval_seconds
    # H11: warm the in-memory position cache from the DB so handle_price_tick()
    # has zero-latency position lookups from the first WS tick onward.
    await copier.rehydrate_position_cache(open_positions=startup_positions)
    # Restore open positions to risk_manager exposure tracking after cache is warm.
    # rehydrate_exposure() registers the exposure and warns (rather than
    # silently carrying) if a since-lowered cap is now breached.
    for pos in startup_positions:
        risk_manager.rehydrate_exposure(
            market_id=pos.market_id,
            trader_address=pos.trader_address,
            value=reserved_exposure_usdc(pos),
        )

    shutdown_event = asyncio.Event()

    def handle_signal() -> None:
        logger.info("Shutdown signal received")
        shutdown_event.set()

    _install_shutdown_handlers(asyncio.get_running_loop(), handle_signal)

    async def supervise(name: str, coro_factory, max_restarts: int = 10) -> None:
        """Restart a crashed loop with exponential backoff. Gives up after max_restarts."""
        delay = 1.0
        restarts = 0
        while not shutdown_event.is_set() and restarts < max_restarts:
            try:
                await coro_factory()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if shutdown_event.is_set():
                    return
                restarts += 1
                logger.error("Loop %s crashed (restart %d/%d): %s", name, restarts, max_restarts, exc)
                if restarts >= max_restarts:
                    logger.critical("Loop %s exceeded max restarts — shutting down", name)
                    shutdown_event.set()
                    return
                await asyncio.sleep(min(delay, 60.0))
                delay *= 2

    async def heartbeat_watchdog() -> None:
        """Alarm if the poll loop stalls for >detection_stall_alert_seconds."""
        stall_limit = config.detection_stall_alert_seconds or config.polling_interval_seconds * 3
        while not shutdown_event.is_set():
            await asyncio.sleep(stall_limit)
            last = monitor.last_poll_completed_at
            if last is not None and (time.time() - last) > stall_limit:
                logger.error(
                    "WATCHDOG: poll loop stalled for %.0fs (limit %.0fs)",
                    time.time() - last,
                    stall_limit,
                )
            elif last is None:
                logger.warning("WATCHDOG: monitor has not completed its first poll yet")

    async def rebalance_loop() -> None:
        while not shutdown_event.is_set():
            await asyncio.sleep(3600)
            # M9: resync bankroll from the live CLOB balance so exposure caps don't
            # drift from reality as trades settle and deposits/withdrawals happen.
            # Guard against None (network error) and non-positive (API anomaly).
            if config.mode == "live":
                try:
                    live_balance = await clob_client.get_balance()
                    if live_balance is not None and live_balance > 0:
                        risk_manager.bankroll = live_balance
                        logger.info("Bankroll resynced from CLOB: $%.2f", live_balance)
                    else:
                        logger.warning("Bankroll resync skipped: get_balance() returned %r", live_balance)
                except Exception as exc:
                    logger.warning("Bankroll resync failed: %s", exc)
            if tracker.needs_rebalance:
                try:
                    new_traders = await tracker.refresh()
                except (DataAPIError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                    logger.warning("Trader refresh unavailable: %s", exc)
                    new_traders = []
                if new_traders:
                    # H13: a currently demoted wallet must stay off the monitor.
                    # Drop it here or the refresh puts it back.
                    active = [t for t in new_traders if not copier.is_demoted(t.stats.address)]
                    await monitor.set_wallets([t.stats.address for t in active])
                    # Pass the full ranking so a later reinstatement can restore
                    # Kelly priors. update_* still drops currently demoted wallets
                    # from the live maps.
                    copier.update_tracker_win_rates({t.stats.address: t.stats.win_rate for t in new_traders})
                    copier.update_tracker_mean_pnl({t.stats.address: t.stats.mean_pnl for t in new_traders})
                    _update_tracker_metrics(tracker)
                    logger.info("Rebalanced: now tracking %d wallets", len(monitor._wallets))
            demoted = await copier.check_trader_demotion()
            remaining = [w for w in monitor._wallets if not copier.is_demoted(w)]
            monitored = {w.lower() for w in remaining}
            # A reinstated wallet stays off the monitor until this loop runs.
            # Re-add it only when it is no longer demoted and still ranks.
            for addr in tracker.top_wallet_addresses():
                if copier.is_demoted(addr):
                    continue
                if addr.lower() not in monitored:
                    remaining.append(addr)
                    monitored.add(addr.lower())
            if [w.lower() for w in remaining] != list(monitor._wallets):
                await monitor.set_wallets(remaining)
            if demoted:
                logger.info("Demoted %d traders, now tracking %d", len(demoted), len(remaining))

    async def metrics_loop() -> None:
        # M16: refresh the periodically-sampled gauges. Counters/histograms are
        # incremented inline at their event sites; only the point-in-time gauges
        # need this collector. Cheap no-ops when prometheus_client is absent, so
        # the loop runs harmlessly regardless of whether metrics are enabled.
        interval = config.metrics_refresh_seconds
        while not shutdown_event.is_set():
            unrealized = await portfolio.get_open_unrealized_pnl_conservative()
            metrics.BANKROLL.set(risk_manager.bankroll)
            metrics.DAILY_PNL.set(risk_manager.daily_pnl())
            metrics.OPEN_POSITIONS.set(await portfolio.position_count())
            metrics.OPEN_UNREALIZED_PNL.set(unrealized)
            metrics.TOTAL_EXPOSURE.set(risk_manager.total_exposure())
            metrics.CONSECUTIVE_LOSSES.set(risk_manager.consecutive_losses())
            metrics.COOLDOWN_SECONDS_REMAINING.set(risk_manager.cooldown_remaining())
            metrics.TRADING_HALTED.set(1 if risk_manager.is_trading_halted(unrealized_pnl=unrealized) else 0)
            await asyncio.sleep(interval)

    async def exit_check_loop() -> None:
        # H10: tighten exit poll cadence when WS is down so TP/SL latency stays low
        # even without real-time price ticks.
        fast_interval = config.risk_management.exit_poll_fast_seconds
        while not shutdown_event.is_set():
            await copier.check_all_exits()
            interval = fast_interval if not monitor.ws_healthy else config.polling_interval_seconds
            await asyncio.sleep(interval)

    async def shutdown_watcher() -> None:
        await shutdown_event.wait()
        await monitor.stop()

    logger.info("Starting bot...")
    tasks = [
        asyncio.create_task(coro)
        for coro in (
            supervise("monitor", lambda: monitor.run()),
            supervise("rebalance", rebalance_loop),
            supervise("exit_check", exit_check_loop),
            supervise("metrics", metrics_loop),
            heartbeat_watchdog(),
            shutdown_watcher(),
        )
    ]
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        # Expected when a sibling loop is cancelled (e.g. TradeMonitor.stop).
        # Swallow so cleanup in `finally` still runs and run_bot returns cleanly;
        # re-raising would look like a crash after a normal paper-mode stop.
        logger.debug("Background loops cancelled; proceeding to shutdown cleanup", exc_info=True)
    finally:
        shutdown_event.set()
        # gather propagates a child cancellation without stopping its siblings.
        # Join every loop before closing the database and API clients they use.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await monitor.stop()
        summary = await portfolio.summary()
        logger.info("\n%s", summary)
        await portfolio.close()
        await gamma_client.close()
        await clob_client.close()
        await shared_session.close()
        logger.info("Bot shut down cleanly")


def _install_shutdown_handlers(loop: asyncio.AbstractEventLoop, handle_signal) -> None:
    """Register SIGINT/SIGTERM to stop the bot.

    ``loop.add_signal_handler`` is not implemented on Windows' ProactorEventLoop
    (raises NotImplementedError). Fall back to ``signal.signal`` so paper/live
    mode can still run locally on Windows.
    """
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handle_signal)
        return
    except NotImplementedError:
        pass

    def _sync_handler(signum, frame) -> None:  # noqa: ARG001 — signal API
        handle_signal()

    for sig in (signal.SIGINT, signal.SIGTERM):
        # SIGTERM is not always available / settable on Windows.
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _sync_handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket Copy Trading Bot v2")
    parser.add_argument("--config", "-c", help="Path to config.yaml", default=None)
    parser.add_argument("--mode", "-m", choices=["paper", "live"], default=None)
    args = parser.parse_args()
    try:
        asyncio.run(run_bot(config_path=args.config, mode=args.mode))
    except ConfigError as e:
        # Invalid configuration — exit cleanly with a clear message instead of
        # dumping a traceback from deep inside load_config.
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
