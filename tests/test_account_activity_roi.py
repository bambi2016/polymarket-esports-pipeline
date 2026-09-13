import json
import math
import time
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


def test_recent_trades_roi_aggregate_fallback_counts_closed_redeemed_outcomes(tmp_path):
    db = Database(str(tmp_path / "aggregate-closed-redeem.db"))
    wallet = WALLET.lower()
    conn = db._get_conn()
    try:
        conn.executemany(
            """
            INSERT INTO leaderboard_user_activity_aggregates (
                proxy_wallet, position_key, hour_start, condition_id, asset, outcome_index,
                buy_shares_micros, sell_shares_micros, redeem_shares_micros,
                invested_usdc_micros, sold_usdc_micros, redeemed_usdc_micros,
                redeem_count, first_timestamp, last_timestamp,
                latest_redeem_timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    wallet,
                    "condition-real|outcome:0",
                    -1,
                    "condition-real",
                    "asset-0",
                    0,
                    2_380_950,
                    1_190_000,
                    0,
                    2_015_978,
                    942_480,
                    1_190_950,
                    1,
                    100,
                    300,
                    300,
                ),
                (
                    wallet,
                    "condition-real|outcome:1",
                    -1,
                    "condition-real",
                    "asset-1",
                    1,
                    10_555_556,
                    0,
                    0,
                    2_081_000,
                    0,
                    0,
                    1,
                    100,
                    300,
                    300,
                ),
            ],
        )
        conn.executemany(
            """
            INSERT INTO leaderboard_user_closed_positions (
                proxy_wallet, record_key, condition_id, asset, outcome_index,
                total_bought, realized_pnl, timestamp, raw_data
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    wallet,
                    "closed-0",
                    "condition-real",
                    "asset-0",
                    0,
                    2.38095,
                    0.117452,
                    300,
                    "{}",
                ),
                (
                    wallet,
                    "closed-1",
                    "condition-real",
                    "asset-1",
                    1,
                    10.555556,
                    -2.081,
                    300,
                    "{}",
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    result = db.calculate_recent_trades_roi(WALLET, recent_n=30)

    assert result["recent_trades_count"] == 2
    assert result["recent_trades_invested"] == 4_096_978
    assert result["recent_trades_returned"] == 2_133_430
    assert result["recent_trades_profit"] == -1_963_548
    assert math.isclose(result["recent_trades_roi"], -1_963_548 / 4_096_978)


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


def test_recent_trades_roi_matches_sell_and_redeem_shares_to_buy_lots(tmp_path):
    db = Database(str(tmp_path / "matched-lots.db"))
    rows = [
        _activity("buy-first", 100, side="BUY", amount=1.19),
        _activity("buy-second", 110, side="BUY", amount=0.81),
        _activity("sell-first", 200, side="SELL", amount=1.19),
        _activity("redeem-second", 300, activity_type="REDEEM", amount=0.81),
    ]
    rows[0]["usdcSize"] = 0.60
    rows[1]["usdcSize"] = 0.81
    rows[2]["usdcSize"] = 1.50
    rows[3]["usdcSize"] = 0.70
    for row in rows[1:]:
        row["conditionId"] = rows[0]["conditionId"]
        row["asset"] = rows[0]["asset"]

    db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    result = db.calculate_recent_trades_roi(WALLET, recent_n=30)

    # SELL 1.19 份匹配第一笔买入成本 0.60，REDEEM 0.81 份匹配第二笔成本 0.81。
    assert result["recent_trades_count"] == 2
    assert result["recent_trades_invested"] == 1_410_000
    assert result["recent_trades_returned"] == 2_200_000
    assert result["recent_trades_profit"] == 790_000
    assert math.isclose(result["recent_trades_roi"], 790 / 1410)


def test_fifo_roi_uses_condition_and_outcome_index_without_asset(tmp_path):
    db = Database(str(tmp_path / "outcome-index.db"))
    rows = [
        _activity("buy-zero", 100, side="BUY", amount=1),
        _activity("buy-one", 110, side="BUY", amount=1),
        _activity("redeem-zero", 200, activity_type="REDEEM", amount=1),
        _activity("redeem-one", 210, activity_type="REDEEM", amount=1),
    ]
    rows[0].update({"conditionId": "condition-a", "asset": "asset-zero", "outcomeIndex": 0, "usdcSize": 0.5})
    rows[1].update({"conditionId": "condition-a", "asset": "asset-one", "outcomeIndex": 1, "usdcSize": 0.8})
    rows[2].update({"conditionId": "condition-a", "asset": "", "outcomeIndex": 0, "usdcSize": 0.2})
    rows[3].update({"conditionId": "condition-a", "asset": "", "outcomeIndex": 1, "usdcSize": 0.9})

    db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        storage_mode="dual_write",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    result = db.calculate_recent_trades_roi(WALLET, recent_n=30)
    assert result["recent_trades_invested"] == 1_300_000
    assert result["recent_trades_returned"] == 1_100_000
    assert result["recent_trades_profit"] == -200_000
    assert math.isclose(result["recent_trades_roi"], -200 / 1300)
    assert result["roi_warnings"] == []


def test_fifo_roi_keeps_unmatched_settlement_and_rewards_are_opt_in(tmp_path):
    db = Database(str(tmp_path / "unmatched-reward.db"))
    rows = [
        _activity("buy", 100, side="BUY", amount=1),
        _activity("unmatched-redeem", 200, activity_type="REDEEM", amount=2),
        _activity("reward", 300, activity_type="REWARD", amount=0.25),
    ]
    rows[0].update({"conditionId": "condition-a", "outcomeIndex": 0, "usdcSize": 0.5})
    rows[1].update({"conditionId": "condition-a", "outcomeIndex": 0, "asset": "", "usdcSize": 0.2})

    db.upsert_leaderboard_user_activity(
        WALLET,
        _records(rows),
        storage_mode="dual_write",
        checked_through_timestamp=NOW,
        backfill_complete=True,
    )

    without_rewards = db.calculate_recent_trades_roi(WALLET, recent_n=30)
    with_rewards = db.calculate_recent_trades_roi(WALLET, recent_n=30, include_rewards=True)
    assert without_rewards["recent_trades_count"] == 1
    assert without_rewards["recent_trades_invested"] == 500_000
    assert without_rewards["recent_trades_returned"] == 200_000
    assert without_rewards["recent_trades_profit"] == -300_000
    assert without_rewards["total_rewards"] == 250_000
    assert with_rewards["total_profit"] == -50_000
    assert with_rewards["roi_warnings"]
    assert with_rewards["settlements"][0]["unmatched_size"] == 1_000_000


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


def test_real_activity_history_calculates_saves_and_prints_all_roi(tmp_path):
    """真实请求指定钱包的 /activity，遍历全部历史后打印 ROI。"""
    wallet = "0xf85a9f40b9639c985d27f878579a193e89b156bc"
    now = int(time.time())
    api = history_sync.PolymarketHistoryApi()
    raw_rows = []
    end_timestamp = now
    page_size = history_sync.ACTIVITY_PAGE_SIZE
    request_count = 0

    # 每次先用现有的时间窗口/offset 分页逻辑，再从最早记录继续向前回填。
    while end_timestamp > 0:
        rows, limited = history_sync.fetch_recent_activity(
            api,
            wallet,
            history_sync.ACTIVITY_RECORD_LIMIT,
            now_timestamp=end_timestamp,
            earliest_timestamp=0,
        )
        request_count += 1
        raw_rows.extend(rows)
        if not rows or not limited:
            break
        oldest = min(
            int(history_sync._timestamp(row) or 0)
            for row in rows
            if history_sync._timestamp(row) > 0
        )
        if oldest <= 1:
            break
        end_timestamp = oldest - 1

    records = history_sync._dedupe_records([
        history_sync.normalize_activity(row) for row in raw_rows
    ])
    records.sort(key=lambda row: int(row.get("timestamp") or 0))

    db = Database(str(tmp_path / "real-activity-roi.db"))
    db.upsert_leaderboard_user_activity(
        wallet,
        records,
        max_records=max(len(records), 1),
        history_truncated=False,
        storage_mode="dual_write",
        checked_through_timestamp=now,
        backfill_before_timestamp=0,
        backfill_complete=True,
        write_hourly=True,
        hourly_checked_through_timestamp=now,
        hourly_backfill_before_timestamp=0,
        hourly_backfill_complete=True,
        hourly_history_truncated=False,
    )
    roi = calculate_wallet_activity_rois(
        db,
        wallet,
        as_of_timestamp=now,
        save_snapshot=True,
        recent_trades_roi_n=30,
    )
    snapshot = db.get_leaderboard_user_roi_snapshot(wallet)

    print(json.dumps({
        "wallet": wallet,
        "activity_records": len(records),
        "activity_fetch_rounds": request_count,
        "activity_page_size": page_size,
        "database": str(tmp_path / "real-activity-roi.db"),
        "recent_trades_roi_n": roi.get("recent_trades_roi_n"),
        "recent_trades_roi": roi.get("recent_trades_roi"),
        "day_roi": roi.get("day_roi"),
        "week_roi": roi.get("week_roi"),
        "month_roi": roi.get("month_roi"),
        "snapshot": snapshot,
    }, ensure_ascii=False, indent=2, sort_keys=True, default=str))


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
