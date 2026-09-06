import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.collect_leaderboard as collector
from webapp.jobs import leaderboard_user_history_sync as history_sync


def test_run_collect_skips_all_period_requests_when_all_top_n_are_zero(monkeypatch):
    calls = []

    monkeypatch.setattr(collector, "_fetch_top_n", lambda period, top_n: calls.append((period, top_n)) or [])
    monkeypatch.setattr(collector, "_fetch_user_by_wallet", lambda period, wallet: (_ for _ in ()).throw(AssertionError(period)))

    result = collector.run_collect(
        db=None,
        top_n_day=0,
        top_n_week=0,
        top_n_month=0,
        top_n_all=0,
    )

    assert calls == []
    assert result["total_candidates"] == 0
    assert result["success"] is True


def test_run_collect_does_not_backfill_disabled_periods(monkeypatch):
    top_calls = []
    backfill_calls = []

    def fake_fetch_top_n(period, top_n):
        top_calls.append((period, top_n))
        if period != "week":
            return []
        return [{
            "proxyWallet": "0x1111111111111111111111111111111111111111",
            "userName": "weekly_user",
            "vol": 1000,
            "pnl": 100,
            "rank": 1,
        }]

    monkeypatch.setattr(collector, "_fetch_top_n", fake_fetch_top_n)
    monkeypatch.setattr(collector, "_fetch_user_by_wallet", lambda period, wallet: backfill_calls.append(period) or None)
    monkeypatch.setattr(collector, "_fetch_user_stats", lambda wallet: {
        "trades": 0,
        "largest_win": 0,
        "profile_views": 0,
        "join_time": "",
    })
    monkeypatch.setattr(collector, "_fetch_position_stats", lambda wallet: {
        "active_positions": 0,
        "position_value": 0,
    })
    monkeypatch.setattr(collector, "_fetch_activity_data", lambda wallet: [])

    class FakeDatabase:
        def get_leaderboard_user_roi_snapshot(self, wallet, data_date=""):
            return {
                "week_roi": 0.1,
                "week_complete": True,
                "week_calculable": True,
                "day_roi": None,
                "month_roi": None,
                "all_roi": None,
                "day_complete": False,
                "month_complete": False,
                "all_complete": False,
                "day_calculable": False,
                "month_calculable": False,
                "all_calculable": False,
                "roi_data_source": "activity_hourly_cashflow",
                "as_of_timestamp": 2_000_000_000,
            }

        def get_leaderboard_tracker_wallets(self):
            return set()

        def get_leaderboard_tracker_latest_insert_wallets(self):
            return set()

        def upsert_leaderboard_trackers(self, entries):
            return {"inserted": len(entries), "updated": 0, "total": len(entries)}

    monkeypatch.setattr(
        history_sync,
        "sync_leaderboard_user_histories",
        lambda **kwargs: {"status": "ok", "errors": []},
    )
    monkeypatch.setattr(
        collector,
        "_refresh_pnl_and_score_entries",
        lambda db, entries: {"pnl_updated": 0, "score_updated": 0, "failed": 0},
    )

    result = collector.run_collect(
        db=FakeDatabase(),
        top_n_day=0,
        top_n_week=1,
        top_n_month=0,
        top_n_all=0,
    )

    assert top_calls == [("week", 1)]
    assert backfill_calls == []
    assert result["total_candidates"] == 1


def test_fetch_top_n_skips_failed_page_and_continues(monkeypatch):
    def fake_fetch_page(time_period, order_by="VOL", offset=0, user_name="", user="", retries=3, none_on_error=False):
        if offset == 20:
            return None
        return [
            {
                "proxyWallet": f"0x{offset + index:040x}",
                "userName": f"user_{offset}_{index}",
                "vol": 1000,
                "pnl": 100,
            }
            for index in range(20)
        ]

    monkeypatch.setattr(collector, "_fetch_page", fake_fetch_page)

    rows = collector._fetch_top_n("all", 60)

    assert len(rows) == 40
    assert rows[0]["userName"] == "user_0_0"
    assert rows[20]["userName"] == "user_40_0"
