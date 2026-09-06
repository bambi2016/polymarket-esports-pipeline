import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor

from scripts.validate_leaderboard_activity_aggregates import reconcile_wallet
from src.utils import database as database_module
from src.utils.database import Database
from webapp.jobs import leaderboard_user_history_sync as history_sync
from webapp.routers import leaderboard_tracker
from webapp.routers import polymarket_stats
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
    assert result["activity_backfill_pending_users"] == 1
    assert result["roi_history_over_limit_users"] == 1
    assert result["closed_positions_over_limit_users"] == 1
    assert result["any_history_over_limit_users"] == 1
    assert result["workers"] == 10

    closed_state = db.get_leaderboard_user_history_state(WALLET_A, "closed_positions")
    assert closed_state == {
        "record_count": 2,
        "latest_timestamp": NOW,
        "history_truncated": True,
    }

    local_activity = db.list_leaderboard_user_activity(WALLET_A, limit=10)
    aggregate_activity = db.list_leaderboard_user_activity_aggregates(WALLET_A)
    local_closed = db.list_leaderboard_user_closed_positions(WALLET_A, limit=10)
    assert local_activity == []
    assert {row["asset"] for row in aggregate_activity} == {
        "asset-0", "asset-1", "asset-2",
    }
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
    assert activity_response["data_source"] == "activity_aggregate"
    assert activity_response["mode"] == "aggregated"
    assert activity_response["history_complete"] is False
    assert activity_response["total"] == 3
    assert activity_response["summary"] == {
        "investedUsdc": 60.0,
        "returnedUsdc": 0.0,
        "netCashPnl": -60.0,
    }
    assert len(closed_response["data"]) == 2

    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "leaderboard_user_activity" in tables
    assert "leaderboard_user_activity_aggregates" in tables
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
    assert db.list_leaderboard_user_activity(WALLET_B, limit=10) == []
    assert len(db.list_leaderboard_user_activity_aggregates(WALLET_B)) == 2
    assert db.get_leaderboard_user_history_state(WALLET_B, "closed_positions")["record_count"] == 2


def _same_position_activity(wallet):
    common = {
        "proxyWallet": wallet,
        "conditionId": "condition-shared",
        "asset": "asset-shared",
        "title": "shared market",
        "outcome": "Yes",
        "icon": "https://example.com/market.png",
    }
    return [
        {**common, "type": "TRADE", "side": "BUY", "size": 100, "usdcSize": 40, "fee": 0.2,
         "price": 0.4, "transactionHash": "buy-1", "timestamp": NOW - 100},
        {**common, "type": "TRADE", "side": "SELL", "size": 20, "usdcSize": 12,
         "price": 0.6, "transactionHash": "sell-1", "timestamp": NOW - 50},
        {**common, "type": "REDEEM", "usdcSize": 80,
         "transactionHash": "redeem-1", "timestamp": NOW - 10},
        {"proxyWallet": wallet, "type": "MAKER_REBATE", "usdcSize": 1.25,
         "transactionHash": "rebate-1", "timestamp": NOW - 5},
    ]


