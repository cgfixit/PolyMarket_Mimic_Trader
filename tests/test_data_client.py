"""Tests for the v2 Data API client."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from polymarket_copier.api.data_client import DataClient
from tests.conftest import FakeResp


@pytest.fixture
def data_client():
    return DataClient(base_url="https://data-api.polymarket.com")


class TestDataClient:
    async def test_get_leaderboard_pages(self, data_client):
        session = MagicMock()
        session.get.side_effect = [
            FakeResp({"data": [{"user_id": "a"}], "pagination": {"next_cursor": "next"}}),
            FakeResp({"data": [{"user_id": "b"}], "pagination": {"next_cursor": None}}),
        ]
        with patch.object(data_client, "_get_session", AsyncMock(return_value=session)):
            assert await data_client.get_leaderboard(limit=2) == [{"user_id": "a"}, {"user_id": "b"}]
        url = "https://data-api.polymarket.com/v2/leaderboard"
        params = {"time_period": "all", "category": "overall", "sort_by": "PNL", "limit": 2}
        assert session.get.call_args_list == [call(url, params=params), call(url, params={**params, "cursor": "next"})]

    async def test_get_wallet_activity_filters_linked_wallets(self, data_client):
        session = MagicMock()
        session.get.return_value = FakeResp(
            {"data": [{"proxy_wallet": "0xABC"}, {"proxy_wallet": "0xother"}], "pagination": {"next_cursor": None}}
        )
        with patch.object(data_client, "_get_session", AsyncMock(return_value=session)):
            assert await data_client.get_wallet_activity("0xabc", limit=2) == [{"proxy_wallet": "0xABC"}]
        session.get.assert_called_once_with(
            "https://data-api.polymarket.com/v2/activity",
            params={"user": "0xabc", "sort_direction": "DESC", "type": "TRADE", "limit": 2},
        )

    @pytest.mark.asyncio
    async def test_close_external_session_not_closed(self):
        mock_session = AsyncMock()
        client = DataClient(session=mock_session)
        await client.close()
        mock_session.close.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_own_session(self, data_client):
        mock_session = AsyncMock()
        mock_session.closed = False
        data_client._session = mock_session
        data_client._external_session = False
        await data_client.close()
        mock_session.close.assert_called_once()


@pytest.mark.parametrize("status, body", [(410, {}), (200, []), (200, {"data": []})])
async def test_invalid_page_is_distinct_from_empty(status, body):
    from polymarket_copier.api.data_client import DataAPIError, leaderboard_rows

    session = MagicMock()
    session.get.return_value = FakeResp(body, status=status)
    with pytest.raises(DataAPIError):
        await leaderboard_rows(session, "https://example.test", "month", 2)
    session.get.return_value = FakeResp({"data": [], "pagination": {"next_cursor": None}})
    assert await leaderboard_rows(session, "https://example.test", "month", 2) == []
