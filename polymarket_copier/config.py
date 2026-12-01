"""Configuration loading from .env and config.yaml."""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Literal, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class ConfigError(ValueError):
    """Raised when configuration is invalid (bad bankroll, missing live key, …).

    Raising a typed exception instead of calling sys.exit() keeps load_config
    importable and unit-testable: callers can assert on the error, and the CLI
    entrypoint translates it into a clean exit (see main.main())."""


class _FiniteConfigModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class TraderSelectionConfig(_FiniteConfigModel):
    min_pnl: float = 10000
    min_win_rate: float = 0.55
    # Closed inventory cycles inside the 500-row activity window.
    # M12 had raised this to 150. On the 2026-12-01 monthly sample that
    # gate selected nobody (0/40); 50 selected 5/40.
    min_trades: int = 50
    rebalance_days: int = 7
    # L4: dropped from 14 → 7 days for faster recency decay.
    half_life_days: float = 7.0
    max_top_traders: int = 5
    # H14: cap Sharpe proxy at this value to prevent outliers (e.g., lucky streaks)
    sharpe_cap: float = 3.0
    # H14: shrink Sharpe toward zero for samples smaller than this
    sharpe_shrink_min_trades: int = 20
    # H16: minimum expected ROI per trade (expectancy = mean_pnl * log(n+1))
    min_expectancy: float = 0.01
    # H15: also fetch leaderboard in this window (days) to filter for consistency
    recent_window_days: int = 30


