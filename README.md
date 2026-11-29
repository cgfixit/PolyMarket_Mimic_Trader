# PolyMarket Mimic Trader Python Bot
[![CodeQL – PolyMarket Mimic Trader](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/codeql.yml/badge.svg)](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/codeql.yml)
[![CI](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/ci.yml/badge.svg)](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/ci.yml)

A Python copy-trading bot that monitors the most successful traders on [Polymarket](https://polymarket.com), identifies their new trades in real time, and copies them with conservative, range-relative risk management designed specifically for prediction markets.

## Why This Exists 

Only ~7.6% of Polymarket wallets are profitable, and academic research (Gómez-Cram, Guo, Jensen & Kung, SSRN #6617059, Apr 2026) finds that the ~3% of accounts with genuine, persistent skill earn it largely by reacting to public news *faster* than the market — an edge tied to speed of execution, not just strategy, that a bot mirroring trades seconds later is not guaranteed to inherit. This bot identifies historically strong traders via risk-adjusted scoring (not raw PnL) and mirrors their entries with tighter, range-relative risk controls, but treat leaderboard rank as a *candidate filter*, not a proven, copyable edge — validate with paper mode and your own measurement before risking real capital. See `PROFITABILITY_ANALYSIS_2026.md` for a full analysis.

## Real-Money Status

Paper mode is the only supported (well... recommended) runtime mode. `polymarket_copier.main::run_bot` fails closed for `--mode live` because this build uses unsupported Polymarket CLOB V1 orders. Do not fund a wallet or configure live credentials for this build.

## How It Works

```
1. DISCOVER   Fetch the Polymarket leaderboard, score traders by
              a weighted sum of capped Sharpe, consistency, and recency
              (not raw PnL)
              Dual-window filter: traders must rank in both all-time
              and recent 30-day windows to qualify

2. MONITOR    Poll tracked wallets every 8s for new BUY trades
              WebSocket feeds real-time prices for open positions
              Per-wallet activity cache reduces redundant API calls

3. COPY       Mirror entries at a flat 50% of source size, capped at 2%
              of bankroll (Kelly-capable, but disabled by default — see below)
              Skip if price worsened >2%, fell >15% from source entry,
              volume <$5K, or market resolves <24h
              Fee + spread checked before copying

4. MANAGE     Range-relative TP/SL (not flat %), trailing stop,
              per-market 8% exposure cap, daily loss circuit breaker
              In-memory position cache for zero-latency WS exits

5. EXIT       Automated exits on TP, SL, trailing stop, time exit,
              resolution blackout, or daily loss limit
              Source-exit mirroring when tracked trader exits
```

## Key Design Decisions

### Range-Relative Take Profit / Stop Loss

Polymarket tokens are bounded in [0, 1]. Flat-percentage TP/SL breaks at extremes:

| Entry | Naive 15% TP | Range-Relative TP | Range-Relative SL |
|-------|-------------|-------------------|-------------------|
| $0.20 | $0.23 | **$0.52** (40% of $0.80 upside) | $0.15 |
| $0.50 | $0.575 | **$0.70** (40% of $0.50 upside) | $0.375 |
| $0.82 | $0.943 | **$0.892** (40% of $0.18 upside) | $0.748 |
| $0.97 | $1.12 (impossible) | **$1.00** (clamped) | $0.94 |

### Risk-Adjusted Trader Scoring

Traders are ranked by the weighted sum `(4.0 * Sharpe_proxy + 3.5 * Consistency + 2.5 * Recency_weight) / 10`, not a product and not raw PnL. This filters out lucky concentrated bettors in favor of consistently profitable traders across many markets. Additional guards:
- Sharpe proxy capped at 3.0 and shrunk for small samples to prevent outlier amplification
- Traders must rank in both the all-time and trailing 30-day leaderboard windows
- Consistency uses win rate × log(sample size); positive expectancy is a separate eligibility gate

### Fractional Kelly Sizing (opt-in, off by default)

Position sizes default to a flat 50% of source size (`size_multiplier`), capped at 2% of bankroll per trade. Setting `kelly_enabled: true` in `config.yaml` switches sizing to fractional Kelly. Once a trader has at least `kelly_min_trades` bot-closed trades, sizing uses that trader's observed portfolio win rate. Before that sample exists, `kelly_seed_from_tracker: true` can seed from tracker mean ROI with time decay. Kelly is off by default because both paths inherit measurement bias (see `PROFITABILITY_ANALYSIS_2026.md`, Trader scoring and Kelly bias); the 2% hard cap bounds the damage either way.

### WebSocket + REST Hybrid Monitor

- **WebSocket** feeds real-time prices for positions we hold (sub-second latency for exits)
- **REST polling** detects new trades from tracked wallets (the WS API doesn't filter by wallet)
- Shared `aiohttp.ClientSession` with keep-alive serves Gamma and tracker REST calls; the CLOB adapter owns its SDK client

## Project Structure

```
polymarket_copier/
├── main.py                    # Async CLI entrypoint, startup sequence, supervisor loops
├── config.py                  # Pydantic v2 settings from .env + config.yaml
├── api/
│   ├── data_client.py         # Polymarket Data API (leaderboard, wallet activity)
│   ├── gamma_client.py        # Gamma API (markets, resolve times, prices)
│   └── clob_client.py         # CLOB API (order placement, depth checks, paper fills)
├── core/
│   ├── tracker.py             # Trader discovery, dual-window scoring, activity cache
│   ├── monitor.py             # WebSocket + REST trade/price monitor, WS reconnect
│   ├── copier.py              # Copy-trade decision engine, entry/exit lock guards
│   ├── risk_manager.py        # Range-relative TP/SL, exposure caps, circuit breakers
│   ├── portfolio.py           # SQLite (WAL mode) position persistence, composite indexes
│   ├── sizing.py              # Fractional Kelly criterion sizing
│   └── metrics.py             # Optional Prometheus metrics (prometheus_client)
├── models/
│   └── types.py               # Pydantic v2 models (Market, Order)
└── utils/
    ├── addresses.py           # Ethereum address normalization (lowercase at all ingestion points)
    └── logger.py              # Structured JSON logging for downstream analysis
```

## Quick Start

### Prerequisites

- Python 3.10+ (CI runs the full offline suite on 3.12 and 3.13)
- No wallet or private key is required for supported paper mode

### Installation

```bash
git clone https://github.com/CGFixIT/PolyMarket_Mimic_Trader.git
cd PolyMarket_Mimic_Trader
pip install -r requirements.txt
```

### Configuration

```bash
cp .env.example .env
```

For paper mode, no private key or API credentials are needed. Keep any future credentials in an untracked `.env`; never commit them:

```env
POLY_PRIVATE_KEY=       # Your Polygon wallet private key (live mode only)
POLY_API_KEY=           # L2 API key (auto-derived if blank)
POLY_API_SECRET=        # L2 API secret
POLY_API_PASSPHRASE=    # L2 API passphrase
POLY_SIGNATURE_TYPE=    # Deposit-wallet signing type, if required
POLY_FUNDER=            # Deposit-wallet funder address, if required
BANKROLL=500            # Starting bankroll in USDC
```

All trading parameters are in `config.yaml`. The defaults are conservative:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `size_multiplier` | 0.5 | Copy at 50% of source trade size (Kelly overrides when enabled) |
| `max_trade_pct` | 0.02 | Max 2% of bankroll per trade |
| `tp_range_fraction` | 0.40 | Take profit at 40% of remaining upside |
| `sl_range_fraction` | 0.25 | Stop loss at 25% of remaining downside |
| `trailing_stop_fraction` | 0.40 | Give back 40% of the run-up from entry, floored at hard SL |
| `max_market_exposure_pct` | 0.08 | Max 8% of bankroll in any single market |
| `max_trader_allocation` | 0.05 | Max 5% of bankroll copied from any single trader |
| `daily_loss_limit_pct` | 0.03 | Block entries and liquidate all open positions after 3% daily loss (resets at UTC midnight) |
| `resolution_blackout_hours` | 24 | Never enter markets resolving within 24h |
| `max_concurrent_positions` | 10 | Maximum open positions at once |
| `max_trade_age_seconds` | 12 | Skip trades older than this at detection |
| `cooldown_after_losses` | 3 | Pause new entries after this many consecutive losses |
| `cooldown_minutes` | 60 | Length of the post-loss cooldown |
| `kelly_enabled` | false | Enable fractional Kelly sizing; the optional tracker seed can size before bot history reaches the threshold |
| `kelly_min_trades` | 50 | Bot-closed-trade threshold for switching from the optional tracker seed to portfolio win rate |
| `kelly_fraction_multiplier` | 0.25 | Fraction of full Kelly to use (0.25 = quarter-Kelly) |
| `fail_closed_on_missing_data` | true | Skip a copy when market metadata or price can't be verified |
| `mirror_source_exits` | true | Exit when the tracked trader exits (SOURCE_EXIT) |
| `paper_fill_slippage_pct` | 0.005 | Half-spread slippage in paper mode (~0.5%) |
| `paper_taker_fee_rate` | 0.08 | Fallback taker fee RATE (used only when live CLOB/Gamma fee data is unavailable); actual fee is price-shaped: `rate * price * (1 - price)`. 0.08 gives a 2% peak at p=0.5, above every real category cap |
| `metrics_enabled` | false | Enable Prometheus metrics scrape endpoint |
| `metrics_port` | 9090 | Port for Prometheus scrape endpoint |

### Running

**Paper mode** (no real trades, logs what would execute):

```bash
python -m polymarket_copier.main --mode paper
```

**Live mode is intentionally disabled.** `python -m polymarket_copier.main --mode live`
raises `ConfigError` before creating an order session. Do not bypass that boundary;
any future live-client work requires separate review of the SDK, auth, venue, legal,
and execution-readiness assumptions above.

## Risk Controls

The bot enforces multiple layers of protection:

1. **Range-relative TP/SL** — thresholds adapt to token price within [0, 1]
2. **Trailing stop** — locks in profit as price rises, never drops below hard SL
3. **Time exit** — closes stale positions after 48h if price barely moved
4. **Per-market exposure cap** — max 8% of bankroll in any single market
5. **Per-trader allocation cap** — max 5% of bankroll copied from any single trader
6. **Daily loss circuit breaker** — blocks entries and liquidates all open positions after 3% daily loss; resets at UTC midnight
7. **Resolution blackout** — never enters markets resolving within 24h
8. **Pre-trade depth check** — verifies ask-side liquidity before BUY orders (live mode)
9. **Portfolio drawdown stop** — halts new entries when equity falls 8% below its peak (persists across the daily reset); trader demotion is a separate Wilson win-rate bound check
10. **Cooldown** — pauses new entries after 3 consecutive losing trades
11. **Staleness gate** — skips trades older than 12s at detection
12. **Fail-closed gating** — resolves the activity condition ID with Gamma’s `/markets?condition_ids=…` filter. Missing or ambiguous metadata, unverified outcome tokens, or an unavailable price skip the copy
13. **Cold-start guard** — first poll per wallet seeds a baseline; no copies from the backlog
14. **Source exit mirroring** — exits when the tracked trader exits (aligns holding period)
15. **Rate-limited poll path** — `AsyncLimiter` gates REST polls to prevent 429s
16. **Cost-adjusted synthetic paper fills** — deterministic full fills apply modeled slippage + taker fee; they do not model live book depth, partial fills, or no-fills
17. **Concurrent exit lock** — per-position `asyncio.Lock` prevents double-SELL race between WebSocket tick and poll sweep
18. **Entry-cap reservation** — a global lock protects the count check and pending-entry reservation; order I/O and DB writes run outside it
19. **Fee-aware copy gate** — sizing runs first, then post-fee edge is checked and shares are reduced to fit the all-in entry budget
20. **Wallet address normalization** — all Ethereum addresses lowercased at ingestion to prevent case-mixing dict lookup misses

## Testing

```bash
# Run the CI test suite
pytest -v -m "not integration"

# Run only the integration tests
pytest tests/test_integration.py -v

# Run only the risk manager tests
pytest tests/test_risk_manager.py -v

# Run chaos/resilience tests
pytest tests/test_chaos.py -v

# With coverage report
pytest --cov=polymarket_copier --cov-report=term-missing
```

The test suite includes:
- **Unit tests** for every module (config, models, API clients, risk manager, tracker, portfolio, copier, monitor, sizing, addresses)
- **Integration tests** for the full `TradeMonitor → CopyTrader` callback chain
- **Chaos tests** — network errors, API 429/500s, malformed data, concurrent exits, WS death + recovery
- All tests run offline with mocked API responses

### Held-Out Replay (R1 First Slice)

The paper-only replay evaluator scores a recorded v1 leaderboard/activity training window with the
current `TraderScorer`, then summarizes a strictly later captured decision trace. It reuses the
price-shaped fee and slippage functions for known fills, counts skips and no-fills as zero realized
outcome, and excludes unknown fills from net-expectancy arithmetic.

```bash
python -m polymarket_copier.replay tests/fixtures/r1_heldout_v1.json
```

The bundled fixture is synthetic and tests evaluator behavior only. It is not historical market
data, an order-book replay, or evidence of profitability. A production study needs captured source
activity and decision-time outcomes with no training/hold-out overlap; see
`PROFITABILITY_ANALYSIS_2026.md`.

## Architecture

### Data Flow

```
Polymarket Data API                    Polymarket CLOB WebSocket
       │                                        │
       ▼                                        ▼
  TradeMonitor._poll_loop()         TradeMonitor._ws_loop()
  (detect new trades from            (real-time price feed for
   tracked wallets, 8s + jitter)      subscribed token positions)
       │                                        │
       ▼                                        ▼
  CopyTrader.handle_trade_event()   CopyTrader.handle_price_tick()
  (validate, size, place order)      (evaluate TP/SL/trail/time exit)
       │                                        │
       ▼                                        ▼
  RiskManager.build_position()       RiskManager.evaluate()
  (compute range-relative TP/SL,     (check all exit conditions,
   enforce exposure cap)              update trailing peak)
       │                                        │
       ▼                                        ▼
  ClobClient.place_order()           ClobClient.place_order() [SELL]
  (BUY with depth check)             (exit the position)
       │                                        │
       ▼                                        ▼
  PortfolioManager (SQLite)          PortfolioManager (SQLite)
  (persist open position)            (mark closed, record PnL)
```

### Startup Sequence

1. Load config + logger → init `RiskManager`, `PortfolioManager`, shared `aiohttp.ClientSession`
2. Load open positions from SQLite, then discover wallets on both v2 leaderboard windows and score their activity.
3. Restore exposure and subscribe to the open outcome tokens. If discovery fails or finds no eligible traders, existing positions still start exit supervision. With an empty portfolio, a discovery failure raises an error and a valid empty selection ends the run.
4. Launch concurrent tasks: `monitor.run()`, `rebalance_loop()`, `exit_check_loop()`, `metrics_loop()`, `heartbeat_watchdog()`, `shutdown_watcher()`
5. SIGINT/SIGTERM → set `shutdown_event` → cancel tasks → print portfolio summary → exit

### Key APIs Used

| API | Base URL | Auth | Purpose |
|-----|----------|------|---------|
| Data API | `data-api.polymarket.com` | None | v2 leaderboard and wallet activity, using cursor-paginated public reads |
| Gamma API | `gamma-api.polymarket.com` | None | Market discovery, resolve times |
| CLOB API | `clob.polymarket.com` | L1/L2 | Order placement, midpoint prices |
| CLOB WebSocket | `ws-subscriptions-clob.polymarket.com` | None | Real-time price feeds |

## Observability

When `metrics_enabled: true` in `config.yaml`, a Prometheus scrape endpoint is exposed on `metrics_port` (default 9090). Available metrics:

- `copybot_bankroll_usd` — current bankroll
- `copybot_daily_pnl_usd` — today's realized PnL
- `copybot_open_positions` — count of open positions
- `copybot_open_unrealized_pnl_usd` — conservative unrealized PnL
- `copybot_total_exposure_usd` — deployed USDC across open markets
- `copybot_copies_skipped_total` — copies skipped by reason label
- `copybot_exits_total` — exits by reason label

Structured JSON log events are emitted on the `data` logger channel for downstream analysis:
- `position_opened`, `position_closed` — entry/exit with price, size, PnL
- `copy_skipped` — every skipped copy with a stable reason code and comparable source age/decision timing
- `circuit_breaker_tripped` — daily loss limit hit
- `trader_demoted` — trader excluded from Kelly priors when the Wilson upper bound on copy win-rate falls below the configured minimum; tracker refresh can still re-add it to active tracking (DD-09)

For a paper-run decision summary, use the stdlib-only report against one or more JSON log files:

```bash
python scripts/paper_metrics_report.py trades.log
```

It reports opened/skipped decisions, breaker trips, skip reasons, and the wall-age CDF. It deliberately labels
synthetic paper fills as non-execution-adjusted evidence.

## Disclaimer

This software is provided for educational and research purposes. Trading on prediction markets carries financial risk. Past performance of copied traders does not guarantee future results. Use paper mode with this build. The authors are not responsible for any financial losses incurred through use of this software.

## License

MIT
