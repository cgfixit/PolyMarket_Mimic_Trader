# Next Steps

The original June 2026 implementation backlog is complete enough that it should no longer drive real-money decisions. Code on `origin/main` (`ba9231e`) has the fee-curve, live-geoblock refusal, WebSocket heartbeat, activity-notional, and fee-key fixes. PR #180 (`46265d5`) also books an explicit zero-payout redeem as a loss. Paper discovery and polling read Data API v2. That is read-path compatibility for those two endpoints, not a live-trading certification.

The remaining question is narrower: can this bot prove a net edge outside paper mode? Today the answer is still **no**.

## Real-Money Blockers

- **Venue/legal:** the bot targets the international Polymarket CLOB. US/Georgia real-money use needs a current venue-specific legal review and likely a separate regulated venue path.
- **Backtesting:** the merged held-out evaluator is exercised only by a synthetic captured-decision fixture; no real-data study proves selected traders remain profitable after spread, slippage, fees, latency, skipped fills, and no-fills.
- **Paper/live gap:** the merged paper decision report summarizes decisions, skip reasons, and timing, but paper mode cannot prove live execution quality or fill selection bias.
- **Activity attribution:** `REWARD` and current blank-asset redemption rows stay out of directional scoring. PR #175 (`ca09179`) also keeps unpaired sells, income/yield/rebate cash, and still-open cost off matched ROI (`tracker.py::_compute_trader_stats`). An explicit zero-payout redeem is a realized loss (PR #180, `46265d5`). A position that expires with no redeem row is still not booked as a loss (`worthless_expiry_uncertainty_usdc`), so observed win rate can stay high for those missing rows. Resolution ROI remains incomplete until those missing rows are represented.
- **Fill certainty:** missing concrete live fill fields currently fall back to a full fill at the quote. Future position/PnL accounting needs authoritative order/trade state and an explicit unknown state.
- **SDK/auth:** legacy deposit-wallet config exists, but the V1 client needs migration to the current official `polymarket-client` plus exact Deposit Wallet/Relayer and L1/L2 contract proof before any sizing.

## Highest-Value Work

| ID | Work | Why it matters |
|----|------|----------------|
| R1 | Held-out evaluator continuation | `replay.py::build_heldout_report` rejects a held-out `source_timestamp` at or before `training_end_timestamp` and keeps unknown fills out of net expectancy. That check is local to the fixture. Real captured inputs and decision-time outcomes are still missing. The replay module does not call `/v2/leaderboard` or `/v2/activity`. |
| R2 | Execution parity report continuation | Open events carry prices, fees, and timing, but the summary does not aggregate them; spread, book VWAP, and authoritative fill state are still missing. |
| R3 | Trader metric de-biasing | PR #175 separates unpaired sells, income cash, and open cost from matched-cycle ROI. PR #180 books an explicit zero-payout redeem as a loss. A missing redeem row is still not a loss, and the held-out report still does not emit that split. Full de-biasing is still open. |
| R4 | Paper fill realism | Replays recorded order-book snapshots for size-aware paper VWAP, partial-fill, and no-fill outcomes. |
| R5 | Live auth proof | Migrates to `polymarket-client` and verifies its signer, account-wallet, Relayer, and L1/L2 path with minimal funds and redacted logs. |
| R6 | Venue adapter decision | Decide whether live mode targets the international CLOB, Polymarket US, Kalshi, or remains paper-only. |

## Operational Checklist Before Any Live Test

- [ ] Legal/venue review completed for operator location, venue, automation, and funding path.
- [ ] Backtest shows positive net expectancy on held-out data.
- [ ] Paper reports show positive expectancy with realistic book-depth simulation.
- [ ] Reports separate directional PnL from non-directional income, and no unknown fill is counted as a position or realized PnL.
- [ ] Live auth path tested with minimal funds and no secret leakage in logs.
- [ ] Daily loss stop, alerts, and rollback plan exercised in paper mode.
- [ ] Bankroll limited to a disposable test amount.

## Low-Level Follow-Ups

These are not real-money blockers, but still worth keeping on the backlog:

| ID | Area | Follow-up |
|----|------|-----------|
| L1 | Monitor | Revisit `_seen_trade_ids` cap if tracked wallets become very high frequency. |
| L2 | CLOB client | Consider making signer thread count configurable if live order throughput grows. |
| L3 | Monitor | Add per-wallet circuit breaking for persistent polling failures. |

## Completed Recent Fixes

- Price-shaped taker fees and fee-aware copy gating landed in PR #82.
- Live geoblock preflight landed in PR #84.
- CLOB fee metadata fallback/use landed in PR #85.
- Profitability timing telemetry landed in PR #86.
- Documented WebSocket heartbeat landed in PR #87.
- `usdcSize` activity notional parsing landed in PR #88.
- Canonical `paper_taker_fee_rate` docs/config cleanup landed in PR #89.
- The paper decision telemetry report landed in `6db5fef`; it is observability, not execution-adjusted expectancy.
- The held-out replay evaluator landed in `75d33e4`; its bundled fixture proves accounting behavior, not profitability.
- Quantity-aware wallet scoring landed in PR #175 (`ca09179`): one ROI per inventory cycle; unpaired sells, income, and open cost stay off that ROI.
- An explicit zero-payout redeem is a realized loss, and a window with no closed cycle reports `trade_count == 0`, in PR #180 (`46265d5`). A missing redeem row is still not a loss.
- Single paper close and atomic SQLite disposal landed in PR #176 (`543970e`). Live mode remains hard-disabled.
- Paper discovery and polling read `/v2/leaderboard` and `/v2/activity` (`data_client.py::leaderboard_rows`, `wallet_rows`). The recent window (`recent_window_days`, default 30) is sent as `time_period=month`.
