"""Copy trade engine v2 — range-relative risk management + resolution blackout."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

from polymarket_copier.api.clob_client import (
    ClobClient,
    InsufficientLiquidityError,
    gross_buy_fill_price,
    net_sell_fill_price,
)
from polymarket_copier.api.gamma_client import GammaClient
from polymarket_copier.config import AppConfig
from polymarket_copier.core import metrics
from polymarket_copier.core.monitor import PriceTick, TradeEvent, TradeType
from polymarket_copier.core.portfolio import PortfolioManager
from polymarket_copier.core.risk_manager import (
    ExitReason,
    ExposureCapError,
    Position,
    RiskManager,
    reserved_exposure_usdc,
)
from polymarket_copier.core.sizing import kelly_size_from_edge, kelly_size_usdc, roi_to_edge
from polymarket_copier.models.types import Order
from polymarket_copier.utils.addresses import normalize_address
from polymarket_copier.utils.logger import log_event

logger = logging.getLogger("polymarket_copier")

# One-sided 90% Wilson interval, matching the existing demotion scan.
_WILSON_Z = 1.645
# Default closed-copy sample required before a Wilson demotion or reinstatement.
_DEMOTION_MIN_TRADES = 10

_MAX_REASONABLE_TAKER_FEE_RATE = 0.25
# Minimum order size ($0.01) — keeps Order model's gt=0 validation happy and
# is a sensible practical floor for real order books.
_EPSILON_USDC = 0.01


class CopyTrader:
    """Copies trades from tracked wallets with conservative risk parameters."""

    def __init__(
        self,
        risk_manager: RiskManager,
        portfolio: PortfolioManager,
        clob_client: ClobClient,
        gamma_client: GammaClient,
        config: AppConfig,
        monitor=None,
    ):
        self.risk = risk_manager
        self.portfolio = portfolio
        self.clob = clob_client
        self.gamma = gamma_client
        self.config = config
        self.monitor = monitor
        # Serialises the position-cap checks and pending-entry reservation.
        # Order I/O and DB persistence run outside the lock; _pending_entries
        # keeps concurrent wallet polls from breaching the cap.
        self._entry_lock = asyncio.Lock()
        # Tracker-observed win rates per wallet address, refreshed by main.py after
        # each TrackerClient.refresh(). Used as a Kelly prior when our own closed-
        # trade sample is too small to trust (kelly_seed_from_tracker=True).
        self._tracker_win_rates: dict[str, float] = {}
        # H18: tracker mean per-trade ROI per wallet — the demonstrated-edge signal
        # the Kelly seed path sizes from (instead of raw win rate).
        self._tracker_mean_pnl: dict[str, float] = {}
        # Last full tracker ranking, including wallets currently demoted. Live
        # maps drop demoted wallets; reinstatement restores from this cache so
        # Kelly seeding does not silently fall back to flat size.
        self._cached_tracker_win_rates: dict[str, float] = {}
        self._cached_tracker_mean_pnl: dict[str, float] = {}
        # M4: wall-clock time of the last tracker update, for decaying a stale prior.
        self._tracker_updated_at: float = 0.0
        # C4: per-position asyncio locks prevent a double-exit race between two
        # concurrent triggers (WS tick vs poll sweep vs SOURCE_EXIT).  The DB
        # `AND status='open'` guard in close_position() is the belt; this is the
        # suspenders — it stops us placing two live SELL orders for one position.
        self._exit_locks: dict[str, asyncio.Lock] = {}
        # H13: normalized wallets currently demoted. Kelly priors drop them, new
        # entries skip them, and a tracker refresh must not put them back on the
        # monitor. Startup recomputes the set from closed-copy win rates in
        # SQLite so a restart cannot copy a wallet that still fails the Wilson
        # floor. A later close that lifts the Wilson upper bound back to
        # min_win_rate reinstates the wallet. Open lots still exit on price
        # and on a source SELL.
        self._demoted_traders: set[str] = set()
        # H11: in-memory position cache keyed by token_id.  Avoids per-tick SQLite
        # reads on the TP/SL evaluation hot path.  Rehydrated at startup via
        # rehydrate_position_cache(); mutated on open/close.
        self._pos_cache: dict[str, list[Position]] = {}
        # Pending peak_price updates — written to in-memory Position objects
        # immediately on each WS tick; flushed to SQLite in a debounced batch so
        # the hot path writes zero bytes to disk per tick (H11).
        self._peak_dirty: dict[str, float] = {}
        self._last_peak_flush: float = 0.0
        # How often (seconds) to flush dirty peak prices to the DB.  At close the
        # final peak is always persisted regardless of this interval.
        self._peak_persist_interval: float = 30.0
        # H12: count of entries that have reserved exposure (build_position succeeded)
        # but whose position row is not yet committed to the DB (open_position pending).
        # Added to position_count() inside the entry lock so the TOCTOU cap holds even
        # while the lock is not held during the order placement I/O.
        self._pending_entries: int = 0

    def update_tracker_win_rates(self, rates: dict[str, float]) -> None:
        """Replace the current tracker-win-rate prior with freshly scored data.

        Called by main.py after each TrackerClient.refresh() so Kelly sizing
        always uses the most recent leaderboard win rates as a prior during
        the warm-up period before the bot's own sample is large enough.
        """
        normalized = {normalize_address(k): v for k, v in rates.items()}
        self._cached_tracker_win_rates = dict(normalized)
        self._tracker_win_rates = {k: v for k, v in normalized.items() if k not in self._demoted_traders}
        self._tracker_updated_at = time.time()  # M4: stamp for prior-decay

    def update_tracker_mean_pnl(self, rois: dict[str, float]) -> None:
        """Replace the tracker mean-per-trade-ROI map (H18 demonstrated-edge signal).

        Called by main.py alongside update_tracker_win_rates after each
        TrackerClient.refresh(). The edge-based Kelly seed path derives a probability
        edge from these ROIs rather than from the favorite-buyer-biased win rate.
        """
        normalized = {normalize_address(k): v for k, v in rois.items()}
        self._cached_tracker_mean_pnl = dict(normalized)
        self._tracker_mean_pnl = {k: v for k, v in normalized.items() if k not in self._demoted_traders}
        self._tracker_updated_at = time.time()  # M4: stamp for prior-decay

    def is_demoted(self, address: str) -> bool:
        """True when the wallet is currently demoted.

        Members of ``_demoted_traders`` are normalized. Demotion blocks a new
        BUY until the wallet is reinstated or the process recomputes a recovered
        Wilson bound.
        """
        return normalize_address(address) in self._demoted_traders

    def _restore_tracker_priors(self, address: str) -> None:
        """Put a reinstated wallet back on the live Kelly prior maps.

        Does not stamp ``_tracker_updated_at``: restoring one wallet must not
        reset prior-decay for the rest of the ranking.
        """
        addr = normalize_address(address)
        if addr in self._cached_tracker_win_rates:
            self._tracker_win_rates[addr] = self._cached_tracker_win_rates[addr]
        if addr in self._cached_tracker_mean_pnl:
            self._tracker_mean_pnl[addr] = self._cached_tracker_mean_pnl[addr]

    async def rehydrate_position_cache(self, open_positions: list[Position] | None = None) -> None:
        """Load all open DB positions into the in-memory cache (H11).

        Must be called once at startup after portfolio.init(), before monitor.run().
        On a clean first start this is a no-op.  On restart it restores the
        position set so handle_price_tick() has a warm cache immediately.

        Pass *open_positions* when the caller already holds the result of
        ``portfolio.get_open_positions()`` to avoid a second DB round-trip.
        """
        if open_positions is None:
            open_positions = await self.portfolio.get_open_positions()
        self._pos_cache.clear()
        for p in open_positions:
            self._pos_cache.setdefault(p.token_id, []).append(p)
        logger.info(
            "H11: position cache rehydrated — %d open position(s) across %d token(s)",
            len(open_positions),
            len(self._pos_cache),
        )

    def _remove_pos_from_cache(self, pos: Position) -> None:
        """Remove a position from the in-memory cache (H11 helper)."""
        bucket = self._pos_cache.get(pos.token_id)
        if bucket:
            for cached in bucket:
                if cached.position_id == pos.position_id:
                    bucket.remove(cached)
                    break
            else:
                logger.warning(
                    "Position %s not found in cache for token %s — may indicate cache desync",
                    pos.position_id,
                    pos.token_id,
                )
            if not bucket:
                del self._pos_cache[pos.token_id]
                if self.monitor:
                    self.monitor.unsubscribe_token(pos.token_id)

    def _update_pos_size_in_cache(self, pos: Position) -> None:
        """Keep the warm cache aligned after a partially filled exit."""
        for cached in self._pos_cache.get(pos.token_id, []):
            if cached.position_id == pos.position_id:
                cached.size_shares = pos.size_shares
                cached.reserved_usdc = pos.reserved_usdc
                return
        logger.warning(
            "Position %s not found in cache for token %s - may indicate cache desync",
            pos.position_id,
            pos.token_id,
        )

    async def _flush_peak_cache(self) -> None:
        """Persist debounced peak_price updates to SQLite in a single batch commit (H11)."""
        self._last_peak_flush = time.monotonic()
        if not self._peak_dirty:
            return
        dirty = dict(self._peak_dirty)
        self._peak_dirty.clear()
        await self.portfolio.batch_update_peak_prices(dirty)

    def _record_skip(self, reason: str, event: TradeEvent, **detail) -> None:
        """Account a skipped copy: bump the skip counter and emit a structured event.

        Centralizes M16/M17 skip telemetry so every abandoned BUY is counted under a
        stable `reason` label and surfaced as a machine-readable `copy_skipped` event,
        without duplicating the boilerplate at each early-return site.
        """
        metrics.COPIES_SKIPPED.labels(reason=reason).inc()
        log_event(
            logger,
            "copy_skipped",
            reason=reason,
            trader=event.wallet_address,
            market_id=event.market_id,
            token_id=event.token_id,
            **detail,
        )

    @staticmethod
    def _coerce_fee_rate(value: Any) -> float | None:
        if value is None:
            return None
        try:
            fee_rate = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fee_rate) or fee_rate < 0 or fee_rate > _MAX_REASONABLE_TAKER_FEE_RATE:
            return None
        return fee_rate

    @classmethod
    def _fee_rate_for_market(cls, market, clob_fee_rate: object, fallback_rate: float) -> tuple[float, str]:
        """Choose the most specific fee rate available for edge checks."""
        fee_rate = cls._coerce_fee_rate(clob_fee_rate)
        if fee_rate is not None:
            return fee_rate, "clob_market_info"
        if market:
            fee_rate = cls._coerce_fee_rate(getattr(market, "fee_rate", None))
            if fee_rate is not None:
                return fee_rate, "gamma_market"
        return fallback_rate, "config"

    def _expected_entry_fill_price(self, entry_price: float, size_usdc: float, fee_rate: float) -> float:
        """Estimate conservative entry cost using the current mode's slippage model."""
        ct = self.config.copy_trading
        size_mult = self.clob._size_multiplier(size_usdc)
        slip = (
            ct.paper_fill_slippage_pct * size_mult
            if self.config.mode == "paper"
            else self.clob._effective_slippage(size_usdc)
        )
        return gross_buy_fill_price(entry_price, slip, fee_rate)

    async def handle_trade_event(self, event: TradeEvent) -> None:
        """Called by TradeMonitor on every new detected trade."""
        decision_start = time.monotonic()
        # detection_latency: monotonic (parse to here) — reliable, no clock skew
        detection_latency = decision_start - event.detected_at
        # wall_age: wall-clock age of the underlying on-chain trade
        wall_age = time.time() - event.timestamp

        def decision_fields() -> dict[str, Any]:
            """Return the common join keys and timing for one BUY decision."""
            return {
                "mode": self.config.mode,
                "event_id": event.event_id,
                "source_timestamp": event.timestamp,
                "detected_at": round(event.detected_at, 6),
                "wall_age_seconds": round(wall_age, 6),
                "detection_latency_seconds": round(detection_latency, 6),
                "decision_latency_seconds": round(time.monotonic() - decision_start, 6),
            }

        def record_skip(reason: str, **detail) -> None:
            self._record_skip(reason, event, **decision_fields(), **detail)

        logger.info(
            "Trade event from %s: %s $%.2f @ %.4f on %s | wall_age=%.2fs detect_latency=%.3fs",
            event.wallet_address[:10],
            event.trade_type.value,
            event.size_usdc,
            event.price,
            event.market_id[:10],
            wall_age,
            detection_latency,
        )
        metrics.TRADE_EVENTS.labels(trade_type=event.trade_type.value).inc()

        if self.config.mode == "paper":
            logger.info("[PAPER] Processing trade event %s", event.event_id)

        # 2. Mirror source exits before the non-BUY early return: if the tracked
        #    trader sold a token we hold, treat it as an exit signal.
        if event.trade_type != TradeType.BUY:
            if event.trade_type == TradeType.SELL and self.config.copy_trading.mirror_source_exits:
                await self._handle_source_exit(event)
            else:
                logger.debug("Skipping non-BUY trade")
            return

        # H13: demotion blocks a new copy in every sizing mode. A source SELL
        # already returned above, so an open lot can still be mirrored out.
        if self.is_demoted(event.wallet_address):
            logger.info("Skip: trader %s is demoted", event.wallet_address[:10])
            record_skip("trader_demoted")
            return

        # 2a. Portfolio circuit breakers (daily-loss limit, post-loss cooldown).
        #     Checked on the ENTRY path so they cannot be bypassed by opening new
        #     positions — evaluate() only governs exits of already-open positions.
        unrealized = await self.portfolio.get_open_unrealized_pnl_conservative()
        halt_reason = self.risk.is_trading_halted(unrealized_pnl=unrealized)
        if halt_reason:
            logger.warning("Skip: trading halted — %s", halt_reason)
            log_event(
                logger,
                "circuit_breaker_tripped",
                level=logging.WARNING,
                reason=halt_reason,
                unrealized_pnl=round(unrealized, 4),
                trader=event.wallet_address,
                market_id=event.market_id,
                **decision_fields(),
            )
            record_skip("trading_halted")
            return

        # 2b. Staleness gate. After this many seconds the source's alpha has
        #     decayed and we'd only be buying into their price impact (adverse
        #     selection). 0 disables the gate.
        max_age = self.config.copy_trading.max_trade_age_seconds
        if max_age > 0:
            # Sanity-clamp wall_age against NTP jumps: negative means clock skew
            # (treat as fresh), >3600 means definitely stale regardless of config.
            if wall_age > 3600:
                logger.info("Skip: trade is %.1fs old (>1h, always stale)", wall_age)
                record_skip("stale_trade", wall_age=round(wall_age, 1))
                return
            if wall_age > 0 and wall_age > max_age:
                logger.info("Skip: trade is %.1fs old > max %.1fs", wall_age, max_age)
                record_skip("stale_trade", wall_age=round(wall_age, 1))
                return

        # 3+4. Fetch market metadata and current price in parallel — both are
        #      independent I/O operations so gathering them halves latency on the
        #      critical detection→copy path.
        market, current_price, clob_fee_rate = await asyncio.gather(
            self.gamma.get_market(event.market_id),
            self.gamma.get_market_price(event.token_id),
            self.gamma.get_market_fee_rate(event.market_id),
        )

        # 3. Resolution blackout. Fail CLOSED if market metadata is unavailable.
        if market is None and self.config.risk_management.fail_closed_on_missing_data:
            logger.info("Skip: market data unavailable for %s (fail-closed)", event.market_id[:10])
            record_skip("missing_market_data")
            return
        if market and (
            not market.active
            or market.closed
            or market.archived
            or market.restricted
            or not market.accepting_orders
            or not market.enable_order_book
        ):
            logger.info("Skip: market %s is not tradable", event.market_id[:10])
            record_skip(
                "market_not_tradable",
                active=market.active,
                closed=market.closed,
                archived=market.archived,
                restricted=market.restricted,
                accepting_orders=market.accepting_orders,
                enable_order_book=market.enable_order_book,
            )
            return
        if market and market.resolve_time:
            blackout_hours = self.config.risk_management.resolution_blackout_hours
            hours_to_resolve = (market.resolve_time.timestamp() - time.time()) / 3600
            if 0 < hours_to_resolve < blackout_hours:
                logger.info("Skip: market resolves in %.1fh (blackout)", hours_to_resolve)
                record_skip("resolution_blackout", hours_to_resolve=round(hours_to_resolve, 1))
                return

        # H8: Validate the token is a recognized outcome for this market.
        # A mislabeled Data-API row → buying the wrong side = 100% loss.
        if market and (market.token_id_yes or market.token_id_no):
            known = {t for t in (market.token_id_yes, market.token_id_no) if t}
            if event.token_id not in known:
                logger.warning(
                    "Skip: token %s not recognized as YES/NO for market %s",
                    event.token_id[:10],
                    event.market_id[:10],
                )
                record_skip("unrecognized_token")
                return

        # 4. Price deviation check. Fail CLOSED if the current price is unknown.
        price_fell_back_to_event = False
        if current_price is None:
            if self.config.risk_management.fail_closed_on_missing_data:
                logger.info("Skip: current price unavailable for token %s (fail-closed)", event.token_id[:10])
                record_skip("missing_price")
                return
            current_price = event.price
            price_fell_back_to_event = True

        ct = self.config.copy_trading

        def accepts_quote(price: float) -> bool:
            # H6: tolerate favorable moves up to the configured collapse limit.
            if event.price > 0:
                deviation = (price - event.price) / event.price
                if deviation > ct.max_price_deviation or deviation < -ct.max_favorable_deviation:
                    record_skip(
                        "adverse_price_move" if deviation > 0 else "favorable_collapse",
                        deviation_pct=round(deviation * 100, 2),
                        current_price=price,
                        whale_price=event.price,
                    )
                    return False
            # H7: the band applies to the quote used for the order.
            if not (ct.min_entry_price <= price <= ct.max_entry_price):
                record_skip("entry_price_band", current_price=price)
                return False
            return True

        if not accepts_quote(current_price):
            return

        # 5. Market volume check.
        if market and market.volume_24h < self.config.copy_trading.min_market_volume:
            logger.info(
                "Skip: 24h volume $%.0f < min $%.0f",
                market.volume_24h,
                self.config.copy_trading.min_market_volume,
            )
            record_skip("low_volume", volume_24h=market.volume_24h)
            return

        # 6. Compute conservative copy size.
        #    Default (kelly_enabled=False): flat size_multiplier formula.
        #    Opt-in Kelly: when enabled AND the trader has a large enough closed
        #    sample, size by fractional Kelly using their observed win rate. The
        #    max_trade_pct cap below is always enforced as a hard ceiling.
        max_cap_usdc = self.risk.bankroll * ct.max_trade_pct
        copy_size_usdc = min(event.size_usdc * ct.size_multiplier, max_cap_usdc)

        if ct.kelly_enabled:
            win_rate, sample = await self.portfolio.get_trader_win_rate(event.wallet_address)
            if sample >= ct.kelly_min_trades:
                copy_size_usdc = kelly_size_usdc(
                    win_rate,
                    current_price,
                    self.risk.bankroll,
                    ct.kelly_fraction_multiplier,
                    ct.max_trade_pct,
                )
            elif ct.kelly_seed_from_tracker and event.wallet_address in self._tracker_mean_pnl:
                # Our own closed-trade sample is too small to trust (self-reference
                # bias: portfolio win rate is shaped by our TP/SL rules, not the
                # trader's true edge). Seed from the tracker's leaderboard signal.
                # H18: size from the DEMONSTRATED edge (derived from mean per-trade
                # ROI) rather than raw win rate, so a favorite-buyer with a high win
                # rate but ~zero edge is not oversized.
                mean_roi = self._tracker_mean_pnl[event.wallet_address]
                edge = roi_to_edge(mean_roi, current_price)
                # M4: decay the prior toward neutral (zero edge) as it ages — fresh
                # leaderboard data is more reliable. A fully-decayed prior → 0 edge
                # → 0 Kelly size (the correct "no fresh information" outcome).
                decay = 1.0
                if ct.tracker_prior_decay_enabled:
                    hours = max(0.0, (time.time() - self._tracker_updated_at) / 3600.0)
                    decay = 1.0 / (1.0 + hours)
                effective_edge = edge * decay
                copy_size_usdc = kelly_size_from_edge(
                    effective_edge,
                    current_price,
                    self.risk.bankroll,
                    ct.kelly_fraction_multiplier,
                    ct.max_trade_pct,
                    edge_shrink=ct.kelly_edge_shrink,
                    max_edge=ct.kelly_max_edge,
                )
                logger.debug(
                    "Kelly: seeded edge=%.4f (roi=%.4f decay=%.3f) from tracker (own sample=%d < %d)",
                    effective_edge,
                    mean_roi,
                    decay,
                    sample,
                    ct.kelly_min_trades,
                )

        # Hard ceiling regardless of sizing path.
        copy_size_usdc = min(copy_size_usdc, max_cap_usdc)

        if copy_size_usdc <= 0 or current_price <= 0:
            record_skip("zero_size", copy_size_usdc=round(copy_size_usdc, 4))
            return

        # 4c. H5/PR2: pre-copy edge check — use price-shaped taker fees and the
        # current mode's slippage model rather than a flat fee multiplier.
        fee_rate, fee_source = self._fee_rate_for_market(market, clob_fee_rate, ct.taker_fee_rate())

        def entry_cost_with_edge(quote: float) -> float | None:
            tp_estimate, _ = self.risk._compute_thresholds(quote)
            entry_cost = self._expected_entry_fill_price(quote, copy_size_usdc, fee_rate)
            expected_exit = net_sell_fill_price(tp_estimate, 0.0, fee_rate)
            if expected_exit > entry_cost:
                return entry_cost
            record_skip(
                "post_fee_edge",
                current_price=quote,
                tp_estimate=round(tp_estimate, 4),
                entry_gross=round(entry_cost, 4),
                tp_net=round(expected_exit, 4),
                fee_rate=round(fee_rate, 6),
                fee_source=fee_source,
            )
            return None

        expected_entry = entry_cost_with_edge(current_price)
        if expected_entry is None:
            return

        resolve_ts = None
        if market and market.resolve_time:
            resolve_ts = market.resolve_time.timestamp()

        if ct.revalidate_edge_before_order and not price_fell_back_to_event:
            # 6b. M1: edge revalidation — moved BEFORE the lock (H12).  This is a network
            #     call; holding the entry lock over I/O would head-of-line block every
            #     other candidate copy while we wait on Gamma/CLOB. `_pending_entries`
            #     keeps the cap checks below sound once the lock is released.
            final_quote = await self.gamma.get_market_price(event.token_id)
            if final_quote is None:
                logger.info("Skip: price unavailable during edge revalidation")
                record_skip("missing_price")
                return
            adverse_move = (final_quote - current_price) / current_price
            if adverse_move > ct.max_price_deviation:
                logger.info(
                    "Skip: price moved +%.2f%% during revalidation (> %.2f%%)",
                    adverse_move * 100,
                    ct.max_price_deviation * 100,
                )
                record_skip(
                    "edge_revalidation",
                    revalidation_move_pct=round(adverse_move * 100, 2),
                    old_price=current_price,
                    new_price=final_quote,
                )
                return
            if final_quote != current_price:
                if not accepts_quote(final_quote):
                    return
                expected_entry = entry_cost_with_edge(final_quote)
                if expected_entry is None:
                    return
                current_price = final_quote

        # H2: a capped take-profit can leave too little upside at the all-in
        # entry cost. Compare at the same six-decimal precision as the stops.
        reward_risk = self.risk.cfg.min_reward_risk
        if reward_risk > 0:
            take_profit, stop_loss = self.risk._compute_thresholds(expected_entry)
            minimum_stop = round(expected_entry - (take_profit - expected_entry) / reward_risk, 6)
            if take_profit == 1.0 and stop_loss < minimum_stop:
                record_skip("reward_risk_floor", current_price=current_price, entry_gross=expected_entry)
                return

        # Treat copy_size_usdc as an all-in ceiling. Sizing shares at the quote
        # would spend above the cap once BUY slippage and taker fees are applied.
        size_shares = copy_size_usdc / max(expected_entry, 1e-6)
        order_size_usdc = current_price * size_shares

        pos = None
        # 7. Position caps + exposure reservation (critical section).
        async with self._entry_lock:
            # 7a. Max concurrent positions — global cap.
            position_count = await self.portfolio.position_count()
            if position_count + self._pending_entries >= ct.max_concurrent_positions:
                logger.info("Skip: max concurrent positions reached (%d)", ct.max_concurrent_positions)
                record_skip("max_positions")
                return

            # 7b. Per-token cap using the in-memory cache + pending entry already in cache.
            same_token = len(self._pos_cache.get(event.token_id, []))
            if ct.max_positions_per_token > 0 and same_token >= ct.max_positions_per_token:
                logger.info("Skip: already holding %d positions on token %s", same_token, event.token_id[:10])
                record_skip("duplicate_market")
                return

            try:
                pos = await self.risk.build_position(
                    position_id=uuid.uuid4().hex,
                    market_id=event.market_id,
                    token_id=event.token_id,
                    entry_price=expected_entry,
                    size_shares=size_shares,
                    trader_address=event.wallet_address,
                    resolve_time=resolve_ts,
                )
            except ExposureCapError as e:
                logger.info("Skip: exposure cap — %s", e)
                record_skip("exposure_cap")
                return

            # H11+H12: add to cache inside the lock so a concurrent entry for the same
            # token sees it in the per-token cap check (7a) above.  If the order fails
            # below, _remove_pos_from_cache() undoes this.
            self._pos_cache.setdefault(pos.token_id, []).append(pos)
            # H12: mark as pending so position_count() + _pending_entries is accurate
            # while the lock is not held during order I/O.
            try:
                self._pending_entries += 1
            except Exception:
                # Revert partial state on any unexpected exception while marking pending.
                self._remove_pos_from_cache(pos)
                await self.risk.release_exposure(
                    pos.market_id,
                    reserved_exposure_usdc(pos),
                    pos.trader_address,
                )
                raise

        # 10. Order I/O + DB persistence — outside the lock (H12).
        # _pending_entries is always decremented in the finally block; cache and
        # exposure are cleaned up on every failure path before the return.
        order = Order(
            market_id=event.market_id,
            token_id=event.token_id,
            side="BUY",
            price=current_price,
            size_usdc=order_size_usdc,
            # C2/M5: FOK ensures entries fill immediately in full or cancel.
            order_type=ct.entry_order_type,
            # Carry the rate the edge gate above just approved this trade
            # under, so the simulated paper fill charges the SAME number
            # (see ClobClient.place_order) instead of silently reverting to
            # the flat config default.
            fee_rate=fee_rate,
        )
        try:
            # 10a. Place order.  M12: place_order_with_timeout handles GTC cancel+retry.
            try:
                order_submitted_at = time.time()
                order_submitted_monotonic = time.monotonic()
                order_result = await self.clob.place_order_with_timeout(order)
                order_filled_at = time.time()
                order_filled_monotonic = time.monotonic()
            except InsufficientLiquidityError as e:
                logger.info("Skip: insufficient liquidity — %s", e)
                self._remove_pos_from_cache(pos)
                await self.risk.release_exposure(pos.market_id, reserved_exposure_usdc(pos), pos.trader_address)
                metrics.EXPOSURE_RELEASED.labels(cause="insufficient_liquidity").inc()
                record_skip("insufficient_liquidity")
                return
            except Exception as e:
                logger.error("Order placement failed: %s", e)
                self._remove_pos_from_cache(pos)
                await self.risk.release_exposure(pos.market_id, reserved_exposure_usdc(pos), pos.trader_address)
                metrics.EXPOSURE_RELEASED.labels(cause="order_failed").inc()
                record_skip("order_failed")
                return

            # 10b. Reconcile against the ACTUAL fill.  In live trading an order can
            #      partially fill or not fill at all; assuming a full fill would
            #      overstate pos.size_shares (corrupting PnL, TP/SL share counts) and
            #      strand the unfilled exposure that build_position() reserved.
            filled_shares, avg_fill_price = self._reconcile_fill(order_result, size_shares, current_price)

            # Exposure accounting basis: build_position() registered the full
            # all-in budget at the conservative expected entry price. Reconcile
            # against that reserved notional so release + remaining == reserved
            # exactly, even after H5 mutates entry_price to the fill.
            registered_notional = reserved_exposure_usdc(pos)

            if filled_shares <= 0.0:
                self._remove_pos_from_cache(pos)
                await self.risk.release_exposure(pos.market_id, registered_notional, pos.trader_address)
                metrics.EXPOSURE_RELEASED.labels(cause="no_fill").inc()
                logger.info(
                    "Skip: order did not fill (0 shares) — released $%.2f exposure on %s",
                    registered_notional,
                    event.market_id[:10],
                )
                record_skip("no_fill", registered_notional=round(float(registered_notional), 2))
                return

            if filled_shares < size_shares and not math.isclose(filled_shares, size_shares, rel_tol=1e-6):
                unfilled_shares = Decimal(str(size_shares)) - Decimal(str(filled_shares))
                release_value = registered_notional * unfilled_shares / Decimal(str(size_shares))
                await self.risk.release_exposure(pos.market_id, release_value, pos.trader_address)
                registered_notional -= release_value
                pos.reserved_usdc = registered_notional
                metrics.EXPOSURE_RELEASED.labels(cause="partial_fill_remainder").inc()
                pos.size_shares = filled_shares
                logger.info(
                    "Partial fill: %.2f/%.2f shares — released $%.2f unfilled exposure on %s",
                    filled_shares,
                    size_shares,
                    release_value,
                    event.market_id[:10],
                )

            # H5: set entry/peak to actual fill price and recompute TP/SL.
            fill_price = avg_fill_price
            if fill_price != pos.entry_price:
                new_tp, new_sl = self.risk._compute_thresholds(fill_price)
                pos.entry_price = fill_price
                pos.peak_price = fill_price
                pos.tp_price = new_tp
                pos.sl_price = new_sl

            decision_latency = time.monotonic() - decision_start
            logger.info(
                "Latency | wall_age=%.2fs detect_latency=%.3fs decision_latency=%.3fs",
                wall_age,
                detection_latency,
                decision_latency,
            )

            try:
                await self.portfolio.open_position(pos, mode=self.config.mode)
            except Exception:
                if self.config.mode == "paper":
                    self._remove_pos_from_cache(pos)
                    await self.risk.release_exposure(pos.market_id, registered_notional, pos.trader_address)
                raise
            metrics.POSITIONS_OPENED.inc()
        finally:
            # H12: always decrement — whether the order succeeded, any early return
            # was taken, or an unexpected exception propagated.  position_count() now
            # counts the committed row; _pending_entries must not double-count it.
            if pos is not None:
                self._pending_entries -= 1

        if self.monitor:
            self.monitor.subscribe_token(event.token_id)

        logger.info(
            "Copied: %s $%.2f @ %.4f (fill %.4f) | TP=%.4f SL=%.4f | from %s",
            event.trade_type.value,
            copy_size_usdc,
            current_price,
            fill_price,
            pos.tp_price,
            pos.sl_price,
            event.wallet_address[:10],
        )
        log_event(
            logger,
            "position_opened",
            position_id=pos.position_id,
            trader=event.wallet_address,
            market_id=event.market_id,
            token_id=event.token_id,
            side="BUY",
            size_usdc=round(copy_size_usdc, 4),
            source_price=event.price,
            quoted_price=current_price,
            fill_price=fill_price,
            fee_rate=round(fee_rate, 6),
            fee_source=fee_source,
            size_shares=round(pos.size_shares, 4),
            tp_price=pos.tp_price,
            sl_price=pos.sl_price,
            mode=self.config.mode,
            event_id=event.event_id,
            source_timestamp=event.timestamp,
            detected_at=round(event.detected_at, 6),
            order_submitted_at=round(order_submitted_at, 6),
            order_filled_at=round(order_filled_at, 6),
            wall_age_seconds=round(wall_age, 6),
            detection_latency_seconds=round(detection_latency, 6),
            submit_latency_seconds=round(order_submitted_monotonic - event.detected_at, 6),
            fill_latency_seconds=round(order_filled_monotonic - event.detected_at, 6),
            decision_latency_seconds=round(decision_latency, 6),
        )

    @staticmethod
    def _reconcile_fill(
        order_result: object,
        size_shares: float,
        current_price: float,
    ) -> tuple[float, float]:
        """Extract the ACTUAL filled size and average fill price from a CLOB
        order result, with sensible fallbacks for live-result variants.

        Returns ``(filled_shares, avg_fill_price)``.

        PAPER results (``status == "PAPER"``) always report a FULL fill at the
        result's ``fill_price`` — reconciliation is a deliberate no-op for them
        so paper behaviour is byte-for-byte unchanged.

        Live result fields (best-effort, exchange-dependent):
          - filled size  : ``filled_size`` (shares) → ``matched_amount`` (shares)
                           → fall back to a full fill of ``size_shares``.
          - average price: ``avg_price`` → ``fill_price`` → ``price``
                           → fall back to ``current_price``.

        A non-dict / unrecognised result is treated as a full fill at
        ``current_price`` (preserving the prior optimistic assumption only when
        the venue tells us nothing).
        """
        if not isinstance(order_result, dict):
            return size_shares, current_price

        # PAPER → always a full fill at the paper fill_price (no-op path).
        if order_result.get("status") == "PAPER":
            avg = order_result.get("fill_price", current_price)
            return size_shares, float(avg)

        # Live: actual filled size, falling back through known field names. A
        # missing size field means the venue did not report one → assume full
        # fill (no behavioural regression vs. the prior code).
        if "filled_size" in order_result and order_result["filled_size"] is not None:
            filled_shares = float(order_result["filled_size"])
        elif "matched_amount" in order_result and order_result["matched_amount"] is not None:
            filled_shares = float(order_result["matched_amount"])
        else:
            filled_shares = size_shares

        # Average fill price, falling back through known field names then to the
        # pre-fill current_price.
        for key in ("avg_price", "fill_price", "price"):
            value = order_result.get(key)
            if value is not None:
                avg_fill_price = float(value)
                break
        else:
            avg_fill_price = current_price

        return filled_shares, avg_fill_price

    async def handle_price_tick(self, tick: PriceTick) -> None:
        """Called by the monitor's on_price callback for each real-time price update."""
        # H11: read from in-memory cache — no SQLite round-trip per tick.
        # Two tracked traders can each hold a SEPARATE position on the same token;
        # evaluate ALL of them so no position is orphaned on this tick.
        bucket = self._pos_cache.get(tick.token_id)
        if bucket:
            for pos in list(bucket):  # snapshot: _exit_position removes from bucket in-place
                reason = self.risk.evaluate(pos, tick.price)

                if pos.peak_price is None or tick.price > pos.peak_price:
                    # H11: update the in-memory object immediately; DB write is debounced.
                    pos.peak_price = tick.price
                    self._peak_dirty[pos.position_id] = tick.price

                if reason != ExitReason.HOLD:
                    await self._exit_position(pos, tick.price, reason)

        # H11: debounced peak flush — at most one SQLite batch-write per interval.
        # Runs unconditionally so dirty peaks from prior ticks are never stranded
        # if the next flush opportunity falls on a tick with no active positions.
        if self._peak_dirty and (time.monotonic() - self._last_peak_flush) >= self._peak_persist_interval:
            await self._flush_peak_cache()

    async def _exit_position(self, pos, price: float, reason: ExitReason) -> None:
        """Acquire the per-position lock and close the position, skipping if an exit is already in progress."""
        # C4: per-position lock prevents two concurrent exit triggers (WS tick vs
        # poll sweep vs SOURCE_EXIT) from both placing a SELL and recording the lot.
        lock = self._exit_locks.setdefault(pos.position_id, asyncio.Lock())
        if lock.locked():
            logger.debug(
                "Exit already in progress for %s — skipping concurrent trigger",
                pos.position_id,
            )
            return
        try:
            async with lock:
                await self._exit_position_locked(pos, price, reason)
        finally:
            self._exit_locks.pop(pos.position_id, None)

    async def _exit_position_locked(self, pos, price: float, reason: ExitReason) -> None:
        """Place a SELL order with retry/backoff and close the DB record only after a confirmed fill."""
        # The exit lock does not cover a sweep that is still awaiting its quote.
        # When that quote returns, the tick path may already have closed the row.
        # get_position remains the historical lookup (closed rows included).
        # The recheck is not paper-only: a second live SELL for a closed row
        # can fill shares held for another position on the same token, and
        # close_position then returns None so that fill is never booked.
        if not await self.portfolio.is_position_open(pos.position_id):
            logger.info("Exit skipped for %s — position is not open", pos.position_id)
            return
        db_pos = await self.portfolio.get_position(pos.position_id)
        if db_pos is not None and db_pos.size_shares != pos.size_shares:
            logger.warning(
                "Position %s size mismatch: memory=%.4f vs db=%.4f — using DB value",
                pos.position_id,
                pos.size_shares,
                db_pos.size_shares,
            )
            pos.size_shares = db_pos.size_shares
        if db_pos is not None and hasattr(db_pos, "reserved_usdc"):
            pos.reserved_usdc = db_pos.reserved_usdc
        exit_shares = pos.size_shares
        # Resolve fresh rather than caching the entry-time rate: a market's
        # published fee can change between entry and exit, and a per-market
        # cache keyed only by market_id would go stale the moment ANY other
        # event for that market (even one that's later skipped) resolved a
        # different rate. Skips the Gamma-market fallback tier (entry-only)
        # to keep this off the latency-sensitive TP/SL exit path — CLOB
        # market info direct to the conservative config default is enough.
        exit_clob_fee_rate = await self.gamma.get_market_fee_rate(pos.market_id)
        exit_fee_rate, _ = self._fee_rate_for_market(
            None, exit_clob_fee_rate, self.config.copy_trading.taker_fee_rate()
        )
        exit_order = Order(
            market_id=pos.market_id,
            token_id=pos.token_id,
            side="SELL",
            price=price,
            size_usdc=max(price * exit_shares, _EPSILON_USDC),
            # C2/M5: FAK (Fill-And-Kill / IOC, configurable via exit_order_type)
            # aggressively hits the bid instead of resting as a GTC limit at the
            # midpoint, which in a fast down-move trails the book and never
            # liquidates (unbounded loss).
            order_type=self.config.copy_trading.exit_order_type,
            fee_rate=exit_fee_rate,
        )

        # Retry up to 3 times with exponential backoff. Only close the DB record
        # after a confirmed fill — a zero-fill or exception leaves the position open
        # so the next price tick or poll sweep can reattempt.
        filled_shares = 0.0
        avg_fill_price = price
        for attempt in range(3):
            try:
                # M12: route through the timeout orchestrator so a resting (non-FAK)
                # exit is cancel-confirmed before any re-post — no stacked live SELLs.
                # FAK (default exit) and paper mode delegate straight through.
                exit_result = await self.clob.place_order_with_timeout(exit_order)
                # C3: reconcile the ACTUAL fill — "placed" ≠ "filled" on live orders.
                # A FAK that returns without raising can still report zero filled_size
                # (thin book, nobody on the bid). Treat zero-fill as a failed attempt
                # rather than a phantom close that reports PnL on shares still held.
                filled_shares, avg_fill_price = self._reconcile_fill(exit_result, exit_shares, price)
                if filled_shares > 0.0:
                    break
                logger.warning(
                    "Exit order attempt %d/3: zero fill for %s — will retry",
                    attempt + 1,
                    pos.position_id,
                )
                if attempt < 2:
                    await asyncio.sleep(2**attempt)
            except Exception as e:
                if attempt < 2:
                    logger.warning(
                        "Exit order attempt %d/3 failed for %s: %s",
                        attempt + 1,
                        pos.position_id,
                        e,
                    )
                    await asyncio.sleep(2**attempt)
                else:
                    logger.error(
                        "Exit order permanently failed for %s after 3 attempts: %s — manual intervention required",
                        pos.position_id,
                        e,
                    )

        if filled_shares <= 0.0:
            # No confirmed fill — leave position open for re-evaluation next tick.
            return

        full_fill = filled_shares >= exit_shares or math.isclose(filled_shares, exit_shares, rel_tol=1e-6)
        closed_shares = exit_shares if full_fill else filled_shares
        remaining_reserved = pos.reserved_usdc
        if full_fill:
            closed_pos = pos
        else:
            closed_reserved = pos.reserved_usdc
            if pos.reserved_usdc is not None and exit_shares > 0:
                remaining_shares = exit_shares - closed_shares
                remaining_reserved = pos.reserved_usdc * Decimal(str(remaining_shares)) / Decimal(str(exit_shares))
                closed_reserved = pos.reserved_usdc - remaining_reserved
            closed_pos = replace(pos, size_shares=closed_shares, reserved_usdc=closed_reserved)
        # C4: `AND status='open'` in close_position() is the DB-level guard that
        # prevents a double-record even if the application lock were somehow bypassed.
        pnl = await self.portfolio.close_position(
            pos.position_id,
            avg_fill_price,
            reason,
            filled_shares=closed_shares,
        )
        if pnl is None:
            # close_position returns None when the position was not found or was already
            # closed by a concurrent exit path (C4 double-exit race guard). Do not
            # double-call record_exit or record metrics for the same close.
            logger.warning(
                "close_position returned None for %s — skipping record_exit (already closed or not found)",
                pos.position_id,
            )
            return

        if not full_fill:
            pos.size_shares = exit_shares - closed_shares
            pos.reserved_usdc = remaining_reserved
            self._update_pos_size_in_cache(pos)
            await self.risk.record_exit(closed_pos, avg_fill_price, reason)
            metrics.EXITS.labels(reason=reason.name).inc()
            metrics.EXIT_PNL.labels(reason=reason.name).observe(pnl)
            logger.warning(
                "Partial exit [%s]: %s pnl=$%.4f @ %.4f (filled=%.2f, remaining=%.2f shares)",
                reason.name,
                pos.position_id,
                pnl,
                avg_fill_price,
                closed_shares,
                pos.size_shares,
            )
            log_event(
                logger,
                "position_partially_closed",
                position_id=pos.position_id,
                reason=reason.name,
                pnl=round(pnl, 4),
                exit_price=avg_fill_price,
                entry_price=pos.entry_price,
                filled_shares=round(closed_shares, 4),
                remaining_shares=round(pos.size_shares, 4),
                requested_shares=round(exit_shares, 4),
                trader=pos.trader_address,
                market_id=pos.market_id,
                token_id=pos.token_id,
            )
            return
        # H11: position is committed-closed in the DB; evict from in-memory cache and
        # remove any pending peak write that would re-open the DB row's peak_price.
        self._remove_pos_from_cache(pos)
        self._peak_dirty.pop(pos.position_id, None)

        await self.risk.record_exit(closed_pos, avg_fill_price, reason)

        # M16: count the exit and record its PnL distribution AFTER the race-guard
        # return above, so a double-trigger (WS tick vs poll sweep vs SOURCE_EXIT)
        # can never double-count a single close.
        metrics.EXITS.labels(reason=reason.name).inc()
        metrics.EXIT_PNL.labels(reason=reason.name).observe(pnl)

        logger.info(
            "Exited [%s]: %s pnl=$%.4f @ %.4f (filled=%.2f/%0.2f shares)",
            reason.name,
            pos.position_id,
            pnl,
            avg_fill_price,
            filled_shares,
            exit_shares,
        )
        log_event(
            logger,
            "position_closed",
            position_id=pos.position_id,
            reason=reason.name,
            pnl=round(pnl, 4),
            exit_price=avg_fill_price,
            entry_price=pos.entry_price,
            filled_shares=round(filled_shares, 4),
            requested_shares=round(exit_shares, 4),
            trader=pos.trader_address,
            market_id=pos.market_id,
            token_id=pos.token_id,
        )
        # A full close changes the wallet's closed-copy sample. Re-evaluate so a
        # demoted wallet can reinstate as soon as remaining lots close as wins.
        await self.check_trader_demotion()

    async def _handle_source_exit(self, event: TradeEvent) -> None:
        """Exit our copy position when the tracked trader exits theirs.

        Only acts on position(s) for the same token that were copied FROM the
        same trader — a coincidental sale by a different wallet is irrelevant to
        our thesis for the position. Multiple traders can hold the same token,
        so close only the matching wallet's copies and leave the others open.
        """
        # H11: use in-memory cache for the lookup (no DB read).
        positions = [p for p in self._pos_cache.get(event.token_id, []) if p.trader_address == event.wallet_address]
        if not positions:
            return

        # Use the freshest available price; fall back to the event price. Fetch
        # once and reuse across every matching position on this token.
        exit_price = await self.gamma.get_market_price(event.token_id)
        if exit_price is None:
            exit_price = event.price

        for pos in positions:
            logger.info(
                "Source exit signal: trader %s sold %s — closing copy position %s",
                event.wallet_address[:10],
                event.token_id[:10],
                pos.position_id,
            )
            await self._exit_position(pos, exit_price, ExitReason.SOURCE_EXIT)

    async def check_all_exits(self) -> None:
        """Poll-based exit check fallback (when WS price feed is unavailable).

        H10: Fetches prices in parallel (asyncio.gather) instead of serially.
        Serial fetches blocked exit detection by N*RTT (e.g. 5 positions * 200ms = 1s)
        meaning a fast adverse move during a WS outage could blow through SL unmanaged.
        """
        positions = await self.portfolio.get_open_positions()
        if not positions:
            return

        token_ids = list(dict.fromkeys(p.token_id for p in positions))
        prices = await asyncio.gather(
            *(self.gamma.get_market_price(token_id) for token_id in token_ids),
            return_exceptions=True,
        )
        price_by_token = dict(zip(token_ids, prices, strict=True))

        for pos in positions:
            price = price_by_token[pos.token_id]
            # gather(return_exceptions=True) yields BaseException on failure; skip
            # those and any None (price unavailable). The isinstance check narrows
            # the type so `price` is a plain float below.
            if isinstance(price, BaseException) or price is None:
                continue
            reason = self.risk.evaluate(pos, price)
            if reason != ExitReason.HOLD:
                await self._exit_position(pos, price, reason)

    def _wilson_upper_bound(self, win_rate: float, sample: int) -> float:
        """Return the one-sided Wilson upper bound on a closed-copy win rate."""
        n = sample
        p = win_rate
        z = _WILSON_Z
        denom = 1 + z**2 / n
        centre = (p + z**2 / (2 * n)) / denom
        margin = (z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n**2))) / denom
        return centre + margin

    async def _demotion_candidate_addresses(self) -> list[str]:
        """Wallets whose closed-copy win rate can change demotion state.

        Includes every wallet with a closed position (so a restart can recompute
        demotion from SQLite), currently demoted wallets (so reinstatement still
        runs after they leave the tracker priors), and wallets still in the
        Kelly prior maps.
        """
        seen: set[str] = set()
        ordered: list[str] = []
        sources = [
            await self.portfolio.list_trader_addresses_with_closed_positions(),
            list(self._demoted_traders),
            list(self._tracker_win_rates.keys()),
        ]
        for group in sources:
            for addr in group:
                normalized = normalize_address(addr)
                if not normalized or normalized in seen:
                    continue
                seen.add(normalized)
                ordered.append(normalized)
        return ordered

    async def check_trader_demotion(
        self,
        min_trades: int = _DEMOTION_MIN_TRADES,
    ) -> list[str]:
        """Demote wallets whose Wilson upper bound is below min_win_rate, and
        reinstate demoted wallets whose bound has recovered to that floor.

        Evaluates closed-copy win rates from SQLite. Returns the list of wallets
        newly demoted on this call. Reinstated wallets leave ``_demoted_traders``
        immediately; the next rebalance may put them back on the monitor if they
        still qualify on the leaderboard.
        """
        demoted: list[str] = []
        min_win_rate = self.config.trader_selection.min_win_rate
        for addr in await self._demotion_candidate_addresses():
            win_rate, sample = await self.portfolio.get_trader_win_rate(addr)
            if sample < min_trades:
                continue
            wilson_upper = self._wilson_upper_bound(win_rate, sample)
            currently_demoted = addr in self._demoted_traders
            if wilson_upper < min_win_rate:
                if currently_demoted:
                    continue
                demoted.append(addr)
                self._demoted_traders.add(addr)
                logger.warning(
                    "Demoting trader %s: Wilson upper=%.3f < min_win_rate=%.3f (n=%d)",
                    addr[:10],
                    wilson_upper,
                    min_win_rate,
                    sample,
                )
                log_event(
                    logger,
                    "trader_demoted",
                    level=logging.WARNING,
                    trader=addr,
                    wilson_upper=round(wilson_upper, 4),
                    min_win_rate=min_win_rate,
                    observed_win_rate=round(win_rate, 4),
                    sample=sample,
                    reason="wilson_below_min_win_rate",
                )
            elif currently_demoted:
                self._demoted_traders.discard(addr)
                self._restore_tracker_priors(addr)
                logger.info(
                    "Reinstating trader %s: Wilson upper=%.3f >= min_win_rate=%.3f (n=%d)",
                    addr[:10],
                    wilson_upper,
                    min_win_rate,
                    sample,
                )
                log_event(
                    logger,
                    "trader_reinstated",
                    trader=addr,
                    wilson_upper=round(wilson_upper, 4),
                    min_win_rate=min_win_rate,
                    observed_win_rate=round(win_rate, 4),
                    sample=sample,
                    reason="wilson_recovered_to_min_win_rate",
                )
        # Remove demoted traders from the tracker priors so Kelly stops using them
        for addr in demoted:
            self._tracker_win_rates.pop(addr, None)
            self._tracker_mean_pnl.pop(addr, None)  # H18: also drop the edge signal
        if demoted:
            metrics.TRADERS_DEMOTED.inc(len(demoted))
        return demoted