class CopyTradingConfig(_FiniteConfigModel):
    size_multiplier: float = 0.5
    max_trade_pct: float = 0.02
    max_trader_allocation: float = 0.05
    max_price_deviation: float = 0.02
    # H6: only adverse price moves (we'd pay more than the whale) gate the copy.
    # A favorable move (whale bought at 0.40, price now 0.36) is never rejected —
    # it's a better entry with more upside, not a reason to skip.
    # max_favorable_deviation caps collapsed prices (likely adverse news): if price
    # dropped more than 15% below the whale's entry we skip (probable signal decay).
    max_favorable_deviation: float = 0.15
    # H7: entry-price band gate — skip tokens trading at extreme prices where
    # edge after fees vanishes (0.97+ YES has ~3¢ upside vs 97¢ downside).
    min_entry_price: float = 0.05
    max_entry_price: float = 0.95
    max_concurrent_positions: int = 10
    # M9: cap concurrent open positions on any single token. Two tracked traders
    # buying the same token would otherwise open unbounded copies on one outcome,
    # concentrating idiosyncratic risk. 0 disables the per-token cap.
    max_positions_per_token: int = 3
    # M1: re-fetch the price before reserving an entry and skip if it moved
    # adversely beyond max_price_deviation since detection. Network and concurrent
    # entry delays let the price drift; without this we'd race a stale edge.
    # False disables the second fetch.
    revalidate_edge_before_order: bool = True
    min_market_volume: float = 5000
    # Skip trades older than this at detection time — by then the source's alpha
    # has decayed and we'd only be buying into their price impact (adverse
    # selection). 0 disables the gate.
    max_trade_age_seconds: float = 12.0
    # When True, if a tracked trader sells a token we hold a copy position in,
    # treat it as an exit signal and close our position (ExitReason.SOURCE_EXIT).
    mirror_source_exits: bool = True
    # M5: order-type selection, made explicit and tunable.
    #   ENTRY → FOK (Fill-Or-Kill): all-or-nothing immediate fill. We want the full
    #     intended copy size at the validated price or nothing — a partial entry at a
    #     drifting average is worse than skipping. Never rests as a GTC limit at the
    #     midpoint (which fills adversely or never).
    #   EXIT  → FAK (Fill-And-Kill / IOC): take whatever liquidity is on the bid NOW,
    #     cancel the remainder. In a fast down-move a resting GTC limit trails the book
    #     and never liquidates (unbounded loss); FAK guarantees we hit available depth.
    # Both are configurable for venues/strategies that prefer different semantics.
    # Typed as the CLOB's valid order types so an invalid value is rejected at load.
    entry_order_type: Literal["GTC", "FOK", "GTD", "FAK"] = "FOK"
    exit_order_type: Literal["GTC", "FOK", "GTD", "FAK"] = "FAK"
    # M12: live-order timeout + safe single retry. Only affects RESTING live order
    # types (GTC/GTD) — FOK/FAK self-cancel at the venue and bypass this path, and
    # paper mode delegates straight through, so the default entry=FOK/exit=FAK
    # configs are unchanged. A resting order unfilled after live_order_timeout_seconds
    # is cancelled and (after confirming it is terminal with a known fill) retried
    # ONCE for only the unfilled remainder at live_retry_slippage_pct — sizing the
    # retry to the gap is the double-position safety guarantee. 0 timeout disables.
    live_order_timeout_seconds: float = 8.0
    live_retry_slippage_pct: float = 0.02
    live_order_max_retries: int = 1

    # Paper-mode fill simulation: apply half-spread slippage + taker fee so
    # paper PnL reflects live execution costs rather than zero-cost fills.
    paper_fill_slippage_pct: float = 0.005  # ~0.5% half-spread
    # Canonical key: taker fee is a RATE, while actual paid fee is price-shaped:
    # fee_per_share = fee_rate * price * (1 - price). The legacy `_pct` alias is
    # still accepted so existing configs and tests keep working.
    # This is the FALLBACK used only when neither the CLOB market-info fee nor
    # a Gamma-reported fee is available (see copier._fee_rate_for_market).
    # UNIT NOTE: 0.02 gives a 0.5% peak fee at p=0.5 (rate * 0.25) — BELOW every
    # real Polymarket category cap (sports, the cheapest, peaks at 0.75% i.e.
    # rate ~0.03; crypto peaks ~1.8% i.e. rate ~0.072). A fallback below every
    # real cap under-charges paper fills whenever live fee data is unavailable,
    # inflating paper PnL right when the bot most needs the conservative number.
    # 0.08 (2% peak) sits above every published category cap.
    paper_taker_fee_rate: float = 0.08
    paper_taker_fee_pct: Optional[float] = None
    # Live-mode slippage cap: reject a BUY if no ask depth exists within this
    # fraction of the requested price. Prevents inadvertently paying far above
    # the quoted price when the order book is thin or the market moves fast.
    # Must match or exceed paper_fill_slippage_pct so live/paper parity holds.
    max_live_slippage_pct: float = 0.01  # 1% max walk above order price
    # M11: size-aware slippage. A flat cap under-prices market impact for large
    # orders (a $5000 order walks far deeper into the book than a $50 one). For
    # orders above slippage_size_threshold_usdc, the EXEC-price slippage and the
    # paper fill cost are scaled up by a bounded sqrt-of-size multiplier
    # (1 + coeff*(sqrt(size/threshold) - 1)), clamped to [1, slippage_size_max_mult].
    # The liquidity GATE stays on the base cap but is now VWAP-of-needed-depth, so
    # big orders that would fill at a bad average price are rejected organically.
    # coeff=0 disables the scaling (kill switch); sub-threshold orders are unchanged.
    slippage_size_threshold_usdc: float = 500.0
    slippage_size_coeff: float = 0.5
    slippage_size_max_mult: float = 3.0
    # H5: RETIRED — no code reads this knob (audit DD-19). The pre-copy edge
    # check and the post-fill TP revalidation use price-shaped taker fees from
    # live fee data (see paper_taker_fee_rate and copier._fee_rate_for_market),
    # not a flat round-trip percentage. Retained only so config.yaml files that
    # set it keep loading; do not wire it into new logic. Deleting it is a
    # config-schema change — ask the maintainer first.
    round_trip_fee_pct: float = 0.045
    # Edge-aware (fractional-Kelly) position sizing. OFF by default — opt-in, so
    # enabling it is the only thing that changes copy-size behaviour. When on and
    # the trader has >= kelly_min_trades closed trades, sizing uses
    # kelly_size_usdc() with the trader's observed win rate. Below that sample,
    # the tracker-seed path (kelly_seed_from_tracker, H18) sizes from the
    # trader's demonstrated edge instead; only when that is also disabled does
    # sizing fall back to the flat size_multiplier formula. The max_trade_pct cap
    # always applies.
    kelly_enabled: bool = False
    kelly_fraction_multiplier: float = 0.25
    # M3: minimum closed-trade sample before trusting an observed edge for Kelly
    # sizing. Raised 20 -> 50 so early-stage luck can't trigger oversizing.
    kelly_min_trades: int = 50
    # When True (default), Kelly sizing can use the tracker's leaderboard signal as
    # a prior while our own closed-trade sample is smaller than kelly_min_trades.
    # The tracker data comes from the live leaderboard and is not shaped by our
    # TP/SL rules, so it is a less biased estimate than the portfolio win rate
    # during the early warm-up period. Disabled automatically when the bot's own
    # sample reaches kelly_min_trades (the portfolio rate then takes over).
    kelly_seed_from_tracker: bool = True
    # H18: the tracker-seed Kelly path sizes from the trader's DEMONSTRATED edge
    # (derived from mean per-trade ROI) rather than raw win rate. edge_shrink scales
    # the raw edge down (Kelly punishes overestimated edge; 0.5 = halve it) and
    # max_edge caps the implied probability edge so one lucky sample can't push the
    # win-prob to an extreme.
    kelly_edge_shrink: float = 0.5
    kelly_max_edge: float = 0.20
    # M4: decay the tracker prior toward neutral (zero edge) as it ages — fresh
    # leaderboard data is more reliable. Weight = 1/(1 + hours_since_last_update).
    tracker_prior_decay_enabled: bool = True

    @model_validator(mode="after")
    def _validate_live_retry(self) -> "CopyTradingConfig":
        # M12 safety rails: the retry must cross MORE of the book than the first
        # attempt, but never arbitrarily far; and we retry at most once.
        if self.live_retry_slippage_pct < self.max_live_slippage_pct:
            raise ValueError(
                "live_retry_slippage_pct must be >= max_live_slippage_pct "
                f"({self.live_retry_slippage_pct} < {self.max_live_slippage_pct})"
            )
        if self.live_retry_slippage_pct > 0.05:
            raise ValueError("live_retry_slippage_pct must be <= 0.05 (hard ceiling)")
        if self.live_order_max_retries not in (0, 1):
            raise ValueError("live_order_max_retries must be 0 or 1")
        # Slippage parity: live mode must be at least as permissive as paper mode.
        # If paper_fill_slippage_pct > max_live_slippage_pct, paper PnL is penalised
        # more than live execution would be, making paper results misleadingly pessimistic.
        if self.paper_fill_slippage_pct > self.max_live_slippage_pct:
            raise ValueError(
                "max_live_slippage_pct must be >= paper_fill_slippage_pct so paper PnL "
                "reflects live execution costs rather than a more-penalised simulation "
                f"(got max_live={self.max_live_slippage_pct:.4f} < paper={self.paper_fill_slippage_pct:.4f})"
            )
        return self

    def taker_fee_rate(self) -> float:
        """Return the effective taker fee rate, honoring the legacy alias if set."""
        return self.paper_taker_fee_pct if self.paper_taker_fee_pct is not None else self.paper_taker_fee_rate


