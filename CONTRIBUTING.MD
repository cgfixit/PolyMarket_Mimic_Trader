# Contributing to PolyMarket_Mimic_Trader

Thanks for your interest in contributing! This project is a Polymarket copy-trading bot with range-relative risk management. Contributions that improve correctness, safety, or test coverage are especially welcome.

## Getting Started

### 1. Fork and clone

```bash
git clone https://github.com/<your-username>/PolyMarket_Mimic_Trader.git
cd PolyMarket_Mimic_Trader
```

### 2. Set up a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Run the test suite

```bash
pytest -v
```

Tests run fully offline with mocked API responses. CI (`.github/workflows/ci.yml`) runs `pytest -m "not integration"` on Python 3.12 and 3.13, plus `ruff check .`, `ruff format --check .`, and `mypy polymarket_copier --ignore-missing-imports --no-strict-optional`. `requires-python` is still `>=3.10`; 3.10 and 3.11 are not in that matrix. A frozen local test count is not a gate.

### 4. Run the linter

```bash
pip install ruff
ruff check .
ruff format --check .   # CI enforces formatting too — a bare `ruff check` alone will not catch this
```

## Development Workflow

1. **Create a feature branch** from `main`:
   ```bash
   git checkout -b feature/your-feature-name
   ```

2. **Make your changes** following the guidelines below.

3. **Add or update tests** — every bug fix should include a regression test; every new feature should include unit tests. Integration tests in `tests/test_integration.py` are required for changes to the monitor-copier wiring.

4. **Verify locally:**
   ```bash
   pytest -m "not integration"   # CI test selection
   ruff check .                   # No lint errors
   ruff format --check .          # Formatting matches (CI gate)
   mypy polymarket_copier --ignore-missing-imports --no-strict-optional
   ```

5. **Commit with a clear message** describing *why*, not just *what*:
   ```bash
   git commit -m "Fix trailing stop never persisting peak to SQLite

   evaluate() mutates pos.peak_price in-place, so the subsequent
   comparison was always False. Capture prev_peak before the call."
   ```

6. **Open a PR** against `main` with a description of what changed and why.

## Code Guidelines

### Architecture rules

- **Never place a live order without calling `RiskManager.build_position()` first.** It enforces the exposure cap. Bypassing it will breach market concentration limits.
- **Never use flat-percentage TP/SL.** The `_compute_thresholds()` method in `risk_manager.py` is the only acceptable way to compute take-profit and stop-loss prices.
- **Never enter a market resolving within 24 hours.** Liquidity collapses near resolution.
- **Follow the order retry matrix.** Entry FOK/FAK orders are never retried. A resting GTC/GTD order may retry once, only for the confirmed-unfilled remainder. Exit orders may be attempted up to 3 times, and the database row closes only after a confirmed non-zero fill. The source of truth is `CLAUDE.md` (Money math) and `INVARIANTS.md` section 3. Do not add a retry around a failed entry.
- **Paper mode is the only supported runtime.** `main.py::run_bot` raises `ConfigError` when `mode == "live"`, before it creates an order session. Do not weaken that check. `INVARIANTS.md` records the separate credential re-check that still runs on a `--mode live` override before the hard disable.

### Style

- **Python 3.10+** compatibility required (`requires-python = ">=3.10"` in `pyproject.toml`; use `from __future__ import annotations`)
- **Ruff** for linting — the project config is in `pyproject.toml`
- **No comments explaining *what*** — use clear names instead. Only comment *why* when it's non-obvious.
- **Async/await correctness** — if a callback is `async def`, the caller must `await` it. The integration tests in `test_integration.py` exist specifically to catch un-awaited coroutine regressions.

### Testing

| Test type | Location | When to add |
|-----------|----------|-------------|
| Unit tests | `tests/test_<module>.py` | Every change |
| Integration tests | `tests/test_integration.py` | Changes to monitor/copier/portfolio wiring |
| Risk manager tests | `tests/test_risk_manager.py` | Changes to TP/SL/trailing/exposure logic |

All external API calls must be mocked. Tests must run offline and complete in under 5 seconds.

### Project layout

```
polymarket_copier/
├── api/           # API client wrappers (Data, Gamma, CLOB)
├── core/          # Business logic (tracker, monitor, copier, risk, portfolio)
├── models/        # Pydantic data models
├── utils/         # Logging
├── config.py      # Configuration loading
└── main.py        # CLI entrypoint
tests/             # Pytest test suite
```

## What We're Looking For

High-impact contributions:

- **Bug fixes** with regression tests
- **Leave scoring and closes alone unless asked.** Wallet ROI is quantity-aware FIFO in `tracker.py::_compute_trader_stats` (PR #175). `_build_trader_stats` only fetches activity and calls that function. A paper close is one simulated SELL plus one SQLite transaction in `portfolio.py::close_position` (PR #176). Changes to ROI, score weights, or close semantics are Tier 2 in `CLAUDE.md`.
- **Do not route runtime reads through the `DataClient` class.** Discovery and polling already use `data_client.py::leaderboard_rows` and `wallet_rows`. The class is retained for tests; deleting it is ask-first.
- **Daily-loss reset is already UTC.** `risk_manager.py::_midnight_utc` uses a timezone-aware UTC midnight. Do not reintroduce `time.mktime` local math.
- **Additional risk controls** — e.g. correlation-aware position sizing across related markets, only with an explicit maintainer request. The current backlog is `next_steps.md`.

## Code of Conduct

Be respectful, constructive, and focused on the code. This is a small project — keep discussions on-topic and PRs focused on a single concern.

## Questions?

Open an issue or reach out to [contact@cgfixit.com](mailto:contact@cgfixit.com).
