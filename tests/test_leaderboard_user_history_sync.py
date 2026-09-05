import asyncio
import sqlite3

from src.utils import database as database_module
from src.utils.database import Database
from webapp.jobs import leaderboard_user_history_sync as history_sync
from webapp.routers import leaderboard_tracker
from webapp.services.admin_store import AdminStore
from webapp.services.scheduled_tasks import ScheduledTaskManager


sync_leaderboard_user_histories = history_sync.sync_leaderboard_user_histories


WALLET_A = "0x1111111111111111111111111111111111111111"
WALLET_B = "0x2222222222222222222222222222222222222222"
NOW = 2_000_000_000


def _activity(wallet, index, timestamp):
    return {
        "proxyWallet": wallet,
        "type": "TRADE",
        "side": "BUY",
        "conditionId": f"condition-{index}",
        "asset": f"asset-{index}",
        "title": f"market-{index}",
        "outcome": "Yes",
        "size": index + 1,
        "usdcSize": (index + 1) * 10,
        "price": 0.5,
        "transactionHash": f"tx-{wallet[-4:]}-{index}",
        "timestamp": timestamp,
    }


def _closed(wallet, index, timestamp):
    return {
        "proxyWallet": wallet,
        "conditionId": f"closed-condition-{index}",
        "asset": f"closed-asset-{index}",
        "title": f"closed-market-{index}",
        "outcome": "Yes",
        "outcomeIndex": 0,
        "avgPrice": 0.4,
        "totalBought": index + 1,
        "realizedPnl": index - 1,
        "timestamp": timestamp,
    }


class FakeHistoryApi:
    def __init__(self, activity, closed_positions):
        self.activity = activity
        self.closed_positions = closed_positions

    def get_activity(self, wallet, params):
        rows = [
            row for row in self.activity.get(wallet, [])
            if int(params.get("start", 0)) <= int(row["timestamp"]) <= int(params.get("end", NOW))
        ]
        reverse = params.get("sortDirection") != "ASC"
        rows.sort(key=lambda row: int(row["timestamp"]), reverse=reverse)
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 100))
        return rows[offset:offset + limit]

    def get_closed_positions(self, wallet, params):
        rows = list(self.closed_positions.get(wallet, []))
        reverse = params.get("sortDirection") != "ASC"
        rows.sort(key=lambda row: int(row["timestamp"]), reverse=reverse)
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 10))
        return rows[offset:offset + limit]


def test_activity_history_splits_time_ranges_past_offset_cap(monkeypatch):
    rows = [_activity(WALLET_A, index, NOW - index) for index in range(6)]
    api = FakeHistoryApi(activity={WALLET_A: rows}, closed_positions={})
    monkeypatch.setattr(history_sync, "ACTIVITY_PAGE_SIZE", 2)
    monkeypatch.setattr(history_sync, "ACTIVITY_OFFSET_CAP", 2)

    fetched, truncated = history_sync.fetch_recent_activity(
        api,
        WALLET_A,
        max_records=5,
        now_timestamp=NOW,
    )

    assert truncated is True
    assert [row["timestamp"] for row in fetched] == [NOW - index for index in range(5)]


def test_history_sync_stores_local_rows_and_reports_over_limit_users(tmp_path, monkeypatch):
    db_path = tmp_path / "pipeline.db"
    db = Database(str(db_path))
    api = FakeHistoryApi(
        activity={
            WALLET_A: [_activity(WALLET_A, index, NOW - index) for index in range(4)],
            WALLET_B: [_activity(WALLET_B, 10, NOW - 10)],
        },
        closed_positions={
            WALLET_A: [_closed(WALLET_A, index, NOW - index) for index in range(3)],
            WALLET_B: [_closed(WALLET_B, 10, NOW - 10)],
        },
    )

    result = sync_leaderboard_user_histories(
        db=db,
        api=api,
        wallets=[WALLET_A, WALLET_A.upper(), WALLET_B],
        activity_limit=3,
        closed_position_limit=2,
        now_timestamp=NOW,
    )

    assert result["total_users"] == 2
    assert result["synced_users"] == 2
    assert result["failed_users"] == 0
    assert result["activity_over_limit_users"] == 1
    assert result["closed_positions_over_limit_users"] == 1
    assert result["any_history_over_limit_users"] == 1

    activity_state = db.get_leaderboard_user_history_state(WALLET_A, "activity")
    closed_state = db.get_leaderboard_user_history_state(WALLET_A, "closed_positions")
    assert activity_state == {
        "record_count": 3,
        "latest_timestamp": NOW,
        "history_truncated": True,
    }
    assert closed_state == {
        "record_count": 2,
        "latest_timestamp": NOW,
        "history_truncated": True,
    }

    local_activity = db.list_leaderboard_user_activity(WALLET_A, limit=10)
    local_closed = db.list_leaderboard_user_closed_positions(WALLET_A, limit=10)
    assert [row["transactionHash"] for row in local_activity] == [
        f"tx-{WALLET_A[-4:]}-0",
        f"tx-{WALLET_A[-4:]}-1",
        f"tx-{WALLET_A[-4:]}-2",
    ]
    assert [row["asset"] for row in local_closed] == ["closed-asset-0", "closed-asset-1"]

    monkeypatch.setattr(database_module, "Database", lambda: db)
    activity_response = asyncio.run(leaderboard_tracker.followed_accounts_activity(
        wallet=WALLET_A,
        limit=10,
        offset=0,
    ))
    closed_response = asyncio.run(leaderboard_tracker.followed_accounts_closed_positions(
        wallet=WALLET_A,
        limit=10,
        offset=0,
        sort_by="end_time",
        sort_dir="desc",
    ))
    assert len(activity_response["data"]) == 3
    assert len(closed_response["data"]) == 2

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "leaderboard_user_activity" in tables
    assert "leaderboard_user_closed_positions" in tables


def test_history_sync_incrementally_adds_new_rows_without_duplicates(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    activity_rows = [_activity(WALLET_B, 1, NOW - 20)]
    closed_rows = [_closed(WALLET_B, 1, NOW - 20)]
    api = FakeHistoryApi(
        activity={WALLET_B: activity_rows},
        closed_positions={WALLET_B: closed_rows},
    )

    first = sync_leaderboard_user_histories(
        db=db,
        api=api,
        wallets=[WALLET_B],
        activity_limit=10,
        closed_position_limit=10,
        now_timestamp=NOW,
    )
    assert first["activity_inserted"] == 1
    assert first["closed_positions_inserted"] == 1

    activity_rows.append(_activity(WALLET_B, 2, NOW - 5))
    closed_rows.append(_closed(WALLET_B, 2, NOW - 5))
    second = sync_leaderboard_user_histories(
        db=db,
        api=api,
        wallets=[WALLET_B],
        activity_limit=10,
        closed_position_limit=10,
        now_timestamp=NOW,
    )

    assert second["activity_inserted"] == 1
    assert second["closed_positions_inserted"] == 1
    assert db.get_leaderboard_user_history_state(WALLET_B, "activity")["record_count"] == 2
    assert db.get_leaderboard_user_history_state(WALLET_B, "closed_positions")["record_count"] == 2


def test_scheduled_task_manager_registers_leaderboard_history_sync(tmp_path):
    store = AdminStore(str(tmp_path / "admin.db"))
    manager = ScheduledTaskManager(store)

    task = manager.get_task("leaderboard_user_history_sync")

    assert task is not None
    assert task.default_cron == "0 9 * * *"
    assert task.enabled is True