class RiskManagementConfig(_FiniteConfigModel):
    tp_range_fraction: float = 0.40
    sl_range_fraction: float = 0.25
    min_tp_abs: float = 0.03
    min_sl_abs: float = 0.02
    # L5: at low entry prices the remaining upside range is huge (entry=0.10 →
    # 0.90 to ceiling), so a 40%-of-range TP targets an unrealistic +360% move
    # that rarely fills before mean-reversion. Below low_entry_threshold we taper
    # tp_range_fraction down to low_entry_tp_fraction to set a more realistic,
    # conservative profit target that actually gets hit.
    low_entry_threshold: float = 0.20
    low_entry_tp_fraction: float = 0.25
    trailing_stop_fraction: float = 0.40  # H1: loosened (was 0.15)
    time_exit_hours: float = 48.0
    time_exit_min_range_move: float = 0.10
    min_reward_risk: float = 1.0  # H2: floor R:R ratio (SL capped to TP dist / ratio)
    daily_loss_limit_pct: float = 0.03
    max_market_exposure_pct: float = 0.08
    resolution_blackout_hours: float = 24.0
    drawdown_stop_pct: float = 0.08
    cooldown_after_losses: int = 3
    cooldown_minutes: int = 60
    # Fail CLOSED (skip) when market metadata or current price can't be fetched,
    # rather than trading on missing/stale data.
    fail_closed_on_missing_data: bool = True
    # H4: Maximum fraction of bankroll deployed across all open positions at once.
    max_total_exposure_pct: float = 0.30
    # H10: WebSocket reconnect backoff cap and fast exit-poll interval.
    # Cap ensures WS reconnects are attempted at least every 30s (not 80s+).
    ws_max_backoff_seconds: float = 30.0
    # When WS is down, check exits this often instead of the normal poll_interval.
    exit_poll_fast_seconds: float = 2.0


class LoggingConfig(_FiniteConfigModel):
    level: str = "INFO"
    file: str = "trades.log"


