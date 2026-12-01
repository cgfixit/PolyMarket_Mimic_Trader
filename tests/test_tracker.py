"""Tests for v2 risk-adjusted trader scoring."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest

from polymarket_copier.api.data_client import DataAPIError

from polymarket_copier.core.tracker import (
    ScoredTrader,
    TraderScorer,
    TraderStats,
    TrackerClient,
    TrackerConfig,
    _compute_trader_stats,
    _parse_timestamp,
)


def make_stats(
    pnl=50000,
    win_rate=0.65,
    trades=200,
    pnl_list=None,
    last_trade=None,
) -> TraderStats:
    if pnl_list is None:
        pnl_list = [10.0, -5.0, 20.0, 15.0, -8.0]
    if last_trade is None:
        last_trade = time.time() - 3600  # 1 hour ago
    return TraderStats(
        address="0xabc",
        pseudonym="Tester",
        total_pnl=pnl,
        trade_count=trades,
        win_rate=win_rate,
        pnl_per_trade=pnl_list,
        last_trade_time=last_trade,
    )


class _FakeActivityResponse:
    def __init__(self, data, status=200, reason="OK"):
        self._data = data
        self.status = status
        self.reason = reason

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._data


class _FakeActivitySession:
    def __init__(self, data, status=200, reason="OK"):
        self.data = data
        self.status = status
        self.reason = reason
        self.requests = []

    def get(self, url, params=None):
        self.requests.append((url, params))
        return _FakeActivityResponse(self.data, self.status, self.reason)


class TestTraderStats:
    def test_mean_pnl(self):
        stats = make_stats(pnl_list=[10.0, 20.0, 30.0])
        assert stats.mean_pnl == 20.0

    def test_stddev_pnl(self):
        stats = make_stats(pnl_list=[10.0, 20.0, 30.0])
        assert stats.stddev_pnl > 0

    def test_stddev_single_value_zero(self):
        stats = make_stats(pnl_list=[10.0])
        assert stats.stddev_pnl == 0.0

    def test_sharpe_proxy_positive(self):
        stats = make_stats(pnl_list=[10.0, 12.0, 11.0, 13.0])
        assert stats.sharpe_proxy > 0

    def test_sharpe_proxy_zero_variance_positive_mean(self):
        stats = make_stats(pnl_list=[10.0, 10.0])
        # Zero variance with positive mean → large positive
        assert stats.sharpe_proxy > 0


class TestTraderScorer:
    def test_eligible_trader_scored(self):
        scorer = TraderScorer(TrackerConfig())
        result = scorer.score(make_stats())
        assert result is not None
        assert isinstance(result, ScoredTrader)
        assert result.score > 0

    def test_ineligible_low_pnl(self):
        scorer = TraderScorer(TrackerConfig())
        result = scorer.score(make_stats(pnl=500))
        assert result is None

    def test_ineligible_low_win_rate(self):
        # H16: min_win_rate is no longer a hard gate; replaced with min_expectancy.
        # A 40% win rate trader with positive mean_pnl should pass (expectancy > 0.01).
        # Test low expectancy instead: mean_pnl so small that mean_pnl * log(n+1) < 0.01.
        scorer = TraderScorer(TrackerConfig())
        # mean_pnl = 0.0001; expectancy = 0.0001 * log(201) ~ 0.00053 < 0.01
        result = scorer.score(make_stats(pnl_list=[0.0001, 0.0001, 0.0001, 0.0001, 0.0001]))
        assert result is None

    def test_ineligible_few_trades(self):
        scorer = TraderScorer(TrackerConfig())
        result = scorer.score(make_stats(trades=10))
        assert result is None

    def test_recency_weight_decays(self):
        scorer = TraderScorer(TrackerConfig(half_life_days=14))
        recent = scorer._recency_weight(time.time() - 3600)  # ~1.0
        old = scorer._recency_weight(time.time() - 14 * 86400)  # ~0.5
        assert recent > old
        assert abs(old - 0.5) < 0.05

    def test_recency_weight_never_traded(self):
        scorer = TraderScorer(TrackerConfig())
        assert scorer._recency_weight(0) == 0.0

    def test_score_many_ranks_and_caps(self):
        scorer = TraderScorer(TrackerConfig(max_top_traders=2))
        stats = [
            make_stats(pnl_list=[20.0, 21.0, 19.0, 20.5]),  # consistent → high sharpe
            make_stats(pnl_list=[100.0, -90.0, 80.0, -70.0]),  # volatile → low sharpe
            make_stats(pnl_list=[15.0, 16.0, 14.0, 15.5]),
        ]
        ranked = scorer.score_many(stats)
        assert len(ranked) == 2  # capped at max_top_traders
        assert ranked[0].rank == 1
        assert ranked[1].rank == 2
        assert ranked[0].score >= ranked[1].score


class TestComputeTraderStats:
    def test_round_trip_win(self, sample_activity):
        stats = _compute_trader_stats("0xabc", "Name", 50000, sample_activity)
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0

    def test_descending_activity_is_paired_chronologically(self):
        """Newest-first API rows must still form the correct BUY then SELL round trip."""
        activity = [
            {
                "id": "s1",
                "type": "trade",
                "side": "SELL",
                "market": "m",
                "asset": "a",
                "price": "0.60",
                "size": "100",
                "timestamp": 1_700_001_000,
            },
            {
                "id": "b1",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "0.50",
                "size": "100",
                "timestamp": 1_700_000_000,
            },
        ]

        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)

        assert stats.trade_count == 1
        assert stats.win_rate == 1.0
        assert stats.pnl_per_trade == [pytest.approx(0.2)]

    def test_no_trades_falls_back(self):
        stats = _compute_trader_stats("0xabc", "Name", 50000, [])
        assert stats.win_rate == 0.0
        assert stats.pnl_per_trade == []

    def test_malformed_or_non_finite_price_is_skipped_not_fatal(self):
        # Invalid prices must be skipped silently; the valid round-trip should
        # still be counted. Robustness against dirty API data.
        activity = [
            {
                "id": "bad",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "not-a-number",
                "size": "10",
                "timestamp": 1_700_000_000,
            },
            {
                "id": "non-finite",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "nan",
                "size": "10",
                "timestamp": 1_700_000_000,
            },
            {
                "id": "b1",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "0.50",
                "size": "100",
                "timestamp": 1_700_000_000,
            },
            {
                "id": "s1",
                "type": "trade",
                "side": "SELL",
                "market": "m",
                "asset": "a",
                "price": "0.60",
                "size": "60",
                "timestamp": 1_700_001_000,
            },
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0

    def test_buy_sell_activity_types_are_used_when_side_missing(self):
        activity = [
            {
                "id": "b1",
                "type": "buy",
                "market": "m",
                "asset": "a",
                "price": "0.50",
                "size": "100",
                "timestamp": 1_700_000_000,
            },
            {
                "id": "s1",
                "type": "sell",
                "market": "m",
                "asset": "a",
                "price": "0.60",
                "size": "60",
                "timestamp": 1_700_001_000,
            },
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0
        assert stats.pnl_per_trade == [pytest.approx(0.2)]

    def test_non_trade_types_ignored(self):
        activity = [
            {"id": "x", "type": "transfer", "side": "BUY", "market": "m", "asset": "a", "price": "0.5", "size": "10"},
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.pnl_per_trade == []

    def test_buy_then_redeem_at_one_is_winning_trade(self):
        # Held-to-resolution: buy a token at 0.50, redeem at $1.00 payout.
        # 100 / 0.50 = 200 shares; pnl = (1.0 - 0.5) * 200 = 100.0.
        activity = [
            {
                "id": "b1",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "0.50",
                "size": "100",
                "timestamp": 1_700_000_000,
            },
            {
                "id": "r1",
                "type": "redeem",
                "market": "m",
                "asset": "a",
                "price": "1.0",
                "size": "200",
                "timestamp": 1_700_002_000,
            },
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0
        # buy_shares = 100 / 0.50 = 200; pnl_dollars = (1.0 - 0.5) * 200 = 100.0
        # cost_basis = 0.50 * 200 = 100.0; roi = 100.0 / 100.0 = 1.0 (100% return)
        assert stats.pnl_per_trade == [pytest.approx(1.0)]

    def test_reward_does_not_close_open_buy(self):
        """Non-directional reward income cannot identify a directional position."""
        buy = {
            "id": "b1",
            "type": "trade",
            "side": "BUY",
            "market": "m",
            "asset": "a",
            "price": "0.50",
            "size": "100",
            "timestamp": 1_700_000_000,
        }
        reward = {"id": "r1", "type": "reward", "market": "m", "asset": "a", "timestamp": 1_700_002_000}

        stats = _compute_trader_stats("0xabc", "Name", 50000, [buy, reward])

        assert stats.pnl_per_trade == []
        assert stats.win_rate == 0.0

    def test_blank_asset_redeem_is_not_paired(self):
        """A current-shape redemption without a token cannot close an empty-key buy."""
        buy = {
            "id": "b1",
            "type": "trade",
            "side": "BUY",
            "market": "m",
            "asset": "",
            "price": "0.50",
            "size": "100",
            "timestamp": 1_700_000_000,
        }
        redeem = {
            "id": "r1",
            "type": "redeem",
            "conditionId": "m",
            "asset": "",
            "outcomeIndex": 999,
            "price": 0,
            "usdcSize": "100",
            "timestamp": 1_700_002_000,
        }

        stats = _compute_trader_stats("0xabc", "Name", 50000, [buy, redeem])

        assert stats.pnl_per_trade == []
        assert stats.win_rate == 0.0

    def test_redeem_defaults_to_payout_one_when_no_price(self):
        # No explicit per-share price on the redeem record → default to 1.0.
        activity = [
            {
                "id": "b1",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "0.40",
                "size": "40",
                "timestamp": 1_700_000_000,
            },
            {"id": "r1", "type": "claim", "market": "m", "asset": "a", "timestamp": 1_700_002_000},
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0
        # buy_shares = 40 / 0.40 = 100; pnl_dollars = (1.0 - 0.40) * 100 = 60.0
        # cost_basis = 0.40 * 100 = 40.0; roi = 60.0 / 40.0 = 1.5 (150% return)
        assert stats.pnl_per_trade == [pytest.approx(1.5)]

    def test_buy_without_sell_or_redeem_not_counted(self):
        # Unchanged behavior: an open buy with no realizing event is excluded.
        activity = [
            {
                "id": "b1",
                "type": "trade",
                "side": "BUY",
                "market": "m",
                "asset": "a",
                "price": "0.50",
                "size": "100",
                "timestamp": 1_700_000_000,
            },
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        # No realizing event → no TradeRecord. trade_count is closed cycles, so
        # a still-open buy is 0, not len(activity).
        assert stats.pnl_per_trade == []
        assert stats.win_rate == 0.0
        assert stats.trade_count == 0

    def test_mixed_sell_round_trip_and_held_to_resolution_redeem(self):
        # One actively-sold round-trip plus one held-to-resolution redeem on a
        # different market — both must be counted.
        activity = [
            {
                "id": "b1",
                "type": "trade",
                "side": "BUY",
                "market": "m1",
                "asset": "a1",
                "price": "0.50",
                "size": "100",
                "timestamp": 1_700_000_000,
            },
            {
                "id": "s1",
                "type": "trade",
                "side": "SELL",
                "market": "m1",
                "asset": "a1",
                "price": "0.60",
                "size": "60",
                "timestamp": 1_700_001_000,
            },
            {
                "id": "b2",
                "type": "trade",
                "side": "BUY",
                "market": "m2",
                "asset": "a2",
                "price": "0.20",
                "size": "20",
                "timestamp": 1_700_000_500,
            },
            {
                "id": "r2",
                "type": "redeem",
                "market": "m2",
                "asset": "a2",
                "price": "1.0",
                "size": "100",
                "timestamp": 1_700_003_000,
            },
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.trade_count == 2
        assert stats.win_rate == 1.0
        # round-trip: pnl_dollars=20.0, cost_basis=100.0, roi=0.2
        # redeem: pnl_dollars=80.0, cost_basis=20.0, roi=4.0
        assert sorted(stats.pnl_per_trade) == [pytest.approx(0.2), pytest.approx(4.0)]


class TestRedeemPayoutAndCycleCount:
    """Issue #178: v2 redeem payouts and empty-window cycle counts.

    Data API v2 redeem rows carry price 0 and an explicit usdc_size, including 0.
    A missing payout field still defaults to $1/share. A window with no flat-to-flat
    cycle reports zero cycles, not the raw activity length.
    """

    @staticmethod
    def _v2(
        type_: str,
        *,
        price: float,
        size: float,
        ts: int,
        tx: str,
        usdc_size: float | None,
        side: str | None = None,
    ) -> dict:
        """One v2 activity row: condition_id, token_id, price, size, usdc_size."""
        row = {
            "proxy_wallet": "0x" + "a" * 40,
            "condition_id": "0x" + "1" * 64,
            "token_id": "123",
            "transaction_hash": tx,
            "type": type_,
            "price": price,
            "size": size,
            "timestamp": ts,
        }
        if side is not None:
            row["side"] = side
        if usdc_size is not None:
            row["usdc_size"] = usdc_size
        return row

    def _buy(self, price: float, shares: float, usdc: float, ts: int = 1_700_000_000) -> dict:
        return self._v2("TRADE", price=price, size=shares, usdc_size=usdc, ts=ts, side="BUY", tx="0xbuy")

    def _redeem(self, shares: float, usdc: float | None, ts: int = 1_700_002_000) -> dict:
        return self._v2("REDEEM", price=0, size=shares, usdc_size=usdc, ts=ts, tx="0xredeem")

    def test_one_dollar_payout_redeem_is_a_win(self):
        """usdc_size == size is a $1/share winner. Buy 10 @ 0.40, redeem pays 10."""
        stats = _compute_trader_stats("0xabc", "Name", 50000, [self._buy(0.40, 10, 4.0), self._redeem(10, 10.0)])
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0
        assert stats.pnl_per_trade == [pytest.approx(1.5)]
        assert stats.realized_cost_usdc == pytest.approx(4.0)
        assert stats.realized_proceeds_usdc == pytest.approx(10.0)
        assert stats.open_shares == pytest.approx(0.0)

    def test_zero_payout_redeem_closes_the_lot_as_a_loss(self):
        """An explicit usdc_size of 0 is a total loss, not a $1/share winner."""
        stats = _compute_trader_stats("0xabc", "Name", 50000, [self._buy(0.40, 10, 4.0), self._redeem(10, 0.0)])
        assert stats.trade_count == 1
        assert stats.win_rate == 0.0
        assert stats.pnl_per_trade == [pytest.approx(-1.0)]
        assert stats.realized_cost_usdc == pytest.approx(4.0)
        assert stats.realized_proceeds_usdc == pytest.approx(0.0)
        assert stats.open_shares == pytest.approx(0.0)
        assert stats.worthless_expiry_uncertainty_usdc == pytest.approx(0.0)

    def test_camel_case_zero_payout_is_a_loss(self):
        """The camelCase payout field is the same explicit zero, not a missing field."""
        redeem = self._redeem(10, None)
        redeem["usdcSize"] = 0
        stats = _compute_trader_stats("0xabc", "Name", 50000, [self._buy(0.40, 10, 4.0), redeem])
        assert stats.win_rate == 0.0
        assert stats.pnl_per_trade == [pytest.approx(-1.0)]
        assert stats.realized_proceeds_usdc == pytest.approx(0.0)
        assert stats.open_shares == pytest.approx(0.0)

    def test_half_payout_redeem_is_a_partial_loss(self):
        """usdc_size of 0.5 per share against an 0.80 entry is a partial loss."""
        stats = _compute_trader_stats("0xabc", "Name", 50000, [self._buy(0.80, 10, 8.0), self._redeem(10, 5.0)])
        assert stats.trade_count == 1
        assert stats.win_rate == 0.0
        assert stats.pnl_per_trade == [pytest.approx(-0.375)]
        assert stats.realized_cost_usdc == pytest.approx(8.0)
        assert stats.realized_proceeds_usdc == pytest.approx(5.0)
        assert stats.open_shares == pytest.approx(0.0)

    def test_omitted_payout_field_still_defaults_to_one_dollar(self):
        """No usdc_size key keeps the $1/share fallback. price 0 must not block it."""
        redeem = self._redeem(10, None)
        assert "usdc_size" not in redeem
        stats = _compute_trader_stats("0xabc", "Name", 50000, [self._buy(0.40, 10, 4.0), redeem])
        assert stats.trade_count == 1
        assert stats.win_rate == 1.0
        assert stats.pnl_per_trade == [pytest.approx(1.5)]

    def test_open_inventory_reports_zero_cycles(self):
        """A buy with no sell or redeem is zero cycles, not len(activity)."""
        stats = _compute_trader_stats("0xabc", "Name", 50000, [self._buy(0.40, 10, 4.0)])
        assert stats.trade_count == 0
        assert stats.pnl_per_trade == []
        assert stats.win_rate == 0.0
        assert stats.open_shares == pytest.approx(10.0)

    def test_redeem_window_without_buys_reports_zero_cycles(self):
        """Redeems whose buys fell outside the fetch are not len(activity) cycles."""
        window = [
            self._redeem(10, 0.0, ts=1_700_000_100),
            self._v2("REDEEM", price=0, size=4, usdc_size=0.0, ts=1_700_000_200, tx="0xredeem2"),
        ]
        stats = _compute_trader_stats("0xabc", "Name", 50000, window)
        assert stats.trade_count == 0
        assert stats.pnl_per_trade == []
        assert stats.win_rate == 0.0
        assert stats.unpaired_sell_shares == pytest.approx(14.0)
        assert stats.unpaired_sell_proceeds_usdc == pytest.approx(0.0)


class TestReturnsBasedScoring:
    """pnl_per_trade stores per-trade ROI (return on capital), not dollars."""

    @staticmethod
    def _round_trip(market, entry_price, notional_usdc, exit_price):
        """One BUY/SELL pair. notional_usdc = entry_price * shares (cost basis)."""
        return [
            {
                "id": f"b-{market}",
                "type": "trade",
                "side": "BUY",
                "market": market,
                "asset": f"tok-{market}",
                "price": str(entry_price),
                "size": str(notional_usdc),
                "timestamp": 1_700_000_000,
            },
            {
                "id": f"s-{market}",
                "type": "trade",
                "side": "SELL",
                "market": market,
                "asset": f"tok-{market}",
                "price": str(exit_price),
                "size": "1",
                "timestamp": 1_700_001_000,
            },
        ]

    def test_roi_stored_not_dollars(self):
        # Buy 100 USDC @ 0.50 -> 200 shares; sell @ 0.65.
        # dollars = (0.65-0.50)*200 = 30; cost_basis = 0.50*200 = 100; roi = 0.30
        stats = _compute_trader_stats("0xabc", "Name", 50000, self._round_trip("m", 0.50, 100, 0.65))
        assert stats.pnl_per_trade == [pytest.approx(0.30)]

    def test_same_roi_different_notionals_is_size_independent(self):
        # Three +10% trades on wildly different notionals must yield identical
        # per-trade returns, proving the score no longer tracks position size.
        activity = (
            self._round_trip("small", 0.20, 10, 0.22)  # +10%
            + self._round_trip("medium", 0.50, 1_000, 0.55)  # +10%
            + self._round_trip("large", 0.80, 100_000, 0.88)  # +10%
        )
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.trade_count == 3
        assert stats.pnl_per_trade == [pytest.approx(0.10), pytest.approx(0.10), pytest.approx(0.10)]
        # Identical returns -> zero variance, positive mean.
        assert stats.mean_pnl == pytest.approx(0.10)
        assert stats.stddev_pnl == pytest.approx(0.0)
        assert stats.win_rate == 1.0

    def test_mean_stddev_sharpe_reflect_returns(self):
        # +20% then -10% round-trips.
        activity = (
            self._round_trip("a", 0.50, 1_000, 0.60)  # +20%
            + self._round_trip("b", 0.50, 1_000, 0.45)  # -10%
        )
        stats = _compute_trader_stats("0xabc", "Name", 50000, activity)
        assert stats.pnl_per_trade == [pytest.approx(0.20), pytest.approx(-0.10)]
        assert stats.mean_pnl == pytest.approx(0.05)
        # sharpe = mean / stddev, both on returns
        assert stats.sharpe_proxy == pytest.approx(stats.mean_pnl / stats.stddev_pnl)

    def test_loss_has_negative_roi_and_not_a_win(self):
        stats = _compute_trader_stats("0xabc", "Name", 50000, self._round_trip("m", 0.50, 100, 0.40))
        assert stats.pnl_per_trade == [pytest.approx(-0.20)]
        assert stats.win_rate == 0.0

    def test_total_pnl_stays_dollar_aggregate(self):
        # total_pnl is the leaderboard dollar figure, untouched by ROI scoring.
        stats = _compute_trader_stats("0xabc", "Name", 50000, self._round_trip("m", 0.50, 100, 0.65))
        assert stats.total_pnl == 50000
        # ...while per-trade values are fractional returns, not dollars.
        assert max(stats.pnl_per_trade) < 1.0


class TestParseTimestamp:
    def test_iso_string(self):
        assert _parse_timestamp("2023-11-14T22:13:20+00:00") == pytest.approx(1_700_000_000, abs=1)

    def test_invalid_string_returns_zero(self):
        # L4: invalid timestamps return 0.0 (unknown = stale) instead of time.time()
        # (which fabricated freshness and inflated recency scores).
        assert _parse_timestamp("garbage") == 0.0

    def test_millis_normalized_to_seconds(self):
        assert _parse_timestamp(1_700_000_000_000) == pytest.approx(1_700_000_000, abs=1)

    def test_seconds_passthrough(self):
        assert _parse_timestamp(1_700_000_000) == pytest.approx(1_700_000_000)

    def test_unsupported_type_returns_zero(self):
        # L4: unsupported types (None, list, etc.) return 0.0 (unknown = stale).
        assert _parse_timestamp(None) == 0.0


class TestRefreshPipeline:
    """Exercises TrackerClient.refresh() end-to-end with the network I/O stubbed,
    covering the H15 dual-window intersection and the ranking/caching steps."""

    @pytest.mark.asyncio
    async def test_refresh_returns_ranked_traders_from_dual_windows(self):
        client = TrackerClient(config=TrackerConfig(max_top_traders=5))
        all_window = [
            {"proxyWallet": "0xA", "pnl": 50000, "userName": "A"},
            {"proxyWallet": "0xB", "pnl": 40000, "userName": "B"},
        ]
        recent_window = [{"proxyWallet": "0xA", "pnl": 30000}]  # only 0xA in BOTH windows
        with (
            patch.object(
                client,
                "_fetch_dual_leaderboards",
                new=AsyncMock(return_value=(all_window, recent_window)),
            ),
            patch.object(
                client,
                "_build_trader_stats",
                new=AsyncMock(side_effect=lambda session, entry, **kw: make_stats(pnl_list=[10.0, 12.0, 11.0, 13.0])),
            ),
        ):
            result = await client.refresh()
        # 0xB filtered out (not in recent window); 0xA survives and is ranked.
        assert len(result) == 1
        assert result[0].rank == 1
        assert client.top_traders == result
        assert client.last_refresh() > 0

    @pytest.mark.asyncio
    async def test_refresh_empty_when_a_window_is_empty(self):
        client = TrackerClient()
        with patch.object(
            client,
            "_fetch_dual_leaderboards",
            new=AsyncMock(return_value=([], [{"proxyWallet": "0xA"}])),
        ):
            assert await client.refresh() == []

    @pytest.mark.asyncio
    async def test_refresh_empty_when_no_window_overlap(self):
        client = TrackerClient()
        with patch.object(
            client,
            "_fetch_dual_leaderboards",
            new=AsyncMock(
                return_value=(
                    [{"proxyWallet": "0xA", "pnl": 50000}],
                    [{"proxyWallet": "0xZ", "pnl": 50000}],
                )
            ),
        ):
            # Disjoint windows → no candidates survive the intersection.
            assert await client.refresh() == []

    @pytest.mark.asyncio
    async def test_refresh_skips_failed_stats_fetches(self):
        client = TrackerClient(config=TrackerConfig(max_top_traders=5))
        all_window = [
            {"name": "0xA", "pnl": 50000, "pseudonym": "A"},
            {"name": "0xB", "pnl": 40000, "pseudonym": "B"},
        ]
        recent_window = [{"name": "0xA"}, {"name": "0xB"}]

        async def stats_or_fail(session, entry, **kw):
            if entry["name"] == "0xB":
                raise RuntimeError("activity fetch failed")
            return make_stats(pnl_list=[10.0, 12.0, 11.0, 13.0])

        with (
            patch.object(
                client,
                "_fetch_dual_leaderboards",
                new=AsyncMock(return_value=(all_window, recent_window)),
            ),
            patch.object(
                client,
                "_build_trader_stats",
                new=AsyncMock(side_effect=stats_or_fail),
            ),
        ):
            result = await client.refresh()
        # 0xB's exception is swallowed (gather return_exceptions); 0xA still ranked.
        assert len(result) == 1


class TestTrackerAccessors:
    def test_top_wallet_addresses_empty_before_refresh(self):
        client = TrackerClient()
        assert client.top_wallet_addresses() == []

    def test_last_refresh_zero_before_refresh(self):
        assert TrackerClient().last_refresh() == 0.0

    def test_needs_rebalance_true_when_never_refreshed(self):
        # _last_refresh defaults to 0.0, so the elapsed interval is enormous.
        assert TrackerClient().needs_rebalance is True


class TestTrackerActivityFetch:
    @pytest.mark.asyncio
    async def test_fetch_activity_includes_realizations_and_sort(self):
        """Resolution rows must reach the scorer with their matching BUYs."""
        client = TrackerClient(config=TrackerConfig(activity_fetch_limit=25), data_api="https://data.example")
        session = _FakeActivitySession(
            {"data": [{"id": "t1", "proxy_wallet": "0xabc"}], "pagination": {"next_cursor": None}}
        )

        result = await client._fetch_activity(session, "0xabc")

        assert result == [{"id": "t1", "proxy_wallet": "0xabc"}]
        assert session.requests == [
            (
                "https://data.example/v2/activity",
                {
                    "user": "0xabc",
                    "limit": 25,
                    "type": "TRADE,REDEEM",
                    "sort_direction": "DESC",
                },
            )
        ]

    @pytest.mark.asyncio
    async def test_fetch_activity_rejects_legacy_envelope(self):
        client = TrackerClient(data_api="https://data.example")
        session = _FakeActivitySession({"activity": [{"id": "t1"}]})

        with pytest.raises(DataAPIError, match="envelope"):
            await client._fetch_activity(session, "0xabc")


class TestStatsCache:
    def test_cache_miss_when_empty(self):
        client = TrackerClient()
        assert not client._is_stats_cached("0xA")

    def test_cache_hit_after_population(self):
        client = TrackerClient(config=TrackerConfig(activity_cache_ttl_hours=6.0))
        stats = make_stats()
        client._stats_cache["0xA"] = (stats, time.time())
        assert client._is_stats_cached("0xA")

    def test_cache_miss_when_expired(self):
        client = TrackerClient(config=TrackerConfig(activity_cache_ttl_hours=1.0))
        stats = make_stats()
        # Populate cache with a timestamp 2 hours in the past
        client._stats_cache["0xA"] = (stats, time.time() - 7200)
        assert not client._is_stats_cached("0xA")

    def test_cache_disabled_when_ttl_zero(self):
        client = TrackerClient(config=TrackerConfig(activity_cache_ttl_hours=0.0))
        stats = make_stats()
        client._stats_cache["0xA"] = (stats, time.time())
        # TTL=0 means caching is disabled; always returns False
        assert not client._is_stats_cached("0xA")

    def test_invalidate_specific_address(self):
        client = TrackerClient()
        stats = make_stats()
        client._stats_cache["0xA"] = (stats, time.time())
        client._stats_cache["0xB"] = (stats, time.time())
        client.invalidate_stats_cache("0xA")
        assert "0xA" not in client._stats_cache
        assert "0xB" in client._stats_cache

    def test_invalidate_all(self):
        client = TrackerClient()
        stats = make_stats()
        client._stats_cache["0xA"] = (stats, time.time())
        client._stats_cache["0xB"] = (stats, time.time())
        client.invalidate_stats_cache()
        assert len(client._stats_cache) == 0

    @pytest.mark.asyncio
    async def test_cached_stats_skip_activity_fetch(self):
        """When cache is warm, _fetch_activity should not be called."""
        client = TrackerClient(config=TrackerConfig(activity_cache_ttl_hours=6.0))
        stats = make_stats(pnl_list=[10.0, 12.0])
        client._stats_cache["0xa"] = (stats, time.time())  # normalized key

        fetch_called = []

        async def fake_fetch(session, address):
            fetch_called.append(address)
            return []

        entry = {"name": "0xA", "pnl": 50000, "pseudonym": "A"}
        with patch.object(client, "_fetch_activity", side_effect=fake_fetch):
            result = await client._build_trader_stats(session=None, leaderboard_entry=entry)

        assert result is stats  # returned cached object
        assert fetch_called == []  # no API call made

    @pytest.mark.asyncio
    async def test_force_refresh_bypasses_cache(self):
        """force_refresh=True should ignore cache and re-fetch activity."""
        client = TrackerClient(config=TrackerConfig(activity_cache_ttl_hours=6.0))
        old_stats = make_stats(pnl_list=[10.0])
        client._stats_cache["0xa"] = (old_stats, time.time())

        fresh_trades = [
            {"type": "BUY", "outcomeIndex": "0", "size": "100", "price": "0.5", "timestamp": str(int(time.time()))},
            {
                "type": "SELL",
                "outcomeIndex": "0",
                "size": "100",
                "price": "0.6",
                "timestamp": str(int(time.time()) + 3600),
            },
        ]

        entry = {"name": "0xA", "pnl": 50000, "pseudonym": "A"}
        with patch.object(client, "_fetch_activity", new=AsyncMock(return_value=fresh_trades)):
            result = await client._build_trader_stats(session=AsyncMock(), leaderboard_entry=entry, force_refresh=True)

        # Result is freshly computed (not the old cached object)
        assert result is not old_stats
        # Cache updated with new stats
        assert client._stats_cache["0xa"][0] is result

    @pytest.mark.asyncio
    async def test_build_stats_accepts_current_leaderboard_schema(self):
        client = TrackerClient(config=TrackerConfig(activity_cache_ttl_hours=0.0))
        entry = {"proxyWallet": "0xA", "pnl": 50000, "userName": "Alice"}
        with patch.object(client, "_fetch_activity", new=AsyncMock(return_value=[])):
            result = await client._build_trader_stats(session=AsyncMock(), leaderboard_entry=entry)

        assert result is not None
        assert result.address == "0xa"
        assert result.pseudonym == "Alice"
        assert result.total_pnl == 50000