def test_activity_dual_write_is_atomic_and_deduplicated(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    raw_rows = _same_position_activity(WALLET_A)
    records = [history_sync.normalize_activity(row) for row in raw_rows]

    first = db.upsert_leaderboard_user_activity(
        WALLET_A,
        records,
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )
    duplicate = db.upsert_leaderboard_user_activity(
        WALLET_A,
        records,
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    assert first["inserted"] == 4
    assert duplicate["inserted"] == 0
    assert len(db.list_leaderboard_user_activity(WALLET_A, limit=10)) == 4
    bundle = db.get_leaderboard_user_activity_aggregate_bundle(WALLET_A)
    assert len(bundle["positions"]) == 1
    position = bundle["positions"][0]
    assert position["buyFills"] == 1
    assert position["sellFills"] == 1
    assert position["investedUsdc"] == 40
    assert position["returnedUsdc"] == 92
    assert position["feePaidUsdc"] == 0.2
    assert position["feeUnknownFills"] == 1
    assert position["icon"] == "https://example.com/market.png"
    assert bundle["rebates"]["makerRebateUsdc"] == 1.25
    assert db.validate_leaderboard_user_activity_aggregates(WALLET_A)["matches"] is True

    raw_bets, raw_stats = polymarket_stats.aggregate(raw_rows, [], [])
    aggregate_bets, aggregate_stats = polymarket_stats.aggregate_activity_summaries(
        bundle["positions"], bundle["rebates"], bundle["unmatched_redeems"], [], []
    )
    assert len(raw_bets) == len(aggregate_bets)
    for key in ("trade_fills", "buy_fills", "sell_fills", "invested", "returned", "pnl", "rebates"):
        assert aggregate_stats[key] == raw_stats[key]


def test_activity_dual_write_rolls_back_both_sides(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "pipeline.db"))
    record = history_sync.normalize_activity(_same_position_activity(WALLET_A)[0])
    original_aggregate = db._aggregate_activity_records

    def fail_aggregate(conn, wallet, records):
        original_aggregate(conn, wallet, records)
        raise RuntimeError("aggregate failed")

    monkeypatch.setattr(db, "_aggregate_activity_records", fail_aggregate)
    try:
        db.upsert_leaderboard_user_activity(WALLET_A, [record])
    except RuntimeError as exc:
        assert str(exc) == "aggregate failed"
    else:
        raise AssertionError("expected aggregate failure")

    assert db.get_leaderboard_user_history_state(WALLET_A, "activity")["record_count"] == 0
    assert db.list_leaderboard_user_activity_aggregates(WALLET_A) == []
    assert db.get_leaderboard_user_activity_sync_state(WALLET_A)["checked_through_timestamp"] == 0
    with db._get_conn() as conn:
        seen_count = conn.execute(
            "SELECT COUNT(*) FROM leaderboard_user_activity_seen_keys WHERE proxy_wallet = ?",
            (WALLET_A,),
        ).fetchone()[0]
    assert seen_count == 0


def test_activity_aggregate_only_stops_raw_table_growth(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    first_record = history_sync.normalize_activity(_activity(WALLET_A, 1, NOW - 10))
    second_record = history_sync.normalize_activity(_activity(WALLET_A, 2, NOW - 5))
    db.upsert_leaderboard_user_activity(WALLET_A, [first_record], storage_mode="dual_write")
    db.upsert_leaderboard_user_activity(WALLET_A, [second_record], storage_mode="aggregate_only")

    raw = db.list_leaderboard_user_activity(WALLET_A, limit=10)
    aggregates = db.list_leaderboard_user_activity_aggregates(WALLET_A)
    assert len(raw) == 1
    assert len(aggregates) == 2


def test_activity_storage_mode_defaults_to_aggregate_only(monkeypatch):
    monkeypatch.delenv("POLYMARKET_ACTIVITY_STORAGE_MODE", raising=False)

    assert history_sync.activity_storage_mode() == "aggregate_only"


def test_activity_business_api_does_not_read_raw_activity(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "pipeline.db"))
    records = [history_sync.normalize_activity(row) for row in _same_position_activity(WALLET_A)]
    db.upsert_leaderboard_user_activity(
        WALLET_A,
        records,
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    def fail_raw_read(*args, **kwargs):
        raise AssertionError("正式业务不应读取 leaderboard_user_activity")

    monkeypatch.setattr(db, "list_leaderboard_user_activity", fail_raw_read)
    monkeypatch.setattr(database_module, "Database", lambda: db)
    response = asyncio.run(leaderboard_tracker.followed_accounts_activity(
        wallet=WALLET_A,
        limit=10,
        offset=0,
    ))

    assert response["code"] == 0
    assert response["data_source"] == "activity_aggregate"
    assert response["total"] == 1
    assert response["summary"]["investedUsdc"] == 40.0


def test_legacy_activity_migration_keeps_raw_rows(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    records = [history_sync.normalize_activity(row) for row in _same_position_activity(WALLET_B)]
    db.upsert_leaderboard_user_activity(WALLET_B, records)
    raw_before = db.get_leaderboard_user_history_state(WALLET_B, "activity")["record_count"]
    raw_content_before = db.list_leaderboard_user_activity(WALLET_B, limit=100)

    with db._get_conn() as conn:
        for table in (
            "leaderboard_user_activity_aggregates",
            "leaderboard_user_activity_rebates",
            "leaderboard_user_activity_unmatched_redeems",
            "leaderboard_user_activity_seen_keys",
            "leaderboard_user_activity_sync_state",
        ):
            conn.execute(f"DELETE FROM {table}")
        max_id = conn.execute("SELECT MAX(id) FROM leaderboard_user_activity").fetchone()[0]
        conn.execute("""
            UPDATE leaderboard_user_activity_aggregation_migrations
            SET snapshot_max_id = 1, snapshot_timestamp = ?, last_processed_id = 0,
                processed_records = 0, completed = 0, completed_at = ''
            WHERE migration_key = 'activity_v1'
        """, (NOW,))

    preparation = db.prepare_leaderboard_user_activity_migration()
    assert preparation["snapshot_refreshed"] is True
    assert preparation["snapshot_max_id"] == max_id
    result = db.migrate_leaderboard_user_activity_batch(batch_size=2)
    assert result["completed"] is False
    result = db.migrate_leaderboard_user_activity_batch(batch_size=2)
    assert result["completed"] is True
    assert db.get_leaderboard_user_history_state(WALLET_B, "activity")["record_count"] == raw_before
    assert db.list_leaderboard_user_activity(WALLET_B, limit=100) == raw_content_before
    assert db.validate_leaderboard_user_activity_aggregates(WALLET_B)["matches"] is True
    migrated_position = db.list_leaderboard_user_activity_aggregates(WALLET_B)[0]
    assert migrated_position["feePaidUsdc"] == 0.2
    assert migrated_position["feeUnknownFills"] == 1
    assert migrated_position["icon"] == "https://example.com/market.png"
    reconciliation = reconcile_wallet(db, WALLET_B, NOW)
    assert reconciliation["matches"] is True
    assert reconciliation["raw"]["recent_24h_roi"] == reconciliation["aggregate"]["recent_24h_roi"]
    assert reconciliation["raw"]["recent_week_roi"] == reconciliation["aggregate"]["recent_week_roi"]
    assert reconciliation["raw"]["recent_month_roi"] == reconciliation["aggregate"]["recent_month_roi"]
    assert reconciliation["raw"]["total_roi"] == reconciliation["aggregate"]["total_roi"]


def test_history_sync_waits_for_initial_aggregate_migration(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    with db._get_conn() as conn:
        conn.execute("""
            UPDATE leaderboard_user_activity_aggregation_migrations
            SET completed = 0, snapshot_max_id = 10, last_processed_id = 0,
                processed_records = 0, completed_at = ''
            WHERE migration_key = 'activity_v1'
        """)

    result = sync_leaderboard_user_histories(
        db=db,
        api=FakeHistoryApi(activity={}, closed_positions={}),
        wallets=[WALLET_A],
        now_timestamp=NOW,
    )

    assert result["status"] == "paused"
    assert result["reason"] == "activity_aggregate_migration_pending"


def test_same_wallet_syncs_are_serialized(monkeypatch):
    active = 0
    maximum_active = 0

    def fake_locked(*args, **kwargs):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        import time
        time.sleep(0.03)
        active -= 1
        return {"wallet": WALLET_A, "errors": []}

    monkeypatch.setattr(history_sync, "_sync_wallet_locked", fake_locked)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                history_sync._sync_wallet,
                object(),
                object(),
                WALLET_A,
                activity_limit=10,
                closed_position_limit=10,
                now_timestamp=NOW,
            )
            for _ in range(2)
        ]
        [future.result() for future in futures]

    assert maximum_active == 1


def test_redeem_without_asset_matches_unique_aggregate_position(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    buy = {
        "proxyWallet": WALLET_A,
        "type": "TRADE",
        "side": "BUY",
        "conditionId": "condition-redeem",
        "asset": "asset-yes",
        "title": "redeem market",
        "outcome": "Yes",
        "size": 100,
        "usdcSize": 40,
        "transactionHash": "buy-redeem",
        "timestamp": NOW - 100,
    }
    redeem = {
        "proxyWallet": WALLET_A,
        "type": "REDEEM",
        "conditionId": "condition-redeem",
        "asset": "stale-asset",
        "title": "redeem market",
        "outcome": "Yes",
        "usdcSize": 100,
        "transactionHash": "redeem-without-asset",
        "timestamp": NOW - 10,
    }
    db.upsert_leaderboard_user_activity(
        WALLET_A,
        [history_sync.normalize_activity(buy), history_sync.normalize_activity(redeem)],
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    bundle = db.get_leaderboard_user_activity_aggregate_bundle(WALLET_A)
    # Non-exact REDEEM matches stay deferred so a later second position can
    # make the condition/outcome fallback ambiguous without double counting.
    assert len(bundle["unmatched_redeems"]) == 1
    assert bundle["positions"][0]["redeemedUsdc"] == 0
    bets, stats = polymarket_stats.aggregate_activity_summaries(
        bundle["positions"], bundle["rebates"], bundle["unmatched_redeems"], [], []
    )
    assert stats["unmatched_redeems"] == 0
    assert bets[0].pnl == 60


def test_deferred_redeem_becomes_ambiguous_after_later_buy(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    first_buy = {
        "proxyWallet": WALLET_A,
        "type": "TRADE",
        "side": "BUY",
        "conditionId": "condition-later-ambiguous",
        "asset": "asset-a",
        "title": "later ambiguous market",
        "outcome": "Yes",
        "size": 10,
        "usdcSize": 5,
        "transactionHash": "buy-a",
        "timestamp": NOW - 100,
    }
    redeem = {
        "proxyWallet": WALLET_A,
        "type": "REDEEM",
        "conditionId": "condition-later-ambiguous",
        "title": "later ambiguous market",
        "outcome": "Yes",
        "usdcSize": 12,
        "transactionHash": "redeem-before-second-buy",
        "timestamp": NOW - 50,
    }
    second_buy = {
        **first_buy,
        "asset": "asset-b",
        "transactionHash": "buy-b",
        "timestamp": NOW - 10,
    }

    db.upsert_leaderboard_user_activity(
        WALLET_A,
        [
            history_sync.normalize_activity(first_buy),
            history_sync.normalize_activity(redeem),
        ],
    )
    db.upsert_leaderboard_user_activity(
        WALLET_A,
        [history_sync.normalize_activity(second_buy)],
    )

    bundle = db.get_leaderboard_user_activity_aggregate_bundle(WALLET_A)
    assert len(bundle["unmatched_redeems"]) == 1
    assert sum(row["redeemedUsdc"] for row in bundle["positions"]) == 0
    bets, stats = polymarket_stats.aggregate_activity_summaries(
        bundle["positions"], bundle["rebates"], bundle["unmatched_redeems"], [], []
    )
    assert stats["unmatched_redeems"] == 1
    assert stats["estimated_redeem_profit"] == 6
    assert db.validate_leaderboard_user_activity_aggregates(WALLET_A)["matches"] is True


def test_ambiguous_redeem_remains_individual_estimate(tmp_path):
    db = Database(str(tmp_path / "pipeline.db"))
    rows = []
    for asset in ("asset-a", "asset-b"):
        rows.append({
            "proxyWallet": WALLET_A,
            "type": "TRADE",
            "side": "BUY",
            "conditionId": "condition-ambiguous",
            "asset": asset,
            "title": "ambiguous market",
            "outcome": "Yes",
            "size": 10,
            "usdcSize": 5,
            "transactionHash": f"buy-{asset}",
            "timestamp": NOW - 100,
        })
    rows.append({
        "proxyWallet": WALLET_A,
        "type": "REDEEM",
        "conditionId": "condition-ambiguous",
        "title": "ambiguous market",
        "outcome": "Yes",
        "usdcSize": 12,
        "transactionHash": "redeem-ambiguous",
        "timestamp": NOW - 10,
    })
    db.upsert_leaderboard_user_activity(
        WALLET_A,
        [history_sync.normalize_activity(row) for row in rows],
    )

    bundle = db.get_leaderboard_user_activity_aggregate_bundle(WALLET_A)
    assert len(bundle["unmatched_redeems"]) == 1
    bets, stats = polymarket_stats.aggregate_activity_summaries(
        bundle["positions"], bundle["rebates"], bundle["unmatched_redeems"], [], []
    )
    assert stats["unmatched_redeems"] == 1
    assert stats["estimated_redeem_profit"] == 6
    assert len([bet for bet in bets if bet.estimated]) == 1


def test_scheduled_task_manager_registers_leaderboard_history_sync(tmp_path):
    store = AdminStore(str(tmp_path / "admin.db"))
    manager = ScheduledTaskManager(store)

    task = manager.get_task("leaderboard_user_history_sync")

    assert task is not None
    assert task.default_cron == "0 9 * * *"
    assert task.enabled is True