class AppConfig(_FiniteConfigModel):
    # Literal, not str: ClobClient decides real-vs-simulated orders with
    # `mode == "paper"`, while every safety gate (geoblock preflight,
    # validate_live_config, the forward-paper gate) checks `mode == "live"`.
    # A free-text field let an unrecognized value (a config.yaml typo like
    # "LIVE" or "prod") take the real-order path while every gate silently
    # no-op'd on the same value, since neither comparison matched it. See
    # load_config(), which case-normalizes before this Literal validates.
    mode: Literal["paper", "live"] = "paper"
    polling_interval_seconds: int = 8
    # H17: bound (seconds) on poll-interval jitter and per-wallet phase offset.
    # Randomizes the poll cadence so an observer can't predict when we detect a
    # whale's trade and front-run our copy. 0 disables (fixed periodic polling).
    poll_jitter_seconds: float = 2.0
    # H11: how often (seconds) to flush debounced peak_price updates from the
    # in-memory position cache to SQLite.  The final peak is always persisted at
    # position close regardless of this interval.
    peak_persist_interval_seconds: float = 30.0
    max_tracked_traders: int = 5
    # M16: Prometheus metrics. When enabled (and prometheus_client is installed) a
    # scrape endpoint is exposed on metrics_port and gauges are refreshed every
    # metrics_refresh_seconds. Off by default — opt-in observability, no-op if the
    # optional dependency is absent.
    metrics_enabled: bool = False
    metrics_port: int = 9090
    metrics_refresh_seconds: float = 5.0

    trader_selection: TraderSelectionConfig = Field(default_factory=TraderSelectionConfig)
    copy_trading: CopyTradingConfig = Field(default_factory=CopyTradingConfig)
    risk_management: RiskManagementConfig = Field(default_factory=RiskManagementConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    private_key: str = ""
    api_key: str = ""
    api_secret: str = ""
    api_passphrase: str = ""
    # Signature type for py-clob-client order signing: 0 = EOA (default, a plain
    # wallet signs directly), 1 = POLY_PROXY, 2 = GNOSIS_SAFE, 3 = POLY_1271
    # (deposit wallet — funder must then hold the funds, private_key only signs).
    signature_type: int = 0
    funder: str = ""
    bankroll: float = 500
    # H9: seconds before the watchdog fires a stall alert; 0 = auto (3× poll_interval)
    detection_stall_alert_seconds: float = 0.0
    # Forward-paper gate (readiness plan "PR 4" skeleton): live mode refuses to
    # start until the local database holds at least forward_paper_min_trades
    # closed PAPER trades with net realized PnL strictly greater than
    # forward_paper_min_net_pnl_usd. Necessary, not sufficient — paper fills
    # remain a simulation (see paper_taker_fee_rate), not proof of live edge.
    # Never blocks paper mode. See PortfolioManager.get_forward_paper_stats().
    forward_paper_gate_enabled: bool = True
    forward_paper_min_trades: int = 50
    forward_paper_min_net_pnl_usd: float = 0.0


def validate_live_config(config: AppConfig) -> None:
    """Validate settings that become mandatory only in live mode."""
    if config.mode == "live" and not config.private_key:
        raise ConfigError("POLY_PRIVATE_KEY required for live mode")

    if config.mode == "live" and config.signature_type == 3 and not config.funder:
        raise ConfigError("POLY_FUNDER required when POLY_SIGNATURE_TYPE=3 (deposit-wallet signing)")


def load_config(
    config_path: Optional[str] = None,
    env_path: Optional[str] = None,
) -> AppConfig:
    if env_path:
        load_dotenv(env_path)
    else:
        load_dotenv()

    yaml_data: dict = {}
    if config_path is None:
        config_path = os.getenv("CONFIG_PATH", "config.yaml")
    config_file = Path(config_path)
    if config_file.exists():
        with open(config_file) as f:
            yaml_data = yaml.safe_load(f) or {}

    # Case-normalize mode so "LIVE"/"Paper" load as intended; a value that is
    # still not "paper"/"live" after normalizing (typo, unrelated string) then
    # fails loudly via the Literal type below rather than silently taking the
    # real-order path with every safety gate no-op'd (see AppConfig.mode).
    if isinstance(yaml_data.get("mode"), str):
        yaml_data["mode"] = yaml_data["mode"].strip().lower()

    try:
        config = AppConfig(**yaml_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {config_path}: {exc}") from exc

    config.private_key = os.getenv("POLY_PRIVATE_KEY", "")
    config.api_key = os.getenv("POLY_API_KEY", "")
    config.api_secret = os.getenv("POLY_API_SECRET", "")
    config.api_passphrase = os.getenv("POLY_API_PASSPHRASE", "")
    config.funder = os.getenv("POLY_FUNDER", "")
    signature_type_str = os.getenv("POLY_SIGNATURE_TYPE", "")
    if signature_type_str:
        try:
            config.signature_type = int(signature_type_str)
        except ValueError:
            raise ConfigError(f"POLY_SIGNATURE_TYPE must be an integer, got: {signature_type_str!r}") from None

    bankroll_str = os.getenv("BANKROLL", "")
    if bankroll_str:
        try:
            config.bankroll = float(bankroll_str)
        except ValueError:
            raise ConfigError(f"BANKROLL must be a number, got: {bankroll_str!r}") from None

    if not math.isfinite(config.bankroll) or config.bankroll <= 0:
        raise ConfigError("BANKROLL must be positive and finite")

    validate_live_config(config)
    return config
