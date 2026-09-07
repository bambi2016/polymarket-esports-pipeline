import math
from datetime import datetime

from src.utils.database import Database
from webapp.jobs import leaderboard_user_history_sync as history_sync
from webapp.services.account_activity_roi import (
    DEFAULT_RECENT_TRADES_ROI_N,
    get_recent_trades_roi_n,
    normalize_recent_trades_roi_n,
    SNAPSHOT_TIMEZONE,
    calculate_wallet_activity_rois,
)
from webapp.services.admin_store import AdminStore


WALLET = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
NOW = 2_000_001_800


def _activity(index, timestamp, activity_type="TRADE", side="", amount=0):
    return {
        "proxyWallet": WALLET,
        "type": activity_type,
        "side": side,
        "conditionId": f"condition-{index}",
        "asset": f"asset-{index}",
        "size": amount,
        "usdcSize": amount,
        "price": 1,
        "transactionHash": f"tx-{index}",
        "timestamp": timestamp,
    }


def _records(rows):
    return [history_sync.normalize_activity(row) for row in rows]


def test_hourly_cashflow_includes_supported_types_and_counts_ignored(tmp_path):
    db = Database(str(tmp_path / "roi.db"))
    rows = [
        _activity("buy", NOW, side="BUY", amount=100),
        _activity("sell", NOW, side="SELL", amount=40),
        _activity("redeem", NOW, activity_type="REDEEM", amount=30),
        _activity("maker", NOW, activity_type="MAKER_REBATE", amount=2),
        _activity("taker", NOW, activity_type="TAKER_REBATE", amount=3),
        _activity("reward", NOW, activity_type="REWARD", amount=4),
        _activity("referral", NOW, activity_type="REFERRAL_REWARD", amount=5),
    ]
    for index, activity_type in enumerate(
        ("DEPOSIT", "WITHDRAWAL", "SPLIT", "MERGE", "CONVERSION", "UNKNOWN")
    ):
        rows.append(_activity(f"ignored-{index}", NOW, activity_type=activity_type, amount=999))

    first = db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )
    duplicate = db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )
    result = calculate_wallet_activity_rois(db, WALLET, as_of_timestamp=NOW, save_snapshot=True)

    assert first["hourly_inserted"] == 13
    assert duplicate["hourly_inserted"] == 0
    assert result["ignored_activity_count"] == 6
    assert result["periods"]["day"]["buy_usdc_micros"] == 100_000_000
    assert result["periods"]["day"]["cashflow_usdc_micros"] == -16_000_000
    for period in ("day", "week", "month", "all"):
        assert math.isclose(result[f"{period}_roi"], -0.16)
        assert result[f"{period}_complete"] is True
        assert result[f"{period}_calculable"] is True

    snapshot = db.get_leaderboard_user_roi_snapshot(WALLET)
    expected_date = datetime.fromtimestamp(
        NOW,
        tz=SNAPSHOT_TIMEZONE,
    ).date().isoformat()
    assert snapshot["data_date"] == expected_date
    assert snapshot["roi_data_source"] == "activity_hourly_cashflow"


