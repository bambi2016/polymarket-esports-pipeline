import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from webapp.routers import leaderboard_tracker


def _position(title, pnl, bought, price, timestamp):
    return {
        "title": title,
        "outcome": "Yes",
        "slug": title.lower(),
        "realizedPnl": pnl,
        "totalBought": bought,
        "avgPrice": price,
        "timestamp": timestamp,
    }


def test_summarize_inspect_closed_positions_calculates_requested_metrics():
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    now_ts = now.timestamp()
    positions = [
        _position("day win", 20, 100, 0.5, now_ts - 60),
        _position("week loss", -10, 100, 0.5, now_ts - 2 * 86400),
        _position("month win", 15, 100, 0.5, now_ts - 10 * 86400),
        _position("old loss", -5, 100, 0.5, now_ts - 40 * 86400),
    ]

    summary = leaderboard_tracker._summarize_inspect_closed_positions(positions, now=now)

    assert summary["total_predictions"] == 4
    assert summary["total_volume"] == 200
    assert summary["net_profit"] == 20
    assert summary["total_roi"] == 0.1
    assert summary["recent_24h_roi"] == 0.4
    assert summary["recent_week_roi"] == 0.1
    assert summary["recent_month_roi"] == 0.166667
    assert [item["title"] for item in summary["top_5_profits"]] == ["day win", "month win"]
    assert [item["title"] for item in summary["top_5_losses"]] == ["week loss", "old loss"]


def test_inspect_account_only_pages_through_closed_positions(monkeypatch, capsys):
    wallet = "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c"
    calls = []
    full_page = [_position(f"position-{index}", index, 1, 1, 1) for index in range(300)]
    pages = [full_page, [_position("last", -1, 2, 0.5, 1)]]

    class Response:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    def fake_get(url, params, timeout):
        calls.append((url, params, timeout))
        return Response(pages[len(calls) - 1])

    monkeypatch.setattr(leaderboard_tracker.requests, "get", fake_get)

    result = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account({
        "identifier": wallet,
        "enabled": True,
    }))

    assert result["code"] == 0
    summary = result["data"]["summary"]
    assert summary["total_predictions"] == 301
    assert len(summary["top_5_profits"]) == 5
    assert len(summary["top_5_losses"]) == 1
    assert [call[0] for call in calls] == [
        leaderboard_tracker.DATA_CLOSED_POSITIONS_API,
        leaderboard_tracker.DATA_CLOSED_POSITIONS_API,
    ]
    assert all(call[1]["user"] == wallet for call in calls)
    assert [call[1]["offset"] for call in calls] == [0, 300]
    assert all(call[1]["limit"] == 300 for call in calls)
    assert all(call[1]["sortBy"] == "TIMESTAMP" for call in calls)
    assert all(call[1]["sortDirection"] == "DESC" for call in calls)

    output = capsys.readouterr().out
    for label in (
        "总预测数=",
        "总交易量=",
        "净收益=",
        "总ROI=",
        "最近24小时ROI=",
        "最近一周ROI=",
        "最近一个月ROI=",
        "top-5-profits",
        "top-5-losses",
    ):
        assert label in output
