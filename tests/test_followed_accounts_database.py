from src.utils.database import Database
from webapp.services.stats import StatsService


def test_followed_accounts_list_uses_latest_tracker_per_wallet(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    wallet = "0xc8b9a30184244d427169cf62485dde6041b2b836"

    assert db.add_followed_account({
        "proxy_wallet": wallet,
        "user_name": "SnowLover7",
        "status": "enabled",
    })
    db.upsert_leaderboard_trackers([
        {
            "proxy_wallet": wallet,
            "user_name": "SnowLover7",
            "active_positions": 50,
            "position_value": 247200.0,
            "all_roi": 0.0788,
            "data_date": "2026-08-25",
            "created_at": "2026-08-25 22:11:17",
        },
        {
            "proxy_wallet": wallet,
            "user_name": "SnowLover7",
            "active_positions": 50,
            "position_value": 254577.02,
            "all_roi": 0.0783,
            "data_date": "2026-08-28",
            "created_at": "2026-08-28 18:01:04",
        },
    ])

    page = db.list_followed_accounts(limit=20, offset=0)

    assert page["total"] == 1
    assert len(page["items"]) == 1
    assert page["items"][0]["proxy_wallet"] == wallet
    assert page["items"][0]["data_date"] == "2026-08-28"
    assert page["items"][0]["position_value"] == 254577.02


def test_followed_position_monitor_uses_latest_tracker_per_wallet(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    wallet = "0xc8b9a30184244d427169cf62485dde6041b2b836"

    assert db.add_followed_account({
        "proxy_wallet": wallet,
        "user_name": "SnowLover7",
        "status": "enabled",
    })
    db.upsert_leaderboard_trackers([
        {
            "proxy_wallet": wallet,
            "position_value": 247200.0,
            "day_roi": -0.9,
            "data_date": "2026-08-25",
            "created_at": "2026-08-25 22:11:17",
        },
        {
            "proxy_wallet": wallet,
            "position_value": 254577.02,
            "day_roi": 0.1,
            "data_date": "2026-08-28",
            "created_at": "2026-08-28 18:01:04",
        },
    ])

    rows = db.list_enabled_followed_accounts_for_position_monitor()

    assert len(rows) == 1
    assert rows[0]["proxy_wallet"] == wallet
    assert rows[0]["position_value"] == 254577.02


def test_followed_accounts_support_copying_status_and_filter(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    wallet = "0xc8b9a30184244d427169cf62485dde6041b2b836"

    assert db.add_followed_account({
        "proxy_wallet": wallet,
        "user_name": "SnowLover7",
        "status": "enabled",
    })
    assert db.update_followed_account_status(wallet, "copying")

    page = db.list_followed_accounts(limit=20, offset=0, status="copying")

    assert page["total"] == 1
    assert page["items"][0]["status"] == "copying"


def test_update_leaderboard_tracker_position_stats_updates_value_and_count(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    wallet = "0xc8b9a30184244d427169cf62485dde6041b2b836"

    result = db.upsert_leaderboard_trackers([{
        "proxy_wallet": wallet,
        "user_name": "SnowLover7",
        "data_date": "2026-09-03",
        "position_value": 100.0,
        "active_positions": 2,
    }])

    assert result["total"] == 1
    assert db.update_leaderboard_tracker_position_stats(wallet, 1234.56, 7)

    tracker = db.get_leaderboard_tracker(wallet)
    assert tracker["position_value"] == 1234.56
    assert tracker["active_positions"] == 7


def test_business_lists_use_roi_snapshots_and_put_missing_values_last(tmp_path):
    db_path = tmp_path / "test.db"
    db = Database(str(db_path))
    wallet_a = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    wallet_b = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    data_date = "2026-09-06"
    db.upsert_leaderboard_trackers([
        {
            "proxy_wallet": wallet_a,
            "user_name": "snapshot-user",
            "day_roi": -9.0,
            "week_roi": -9.0,
            "month_roi": -9.0,
            "all_roi": -9.0,
            "data_date": data_date,
        },
        {
            "proxy_wallet": wallet_b,
            "user_name": "missing-user",
            "day_roi": 99.0,
            "week_roi": 99.0,
            "month_roi": 99.0,
            "all_roi": 99.0,
            "data_date": data_date,
        },
    ])
    db.upsert_leaderboard_user_roi_snapshot({
        "proxy_wallet": wallet_a,
        "data_date": data_date,
        "as_of_timestamp": 2_000_000_000,
        "day_roi": 0.12,
        "week_roi": 0.25,
        "month_roi": 0.3,
        "all_roi": 0.4,
        "recent_trades_roi_n": 30,
        "recent_trades_roi": 0.2,
        "recent_trades_count": 30,
        "recent_trades_invested": 1000000,
        "recent_trades_returned": 1200000,
        "recent_trades_profit": 200000,
        "day_complete": True,
        "week_complete": True,
        "month_complete": True,
        "all_complete": True,
        "day_calculable": True,
        "week_calculable": True,
        "month_calculable": True,
        "all_calculable": True,
        "roi_data_source": "activity_hourly_cashflow",
    })
    for wallet in (wallet_a, wallet_b):
        assert db.add_followed_account({"proxy_wallet": wallet, "status": "enabled"})

    leaderboard = StatsService(str(db_path)).get_leaderboard_trackers(
        data_date=data_date,
        sort_by="day_roi",
        sort_dir="desc",
    )
    followed = db.list_followed_accounts(sort_by="day_roi", sort_dir="desc")

    assert [item["proxy_wallet"] for item in leaderboard["items"]] == [wallet_a, wallet_b]
    assert leaderboard["items"][0]["day_roi"] == 0.12
    assert leaderboard["items"][0]["roi_data_source"] == "activity_hourly_cashflow"
    assert leaderboard["items"][1]["day_roi"] is None
    assert [item["proxy_wallet"] for item in followed["items"]] == [wallet_a, wallet_b]
    assert followed["items"][0]["all_roi"] == 0.4
    assert followed["items"][1]["all_roi"] is None

    recent_leaderboard = StatsService(str(db_path)).get_leaderboard_trackers(
        data_date=data_date,
        sort_by="recent_trades_roi",
        sort_dir="desc",
    )
    recent_followed = db.list_followed_accounts(
        sort_by="recent_trades_roi",
        sort_dir="desc",
    )
    assert [item["proxy_wallet"] for item in recent_leaderboard["items"]] == [wallet_a, wallet_b]
    assert recent_leaderboard["items"][0]["recent_trades_roi"] == 0.2
    assert recent_leaderboard["items"][0]["recent_trades_count"] == 30
    assert [item["proxy_wallet"] for item in recent_followed["items"]] == [wallet_a, wallet_b]
    assert recent_followed["items"][0]["recent_trades_roi"] == 0.2

    db.upsert_leaderboard_user_roi_snapshot({
        "proxy_wallet": wallet_a,
        "data_date": data_date,
        "as_of_timestamp": 2_000_000_001,
        "day_roi": 0.12,
        "week_roi": 0.25,
        "month_roi": 0.3,
        "all_roi": 0.4,
        "day_complete": False,
        "week_complete": True,
        "month_complete": True,
        "all_complete": True,
        "day_calculable": True,
        "week_calculable": True,
        "month_calculable": True,
        "all_calculable": True,
    })
    assert StatsService(str(db_path)).get_leaderboard_trackers(
        data_date=data_date,
        min_day_roi=0.05,
    )["total"] == 0
    assert db.list_followed_accounts(min_day_roi=0.05)["total"] == 0
