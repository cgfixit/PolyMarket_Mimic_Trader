"""Regression tests for the paper-only R1 held-out replay evaluator."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from polymarket_copier.replay import build_heldout_report


FIXTURE = Path(__file__).parent / "fixtures" / "r1_heldout_v1.json"


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class TestHeldoutReplay:
    def test_v1_fixture_reports_selection_costs_and_uncertainty(self):
        """R1 must not turn an unselected or unknown event into measured PnL."""
        report = build_heldout_report(_fixture())

        assert report.selected_wallets == ["0xalpha"]
        assert report.decision_counts == {
            "filled": 1,
            "partial_fill": 1,
            "no_fill": 1,
            "skipped": 2,
            "unknown_fill": 1,
        }
        assert report.skip_reasons == {"not_selected": 1, "stale_trade": 1}
        assert report.unknown_fills == 1
        assert report.net_pnl_usdc == pytest.approx(25.454230)
        assert report.net_expectancy_usdc == pytest.approx(5.090846)

    def test_rejects_holdout_event_at_or_before_training_cutoff(self):
        """The report must fail rather than silently score an event with look-ahead."""
        fixture = _fixture()
        fixture["heldout"][0]["source_timestamp"] = fixture["training_end_timestamp"]

        with pytest.raises(ValueError, match="strictly after training_end_timestamp"):
            build_heldout_report(fixture)

    def test_module_entrypoint_renders_the_fixture_report(self):
        """The documented paper-only command must execute the same evaluator."""
        result = subprocess.run(
            [sys.executable, "-m", "polymarket_copier.replay", str(FIXTURE)],
            check=True,
            capture_output=True,
            text=True,
        )

        rendered = json.loads(result.stdout)
        assert rendered["unknown_fills"] == 1
        assert rendered["skip_reasons"] == {"not_selected": 1, "stale_trade": 1}

    def test_post_cutoff_activity_cannot_change_selection(self):
        """A sale after training_end is not training data (issue #178 finding 4)."""
        baseline = build_heldout_report(_fixture())
        fixture = _fixture()
        cutoff = fixture["training_end_timestamp"]
        fixture["activity_by_wallet"]["0xalpha"].extend(
            [
                {
                    "id": "alpha-future-buy",
                    "type": "TRADE",
                    "side": "BUY",
                    "market": "market-future",
                    "asset": "token-future",
                    "price": 0.80,
                    "usdcSize": 100.0,
                    "timestamp": cutoff + 100,
                },
                {
                    "id": "alpha-future-sell",
                    "type": "TRADE",
                    "side": "SELL",
                    "market": "market-future",
                    "asset": "token-future",
                    "price": 0.20,
                    "usdcSize": 25.0,
                    "timestamp": cutoff + 200,
                },
            ]
        )

        report = build_heldout_report(fixture)

        assert report.selected_wallets == baseline.selected_wallets == ["0xalpha"]
        assert report.decision_counts == baseline.decision_counts
        assert report.net_pnl_usdc == pytest.approx(baseline.net_pnl_usdc)
        assert report.unknown_fills == 1

    def test_replay_ignores_the_wall_clock(self):
        """The same fixture scored two years apart keeps selection, counts, and net."""
        fixture = _clock_fixture()
        cutoff = fixture["training_end_timestamp"]
        with patch("polymarket_copier.core.tracker.time.time", return_value=cutoff):
            at_cutoff = build_heldout_report(fixture)
        with patch("polymarket_copier.core.tracker.time.time", return_value=cutoff + 2 * 365 * 86_400):
            two_years_later = build_heldout_report(fixture)

        assert at_cutoff.selected_wallets == two_years_later.selected_wallets == ["0xalpha"]
        assert at_cutoff.decision_counts == two_years_later.decision_counts
        assert at_cutoff.net_pnl_usdc == pytest.approx(two_years_later.net_pnl_usdc)
        assert at_cutoff.unknown_fills == two_years_later.unknown_fills == 0

    def test_unverifiable_training_times_are_named(self):
        """A v1 board without a snapshot time is listed; a bad activity time is not scored."""
        fixture = _fixture()
        fixture["activity_by_wallet"]["0xalpha"].extend(
            [
                {
                    "id": "alpha-bad-buy",
                    "type": "TRADE",
                    "side": "BUY",
                    "market": "market-bad",
                    "asset": "token-bad",
                    "price": 0.80,
                    "usdcSize": 100.0,
                    "timestamp": "not-a-time",
                },
                {
                    "id": "alpha-bad-sell",
                    "type": "TRADE",
                    "side": "SELL",
                    "market": "market-bad",
                    "asset": "token-bad",
                    "price": 0.20,
                    "usdcSize": 25.0,
                    "timestamp": "not-a-time",
                },
            ]
        )

        report = build_heldout_report(fixture)

        assert report.selected_wallets == ["0xalpha"]
        notes = report.unverifiable_timestamps
        assert any("0xalpha" in note and "no snapshot timestamp" in note for note in notes)
        assert any("alpha-bad-buy" in note for note in notes)
        assert any("alpha-bad-sell" in note for note in notes)

    def test_future_snapshot_timestamp_is_rejected(self):
        """A leaderboard snapshot after the cutoff is look-ahead, not a missing field."""
        fixture = _fixture()
        fixture["leaderboard"]["all"][0]["snapshot_timestamp"] = fixture["training_end_timestamp"] + 1

        with pytest.raises(ValueError, match="snapshot timestamp"):
            build_heldout_report(fixture)


def _clock_fixture() -> dict:
    """Recent Alpha versus an older Beta. Wall-clock recency would swap the winner."""
    cutoff = 1_700_000_000
    day = 86_400

    def cycle(name: str, market: str, end: int, entry: float, exit_price: float) -> list[dict]:
        shares_cash_in = 100.0
        return [
            {
                "id": f"{name}-{market}-buy",
                "type": "TRADE",
                "side": "BUY",
                "market": market,
                "asset": f"token-{market}",
                "price": entry,
                "usdcSize": shares_cash_in,
                "timestamp": end - 50,
            },
            {
                "id": f"{name}-{market}-sell",
                "type": "TRADE",
                "side": "SELL",
                "market": market,
                "asset": f"token-{market}",
                "price": exit_price,
                "usdcSize": shares_cash_in * exit_price / entry,
                "timestamp": end,
            },
        ]

    alpha = cycle("alpha", "recent", cutoff - day, 0.50, 0.75)
    beta = cycle("beta", "old-1", cutoff - 200 * day, 0.50, 0.60) + cycle(
        "beta", "old-2", cutoff - 200 * day + 100, 0.50, 0.60
    )
    return {
        "training_end_timestamp": cutoff,
        "scorer_config": {
            "min_total_pnl": 1000.0,
            "min_trade_count": 1,
            "min_expectancy": 0.01,
            "max_top_traders": 1,
            "half_life_days": 7.0,
        },
        "leaderboard": {
            "all": [
                {"proxyWallet": "0xalpha", "userName": "Alpha", "pnl": 5000.0},
                {"proxyWallet": "0xbeta", "userName": "Beta", "pnl": 4000.0},
            ],
            "recent": [
                {"proxyWallet": "0xalpha", "userName": "Alpha", "pnl": 5000.0},
                {"proxyWallet": "0xbeta", "userName": "Beta", "pnl": 4000.0},
            ],
        },
        "activity_by_wallet": {"0xalpha": alpha, "0xbeta": beta},
        "heldout": [
            {
                "event_id": "alpha-fill",
                "wallet": "0xalpha",
                "source_timestamp": cutoff + 10,
                "outcome": "filled",
                "copy_size_usdc": 100.0,
                "entry_quote_price": 0.50,
                "exit_quote_price": 0.60,
                "fee_rate": 0.02,
                "entry_slippage_pct": 0.0,
                "exit_slippage_pct": 0.0,
            },
            {
                "event_id": "beta-fill",
                "wallet": "0xbeta",
                "source_timestamp": cutoff + 20,
                "outcome": "filled",
                "copy_size_usdc": 100.0,
                "entry_quote_price": 0.40,
                "exit_quote_price": 0.80,
                "fee_rate": 0.02,
                "entry_slippage_pct": 0.0,
                "exit_slippage_pct": 0.0,
            },
        ],
    }
