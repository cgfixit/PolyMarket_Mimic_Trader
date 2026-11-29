# /deploy-check — Paper-mode sanity checklist

This revision cannot trade live. `polymarket_copier/main.py::run_bot` raises `ConfigError` when `config.mode == "live"`, before it builds an order session (`tests/test_main.py::test_live_mode_refuses_unsupported_clob_v1`). A green local checklist does not establish funded readiness, venue eligibility, or copy-strategy expectancy.

Do not create a wallet, set `POLY_PRIVATE_KEY`, or place an order to run these checks.

## What to run

From a clean checkout, after `pip install -r requirements.txt` and the CI ad-hoc tools (`pytest`, `ruff`, `mypy`):

1. `pytest -m "not integration"` — the CI test selection. CI runs it on Python 3.12 and 3.13 (`.github/workflows/ci.yml`). `requires-python` is still `>=3.10`; 3.10 and 3.11 are not in that matrix.
2. `ruff check .` and `ruff format --check .`
3. `mypy polymarket_copier --ignore-missing-imports --no-strict-optional`
4. Optional paper start: `python -m polymarket_copier.main --mode paper --config config.yaml`. Paper fills are simulated. They are not live execution evidence.

## How to read the result

Order retries are not a blanket "never retry." The enforced matrix is in `CLAUDE.md` (Money math) and `INVARIANTS.md` section 3:

- Entry FOK/FAK orders are never retried.
- A resting GTC/GTD order may retry once, only for the confirmed-unfilled remainder, and only after cancel-confirm.
- Exit orders may be attempted up to 3 times. The database row closes only after a confirmed non-zero fill.

Wallet-population figures in `README.md` (the secondary 7.6% citation, and the SSRN #6617059 sample) are not this bot's measured copy expectancy. `scripts/paper_metrics_report.py` summarizes paper decisions. It does not prove a live edge.

Source-wallet scoring books one ROI per inventory cycle and leaves unpaired sells, income, and open cost off that ROI (PR #175). A paper position closes once, and the position update plus tax lot commit together (PR #176). See `INVARIANTS.md`.
