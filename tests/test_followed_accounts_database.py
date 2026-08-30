from src.utils.database import Database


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
