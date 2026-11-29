"""FIFO share matching for source-wallet scoring (issue #167).

``_compute_trader_stats`` used to pop an entire buy lot on the first sell.
A 1-share sale then priced the whole position, and later sells were dropped.
These tests pin quantity conservation and a realized-cost ROI denominator.
"""

from __future__ import annotations

import pytest

from polymarket_copier.core.tracker import _compute_trader_stats


def _trade(
    trade_id: str,
    side: str,
    price: float,
    size: float,
    ts: int,
    *,
    market: str = "m",
    asset: str = "a",
) -> dict:
    return {
        "id": trade_id,
        "type": "trade",
        "side": side,
        "market": market,
        "asset": asset,
        "price": price,
        "size": size,
        "timestamp": ts,
    }


def _stats(activity: list[dict]):
    return _compute_trader_stats("0xabc", "Name", 50_000, activity)


class TestFifoSellQuantity:
    """Issue #167: matched ROI uses realized cost of the shares actually sold."""

    def test_split_sale_is_a_realized_loss_not_the_first_fill(self):
        """Buy 100 @ 0.50, sell 1 @ 0.75, sell 99 @ 0.25.

        Cost 50.00, proceeds 25.50, net -24.50. The old scorer popped the
        whole buy on the 1-share sale and reported +50%.
        """
        activity = [
            _trade("b", "BUY", 0.50, 100, 1_700_000_000),
            _trade("s1", "SELL", 0.75, 1, 1_700_000_100),
            _trade("s2", "SELL", 0.25, 99, 1_700_000_200),
        ]

        stats = _stats(activity)

        assert stats.realized_cost_usdc == pytest.approx(50.00)
        assert stats.realized_proceeds_usdc == pytest.approx(25.50)
        assert stats.realized_proceeds_usdc - stats.realized_cost_usdc == pytest.approx(-24.50)
        assert stats.pnl_per_trade == [pytest.approx(-24.50 / 50.00)]
        assert stats.mean_pnl < 0
        assert stats.win_rate == 0.0
        assert stats.trade_count == 1
        assert stats.open_shares == pytest.approx(0.0)
        assert stats.worthless_expiry_uncertainty_usdc == pytest.approx(0.0)
        assert stats.unpaired_sell_shares == pytest.approx(0.0)
        assert stats.income_usdc == pytest.approx(0.0)

    def test_same_proceeds_split_across_fills_match_one_sale(self):
        """Several fills that sell the same shares for the same cash match one sale."""
        one_fill = [
            _trade("b", "BUY", 0.50, 100, 1_700_000_000),
            _trade("s", "SELL", 0.255, 100, 1_700_000_100),
        ]
        # 40 * 0.30 + 60 * 0.225 = 12 + 13.5 = 25.50, same cash as 100 * 0.255.
        many_fills = [
            _trade("b", "BUY", 0.50, 100, 1_700_000_000),
            _trade("s1", "SELL", 0.30, 40, 1_700_000_100),
            _trade("s2", "SELL", 0.225, 60, 1_700_000_200),
        ]

        single = _stats(one_fill)
        split = _stats(many_fills)

        assert single.realized_cost_usdc == pytest.approx(50.00)
        assert split.realized_cost_usdc == pytest.approx(single.realized_cost_usdc)
        assert split.realized_proceeds_usdc == pytest.approx(single.realized_proceeds_usdc)
        assert split.realized_proceeds_usdc == pytest.approx(25.50)
        assert split.pnl_per_trade == [pytest.approx(single.pnl_per_trade[0])]
        assert split.mean_pnl < 0
        assert split.open_shares == pytest.approx(0.0)
        assert split.unpaired_sell_shares == pytest.approx(0.0)

    def test_sale_spanning_several_buys_conserves_shares_and_books_the_loss(self):
        """One sell consumes two buy lots; ROI uses their combined realized cost."""
        activity = [
            _trade("b1", "BUY", 0.25, 40, 1_700_000_000),
            _trade("b2", "BUY", 0.75, 60, 1_700_000_050),
            _trade("s", "SELL", 0.40, 100, 1_700_000_100),
        ]

        stats = _stats(activity)

        # Cost 40*0.25 + 60*0.75 = 10 + 45 = 55. Proceeds 100*0.40 = 40.
        assert stats.realized_cost_usdc == pytest.approx(55.00)
        assert stats.realized_proceeds_usdc == pytest.approx(40.00)
        assert stats.realized_proceeds_usdc - stats.realized_cost_usdc == pytest.approx(-15.00)
        assert stats.pnl_per_trade == [pytest.approx(-15.00 / 55.00)]
        assert stats.mean_pnl < 0
        assert stats.win_rate == 0.0
        assert stats.trade_count == 1
        assert stats.open_shares == pytest.approx(0.0)
        assert stats.unpaired_sell_shares == pytest.approx(0.0)

    def test_partial_sale_keeps_the_unsold_quantity_open(self):
        """A 1-share sale must not close the other 99 shares at the sale price."""
        activity = [
            _trade("b", "BUY", 0.50, 100, 1_700_000_000),
            _trade("s", "SELL", 0.75, 1, 1_700_000_100),
        ]

        stats = _stats(activity)

        assert stats.realized_cost_usdc == pytest.approx(0.50)
        assert stats.realized_proceeds_usdc == pytest.approx(0.75)
        assert stats.pnl_per_trade == [pytest.approx(0.50)]
        assert stats.open_shares == pytest.approx(99.0)
        assert stats.worthless_expiry_uncertainty_usdc == pytest.approx(49.50)
        assert stats.unpaired_sell_shares == pytest.approx(0.0)
        assert stats.income_usdc == pytest.approx(0.0)

    def test_sell_then_redeem_of_the_remainder_is_one_cycle(self):
        """A later redemption closes only the shares the sale did not consume."""
        activity = [
            _trade("b", "BUY", 0.50, 100, 1_700_000_000),
            _trade("s", "SELL", 0.40, 50, 1_700_000_100),
            {
                "id": "r",
                "type": "redeem",
                "market": "m",
                "asset": "a",
                "price": 1.0,
                "size": 50,
                "timestamp": 1_700_000_200,
            },
        ]

        stats = _stats(activity)

        # Sold 50 @ 0.40 (proceeds 20) and redeemed 50 @ 1 (proceeds 50). Cost 50.
        assert stats.realized_cost_usdc == pytest.approx(50.00)
        assert stats.realized_proceeds_usdc == pytest.approx(70.00)
        assert stats.pnl_per_trade == [pytest.approx(20.00 / 50.00)]
        assert stats.trade_count == 1
        assert stats.open_shares == pytest.approx(0.0)
        assert stats.unpaired_sell_shares == pytest.approx(0.0)

    def test_sequential_round_trips_stay_separate_observations(self):
        """Going flat emits one return; the next buy starts a new cycle."""
        activity = [
            _trade("b1", "BUY", 0.40, 10, 1_700_000_000),
            _trade("s1", "SELL", 0.50, 10, 1_700_000_100),
            _trade("b2", "BUY", 0.50, 10, 1_700_000_200),
            _trade("s2", "SELL", 0.40, 10, 1_700_000_300),
        ]

        stats = _stats(activity)

        assert stats.trade_count == 2
        assert stats.pnl_per_trade == [pytest.approx(0.25), pytest.approx(-0.20)]
        assert stats.realized_cost_usdc == pytest.approx(9.0)
        assert stats.realized_proceeds_usdc == pytest.approx(9.0)
        assert stats.open_shares == pytest.approx(0.0)

    def test_unpaired_sell_income_and_open_inventory_do_not_enter_roi(self):
        """Unmatched sells, reward cash, and still-open buys stay out of matched ROI."""
        activity = [
            _trade("b", "BUY", 0.50, 10, 1_700_000_000),
            {
                "id": "reward",
                "type": "reward",
                "market": "m",
                "asset": "a",
                "usdcSize": 3.0,
                "timestamp": 1_700_000_050,
            },
            _trade("orphan", "SELL", 0.40, 2, 1_700_000_100, market="other", asset="other"),
        ]

        stats = _stats(activity)

        assert stats.pnl_per_trade == []
        assert stats.win_rate == 0.0
        assert stats.realized_cost_usdc == pytest.approx(0.0)
        assert stats.realized_proceeds_usdc == pytest.approx(0.0)
        assert stats.income_usdc == pytest.approx(3.0)
        assert stats.unpaired_sell_shares == pytest.approx(2.0)
        assert stats.unpaired_sell_proceeds_usdc == pytest.approx(0.80)
        assert stats.open_shares == pytest.approx(10.0)
        assert stats.worthless_expiry_uncertainty_usdc == pytest.approx(5.0)

    def test_oversell_keeps_the_extra_shares_unpaired(self):
        """Shares sold beyond open inventory are not given a zero-cost win."""
        activity = [
            _trade("b", "BUY", 0.50, 10, 1_700_000_000),
            _trade("s", "SELL", 0.80, 14, 1_700_000_100),
        ]

        stats = _stats(activity)

        assert stats.realized_cost_usdc == pytest.approx(5.0)
        assert stats.realized_proceeds_usdc == pytest.approx(8.0)
        assert stats.pnl_per_trade == [pytest.approx(0.60)]
        assert stats.unpaired_sell_shares == pytest.approx(4.0)
        assert stats.unpaired_sell_proceeds_usdc == pytest.approx(3.2)
        assert stats.open_shares == pytest.approx(0.0)
        assert stats.worthless_expiry_uncertainty_usdc == pytest.approx(0.0)
