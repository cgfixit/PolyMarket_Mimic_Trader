# PolyMarket Mimic Trader Python Bot
[![CodeQL – PolyMarket Mimic Trader](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/codeql.yml/badge.svg)](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/codeql.yml)
[![CI](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/ci.yml/badge.svg)](https://github.com/CGFixIT/PolyMarket_Mimic_Trader/actions/workflows/ci.yml)

A Python copy-trading bot that monitors traders on [Polymarket](https://polymarket.com) and polls their wallets for new trades. This build simulates those copies in paper mode, with range-relative risk management designed for prediction markets. It does not place live orders.

## Why This Exists

Leaderboard rank is a candidate filter. It is not a measurement of delayed copy-trade returns. As recorded in `docs/PR_75_76_77_CLAIMS_NOTEPAD.md` (checked 2026-07-03, not re-fetched for this note): a secondary write-up cites a Dune figure that about 7.6% of Polymarket wallets are profitable, and this repository has not rechecked that dashboard or its cohort and period; Gómez-Cram, Guo, Jensen & Kung (SSRN #6617059, posted April 2026) report that about 3.14% of accounts in their sample show persistent skill, largely by reacting to public news faster than the market. That result describes those accounts' own trading. Neither figure is this bot's measured copy-strategy expectancy. The bot scores wallets with the rules below and, in this build, only simulates entries in paper mode. See `PROFITABILITY_ANALYSIS_2026.md`.

## Real-Money Status

Paper mode is the only supported runtime. This build uses Polymarket CLOB V1 orders, which the production CLOB no longer accepts. `polymarket_copier/main.py::run_bot` fails closed for live mode before creating an order session (`tests/test_main.py::test_live_mode_refuses_unsupported_clob_v1`). Leave wallets unfunded and live credentials unset for this build.

Order retries are not a blanket "never retry." The matrix is in `CLAUDE.md` (Money math) and `INVARIANTS.md` section 3: an entry FOK/FAK order is never retried, a resting GTC/GTD order may retry once for the confirmed-unfilled remainder after cancel-confirm, and an exit may be attempted up to 3 times. The database row closes only after a confirmed non-zero fill.

## How It Works

```
1. DISCOVER   Fetch the v2 leaderboard and score traders by a weighted
              sum of capped Sharpe, consistency, and recency (not raw PnL).
              ROI is one fraction per inventory cycle: a sell consumes
              only the shares it closes. Unpaired sells, income cash, and
              still-open cost stay off that ROI.
              Dual-window filter: a wallet must appear on both the all-time
              board and the recent window (recent_window_days, default 30),
              which the client sends as time_period=month.
              Scored activity is cached for 6h (activity_cache_ttl_hours).

2. MONITOR    Poll tracked wallets for BUY and SELL activity
              (8s base, jittered by up to ±2s). BUY rows are copy
              candidates. SELL rows can mirror an exit.
              WebSocket feeds prices for open positions

3. COPY       Mirror entries at a flat 50% of source size, capped at 2%
              of bankroll (Kelly-capable, but disabled by default — see below)
              Skip if price worsened >2%, fell >15% from source entry,
              is outside [0.05, 0.95], volume <$5K, or resolves <24h
              Post-fee edge is checked with the paper slippage and fee model

4. MANAGE     Range-relative TP/SL (not flat %), trailing stop,
              per-market 8% and total 30% exposure caps, daily loss breaker
              In-memory position cache for the price-tick exit check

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

Traders are ranked by the weighted sum `(4.0 * Sharpe_proxy + 3.5 * Consistency + 2.5 * Recency_weight) / 10`, not a product and not raw PnL (`tracker.py::TraderScorer.score`). Additional guards:
- Sharpe proxy capped at 3.0 and shrunk for small samples to prevent outlier amplification
- A wallet must appear on both the all-time leaderboard and the recent window (`recent_window_days`, default 30). That window is sent as Polymarket `time_period=month` (`tracker.py::_leaderboard_time_period`)
- Consistency uses win rate × log(sample size); positive expectancy is a separate eligibility gate
- Source-wallet ROI is one fraction per inventory cycle, a market and token from flat back to flat (`tracker.py::_compute_trader_stats`, PR #175). Buys open FIFO lots. A sell or redemption consumes only `min(sold, lot.shares)` and leaves the rest open. Split fills of one cycle share one cost denominator. Unmatched sells (`unpaired_sell_shares`), reward, income, yield, and rebate cash (`income_usdc`), and still-open cost (`worthless_expiry_uncertainty_usdc`, `open_shares`) stay off that ROI. An explicit `usdc_size` of 0 on a redeem is a realized loss and still consumes the lot (PR #180, `46265d5`). A redeem with no payout field still falls back to $1 per share. Shares that expire with no redeem row stay unresolved, so the observed win rate can still sit above the truth for those missing rows. Score weights and the expectancy gate are unchanged.

### Fractional Kelly Sizing (opt-in, off by default)

Position sizes default to a flat 50% of source size (`size_multiplier`), capped at 2% of bankroll per trade. Setting `kelly_enabled: true` in `config.yaml` switches sizing to fractional Kelly. Once a trader has at least `kelly_min_trades` bot-closed trades, sizing uses that trader's observed portfolio win rate. Before that sample exists, `kelly_seed_from_tracker: true` can seed from tracker mean ROI with time decay. Kelly is off by default because both paths inherit measurement bias (see `PROFITABILITY_ANALYSIS_2026.md`, Trader scoring and Kelly bias); the 2% hard cap bounds the damage either way.

### WebSocket + REST Hybrid Monitor

- **WebSocket** feeds prices for open positions. The monitor keeps routing prices for a shared token while any position remains open. Messages with missing or malformed prices are ignored, while an explicit zero is a price.
- **REST polling** detects new trades from tracked wallets (the WS API doesn't filter by wallet)
- Shared `aiohttp.ClientSession` with keep-alive serves Gamma and tracker REST calls; the CLOB adapter owns its SDK client

## Project Structure

```
polymarket_copier/
├── main.py                    # Async CLI entrypoint, startup sequence, supervisor loops
├── config.py                  # Pydantic v2 settings from .env + config.yaml
├── api/
│   ├── data_client.py         # v2 leaderboard/activity reads; the DataClient class is not constructed at runtime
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

Paper mode needs no private key or API credentials. Leave the key fields blank. `run_bot` refuses `mode == "live"` before it creates an order session, so filling these in does not enable trading. If a future build grows a live path, keep credentials in an untracked `.env` and never commit them:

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
| `metrics_enabled` | false | Enable Prometheus metrics scrape endpoint on `127.0.0.1` (loopback) |
| `metrics_port` | 9090 | Port for the loopback Prometheus scrape endpoint |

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
3. **Time exit** — after 48h, closes a position whose move is under 10% of its TP–SL span and that is not in profit (`risk_manager.py::evaluate`). A profitable stale position stays open.
4. **Exposure caps** — max 8% of bankroll in any single market, and max 30% deployed across all open positions (`risk_manager.py::_assert_total_exposure`)
5. **Per-trader allocation cap** — max 5% of bankroll copied from any single trader
6. **Daily loss circuit breaker** — blocks entries and liquidates all open positions after 3% daily loss; resets at UTC midnight
7. **Resolution blackout** — never enters a market resolving within 24h, and exits an open copy that moves inside that window (`ExitReason.MARKET_RESOLVING`)
8. **Pre-trade depth check** — a non-paper BUY checks ask-side book depth (`clob_client.py::place_order`). This build never reaches that call, because live mode is refused before an order session.
9. **Portfolio drawdown stop** — halts new entries when equity falls 8% below its peak (persists across the daily reset). Trader demotion is a separate Wilson win-rate check. `CopyTrader.is_demoted` skips a new BUY from a demoted wallet in flat-size and Kelly mode, and a tracker refresh does not put that wallet back on the monitor. At startup, before the first poll, the bot recomputes demotion from closed-copy win rates in SQLite: a wallet with at least the demotion sample size whose Wilson upper bound is still below `min_win_rate` is seeded into `_demoted_traders` and kept off the monitor and Kelly priors. When a later close lifts that Wilson upper bound back to `min_win_rate` or higher, the wallet is reinstated; the next `rebalance_loop` can put it back on the monitor if it still ranks on the leaderboard. After `rebalance_loop` removes the wallet with `monitor.set_wallets`, a poll cycle that starts after that call does not fetch it (`TradeMonitor._poll_all_wallets` copies `_wallets`), so the running bot does not deliver a later source SELL. `CopyTrader.handle_trade_event` still mirrors a SELL as `ExitReason.SOURCE_EXIT` when that method is called directly and `mirror_source_exits` is enabled; the demotion check runs only on the BUY path. In the running bot, an open lot closes only when `RiskManager.evaluate` (a price tick in `handle_price_tick`, or `check_all_exits`) returns `DAILY_LOSS_LIMIT`, `MARKET_RESOLVING` (only if `resolve_time` is set and `0 < hours_to_resolve < resolution_blackout_hours`), `TAKE_PROFIT`, `STOP_LOSS`, `TRAILING_STOP` (only after a high above entry), or `TIME_EXIT` (only when elapsed time is at least `time_exit_hours`, the move is under `time_exit_min_range_move`, and `pnl_at(current_price) <= 0`).
10. **Cooldown** — pauses new entries after 3 consecutive stop-loss or trailing-stop losses. A source exit or time exit does not advance that streak. A close with no reason counts. Any win resets it (`risk_manager.py::_update_cooldown`).
11. **Staleness gate** — skips trades older than 12s at detection
12. **Fail-closed gating** — resolves the activity condition ID with Gamma’s `/markets?condition_ids=…` filter. Missing or ambiguous metadata, unverified outcome tokens, or an unavailable price skip the copy
13. **Cold-start guard** — first poll per wallet seeds a baseline; no copies from the backlog
14. **Source exit mirroring** — exits when the tracked trader exits (aligns holding period)
15. **Rate-limited poll path** — `AsyncLimiter` gates REST polls to prevent 429s
16. **Cost-adjusted synthetic paper fills** — deterministic full fills apply modeled slippage + taker fee; they do not model live book depth, partial fills, or no-fills
17. **Single close** — a per-position `asyncio.Lock` skips a second exit while one is in progress. Every mode checks `PortfolioManager.is_position_open` before the SELL, so a sweep whose quote returns after a tick has already closed the row does not sell those shares again. A closed row returns without an order. `get_position` still returns closed rows. The position update and its tax-lot insert commit together under `_write_lock`; a failed insert rolls both back (`copier.py::_exit_position_locked`, `portfolio.py::is_position_open`, `portfolio.py::close_position`, PR #176, PR #183)
18. **Entry-cap reservation** — a global lock protects the count check and pending-entry reservation; order I/O and DB writes run outside it
19. **Fee-aware copy gate** — before reserving exposure, the copier checks a changed quote against the source price, the entry band, and the post-fee edge. The estimated all-in fill must also leave enough upside to meet the configured minimum reward/risk at the computed take-profit and stop-loss. Shares are sized to fit the entry budget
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

CI (`.github/workflows/ci.yml`) runs `pytest -m "not integration"` on Python 3.12 and 3.13, plus `ruff check .`, `ruff format --check .`, and `mypy polymarket_copier --ignore-missing-imports --no-strict-optional`. `requires-python` is still `>=3.10`; 3.10 and 3.11 are not in that matrix. See `CONTRIBUTING.MD`.

The test suite includes:
- **Unit tests** for every module (config, models, API clients, risk manager, tracker, portfolio, copier, monitor, sizing, addresses)
- **Integration tests** for the full `TradeMonitor → CopyTrader` callback chain
- **Chaos tests** — network errors, API 429/500s, malformed data, concurrent exits, WS death + recovery
- All tests run offline with mocked API responses

PR #192 (`b2daaec`) puts the shared paper graph in `tests/conftest.py` as `paper_wired` (constructor wallet `0xWHALE`, one SQLite file per test under `tmp_path`). The sequential duplicate-poll case is only `tests/test_integration.py::test_duplicate_poll_does_not_double_open`. The concurrent `asyncio.gather` poll cases stay in the chaos file. `eastern_host` is the US Eastern `TZ` fixture for the Gamma resolve-time tests and `tests/test_timestamps.py`. `sample_leaderboard_entry` is not a fixture. The `integration` marker is declared and applied to no test, so `pytest -m "not integration"` still runs `tests/test_integration.py`.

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
  (persist open position)            (close or reduce, and insert the
                                      tax lot, in one transaction)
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
| CLOB API | `clob.polymarket.com` | None for midpoint | Public `GET /midpoint` token prices (`gamma_client.py::get_market_price`). The client also contains L1/L2 order code; `run_bot` refuses live mode before it would place an order. |
| CLOB WebSocket | `ws-subscriptions-clob.polymarket.com` | None | Real-time price feeds |

## Observability

When `metrics_enabled: true` in `config.yaml`, a Prometheus scrape endpoint is exposed on `127.0.0.1:<metrics_port>` (loopback only; default port 9090). Available metrics:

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
- `trader_demoted` — Wilson upper bound on copy win-rate fell below the configured minimum. The wallet leaves the Kelly priors and the monitor. A later BUY is skipped with reason `trader_demoted`. Startup recomputes the same check from closed positions in SQLite, so a still-failing wallet stays excluded after a restart (`CopyTrader.is_demoted`)
- `trader_reinstated` — a demoted wallet's Wilson upper bound on closed-copy win rate recovered to the configured minimum. The wallet leaves `_demoted_traders`. The next `rebalance_loop` can put it back on the monitor if it still ranks on the leaderboard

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