def test_utc_hour_windows_and_sell_only_window(tmp_path):
    db = Database(str(tmp_path / "windows.db"))
    base_hour = (NOW // 3600) * 3600
    rows = [
        _activity("current-buy", base_hour + 10, side="BUY", amount=100),
        _activity("current-sell", base_hour + 20, side="SELL", amount=120),
        _activity("day-edge-buy", base_hour - 23 * 3600, side="BUY", amount=100),
        _activity("day-edge-sell", base_hour - 23 * 3600 + 20, side="SELL", amount=110),
        _activity("day-out-buy", base_hour - 24 * 3600, side="BUY", amount=200),
        _activity("day-out-sell", base_hour - 24 * 3600 + 20, side="SELL", amount=300),
        _activity("week-only-buy", base_hour - 8 * 24 * 3600, side="BUY", amount=100),
        _activity("week-only-sell", base_hour - 8 * 24 * 3600 + 20, side="SELL", amount=50),
        _activity("all-only-buy", base_hour - 31 * 24 * 3600, side="BUY", amount=50),
        _activity("all-only-sell", base_hour - 31 * 24 * 3600 + 20, side="SELL", amount=100),
    ]
    db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    result = calculate_wallet_activity_rois(db, WALLET, as_of_timestamp=NOW)

    assert math.isclose(result["day_roi"], 0.15)
    assert math.isclose(result["week_roi"], 0.325)
    assert math.isclose(result["month_roi"], 0.16)
    assert math.isclose(result["all_roi"], 130 / 550)

    sell_only_db = Database(str(tmp_path / "sell-only.db"))
    sell_only_db.upsert_leaderboard_user_activity(
        WALLET,
        _records([
            _activity("recent-sell", base_hour, side="SELL", amount=50),
            _activity("old-buy", base_hour - 31 * 24 * 3600, side="BUY", amount=100),
            _activity("old-sell", base_hour - 31 * 24 * 3600 + 20, side="SELL", amount=100),
        ]),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )
    sell_only = calculate_wallet_activity_rois(sell_only_db, WALLET, as_of_timestamp=NOW)
    assert sell_only["day_roi"] is None
    assert sell_only["day_calculable"] is False
    assert sell_only["day_complete"] is True
    assert math.isclose(sell_only["all_roi"], 0.5)


def test_short_window_can_be_complete_when_total_history_is_truncated(tmp_path):
    db = Database(str(tmp_path / "partial.db"))
    base_hour = (NOW // 3600) * 3600
    db.upsert_leaderboard_user_activity_hourly(
        WALLET,
        _records([
            _activity("buy", base_hour - 48 * 3600, side="BUY", amount=100),
            _activity("sell", base_hour - 48 * 3600 + 20, side="SELL", amount=120),
        ]),
        checked_through_timestamp=NOW,
        backfill_before_timestamp=base_hour - 48 * 3600 - 1,
        backfill_complete=False,
        history_truncated=True,
    )

    result = calculate_wallet_activity_rois(db, WALLET, as_of_timestamp=NOW)

    assert result["day_complete"] is True
    assert result["day_roi"] is None
    assert result["week_complete"] is False
    assert math.isclose(result["week_roi"], 0.2)
    assert result["month_complete"] is False
    assert result["all_complete"] is False


def test_recent_trades_roi_filters_unfinished_and_uses_settlement_time(tmp_path):
    db = Database(str(tmp_path / "recent-trades.db"))
    closed_by_redeem = [
        _activity("redeem-buy", 100, side="BUY", amount=100),
        _activity("redeem-close", 300, activity_type="REDEEM", amount=120),
    ]
    closed_by_redeem[1]["conditionId"] = closed_by_redeem[0]["conditionId"]
    closed_by_redeem[1]["asset"] = closed_by_redeem[0]["asset"]
    closed_by_position = [
        _activity("closed-position-buy", 150, side="BUY", amount=200),
        _activity("closed-position-sell", 180, side="SELL", amount=200),
    ]
    closed_by_position[1]["conditionId"] = closed_by_position[0]["conditionId"]
    closed_by_position[1]["asset"] = closed_by_position[0]["asset"]
    unfinished = [
        _activity("unfinished-buy", 400, side="BUY", amount=1000),
    ]
    old_closed = [
        _activity("old-buy", 50, side="BUY", amount=50),
    ]
    db.upsert_leaderboard_user_activity(
        WALLET,
        _records(closed_by_redeem + closed_by_position + unfinished + old_closed),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )
    closed_position = _records([closed_by_position[0]])[0]
    db.upsert_leaderboard_user_closed_positions(WALLET, [{
        "record_key": closed_position["record_key"],
        "condition_id": closed_position["condition_id"],
        "asset": closed_position["asset"],
        "timestamp": 200,
        "raw_data": {"timestamp": 200},
    }])
    old_position = _records([old_closed[0]])[0]
    db.upsert_leaderboard_user_closed_positions(WALLET, [{
        "record_key": old_position["record_key"],
        "condition_id": old_position["condition_id"],
        "asset": old_position["asset"],
        "timestamp": 100,
        "raw_data": {"timestamp": 100},
    }])

    result = db.calculate_recent_trades_roi(WALLET, recent_n=2)

    # 只取赎回时间 300 和结束持仓时间 200 的两条，未结束和更早仓位不参与。
    assert result["recent_trades_count"] == 2
    assert result["recent_trades_invested"] == 300_000_000
    assert result["recent_trades_returned"] == 320_000_000
    assert result["recent_trades_profit"] == 20_000_000
    assert math.isclose(result["recent_trades_roi"], 20 / 300)


def test_recent_trades_roi_includes_partial_sales_by_sold_share_cost_basis(tmp_path):
    db = Database(str(tmp_path / "partial-sale.db"))
    rows = [
        _activity("buy", 100, side="BUY", amount=30),
        _activity("partial-sell", 200, side="SELL", amount=20),
    ]
    for row in rows[1:]:
        row["conditionId"] = rows[0]["conditionId"]
        row["asset"] = rows[0]["asset"]
    rows[0]["usdcSize"] = 30
    rows[1]["usdcSize"] = 30
    db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    result = db.calculate_recent_trades_roi(WALLET, recent_n=30)

    # 20 of 30 shares are sold. Their proportional cost is 20 USDC,
    # so the realized ROI is (30 - 20) / 20 = 50%.
    assert result["recent_trades_count"] == 1
    assert result["recent_trades_invested"] == 20_000_000
    assert result["recent_trades_returned"] == 30_000_000
    assert result["recent_trades_profit"] == 10_000_000
    assert math.isclose(result["recent_trades_roi"], 0.5)


def test_recent_trades_roi_setting_defaults_persists_and_rejects_invalid_values(tmp_path):
    store = AdminStore(str(tmp_path / "admin.db"))

    assert get_recent_trades_roi_n(store) == DEFAULT_RECENT_TRADES_ROI_N
    assert normalize_recent_trades_roi_n("20") == 20
    store.set_app_setting("account_lists.recent_trades_roi_n", "20")
    assert get_recent_trades_roi_n(store) == 20

    for invalid in ("0", "-1", "1.5", "", "701", "abc"):
        try:
            normalize_recent_trades_roi_n(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected invalid recent N: {invalid}")

    assert normalize_recent_trades_roi_n("1") == 1
    assert normalize_recent_trades_roi_n("700") == 700


def test_hourly_failure_rolls_back_all_activity_writes(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "rollback.db"))
    record = _records([_activity("buy", NOW, side="BUY", amount=10)])[0]
    original = db._aggregate_activity_hourly_records

    def fail_after_hourly_write(conn, wallet, records):
        original(conn, wallet, records)
        raise RuntimeError("hourly failed")

    monkeypatch.setattr(db, "_aggregate_activity_hourly_records", fail_after_hourly_write)
    try:
        db.upsert_leaderboard_user_activity(
            WALLET,
            [record],
            checked_through_timestamp=NOW,
            backfill_complete=True,
        )
    except RuntimeError as exc:
        assert str(exc) == "hourly failed"
    else:
        raise AssertionError("expected hourly failure")

    assert db.list_leaderboard_user_activity(WALLET, limit=10) == []
    assert db.list_leaderboard_user_activity_aggregates(WALLET) == []
    assert db.get_leaderboard_user_activity_hourly_totals(WALLET)["activity_count"] == 0
    assert db.get_leaderboard_user_activity_sync_state(WALLET)["checked_through_timestamp"] == 0
    assert db.get_leaderboard_user_activity_hourly_sync_state(WALLET)["checked_through_timestamp"] == 0


class _HistoryApi:
    def __init__(self, rows):
        self.rows = rows

    def get_activity(self, wallet, params):
        rows = [
            row for row in self.rows
            if int(params.get("start", 0)) <= int(row["timestamp"]) <= int(params.get("end", NOW))
        ]
        rows.sort(key=lambda row: row["timestamp"], reverse=params.get("sortDirection") != "ASC")
        offset = int(params.get("offset", 0))
        return rows[offset:offset + int(params.get("limit", 100))]

    def get_closed_positions(self, wallet, params):
        return []


def test_empty_hourly_table_backfills_without_reaggregating_positions(tmp_path):
    db = Database(str(tmp_path / "backfill.db"))
    row = _activity("buy", NOW - 10, side="BUY", amount=25)
    db.upsert_leaderboard_user_activity(
        WALLET,
        _records([row]),
        storage_mode="aggregate_only",
        checked_through_timestamp=NOW,
        backfill_complete=True,
        write_hourly=False,
    )

    result = history_sync._sync_wallet(
        db,
        _HistoryApi([row]),
        WALLET,
        activity_limit=10,
        closed_position_limit=10,
        now_timestamp=NOW,
    )

    assert result["errors"] == []
    positions = db.list_leaderboard_user_activity_aggregates(WALLET)
    assert len(positions) == 1
    assert positions[0]["buyFills"] == 1
    totals = db.get_leaderboard_user_activity_hourly_totals(WALLET)
    assert totals["buy_count"] == 1
    assert totals["buy_usdc_micros"] == 25_000_000
