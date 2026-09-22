import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.collect_leaderboard as collector
from src.utils.database import Database
from webapp.jobs import leaderboard_user_history_sync as history_sync


WALLET = "0x1111111111111111111111111111111111111111"


def _activity(index, timestamp, amount):
    return history_sync.normalize_activity({
        "proxyWallet": WALLET,
        "type": "TRADE",
        "side": "BUY",
        "conditionId": f"condition-{index}",
        "asset": f"asset-{index}",
        "size": amount,
        "usdcSize": amount,
        "price": 1,
        "transactionHash": f"tx-{index}",
        "timestamp": timestamp,
    })


def test_run_collect_skips_all_when_all_top_n_are_zero(monkeypatch):
    """四个周期参数均为 0 时：不发起任何排行榜请求，也不写库。"""
    calls = []

    monkeypatch.setattr(collector, "_fetch_top_n", lambda period, top_n: calls.append((period, top_n)) or [])

    result = collector.run_collect(
        db=object(),
        top_n_day=0,
        top_n_week=0,
        top_n_month=0,
        top_n_all=0,
    )

    assert calls == []
    assert result["total_candidates"] == 0
    assert result["success"] is True
    assert result["latest_insert_alert_candidates"] == 0


def test_apply_metric_rois_use_existing_volume_and_pnl_without_changing_amounts():
    from webapp.services.account_activity_roi import (
        apply_metric_rois_to_metrics,
        apply_metric_rois_to_snapshot,
    )

    metrics = {
        "day_vol": 0.0,
        "day_pnl": 0.0,
        "week_vol": 4.096978,
        "week_pnl": -1.963548,
        "month_vol": 4.096978,
        "month_pnl": -1.963548,
        "all_vol": 4.096978,
        "all_pnl": -1.963548,
    }
    snapshot = {
        "proxy_wallet": WALLET,
        "data_date": "2033-05-18",
        "as_of_timestamp": 2_000_000_000,
        "day_roi": 1.94,
        "week_roi": 1.94,
        "month_roi": 1.94,
        "all_roi": 1.94,
        "recent_trades_roi_n": 30,
        "recent_trades_roi": 1.94,
        "recent_trades_count": 3,
        "recent_trades_invested": 4096978,
        "recent_trades_returned": 2133430,
        "recent_trades_profit": -1963548,
    }

    result = apply_metric_rois_to_metrics(metrics)
    updated_snapshot = apply_metric_rois_to_snapshot(snapshot, metrics)

    assert result["week_vol"] == metrics["week_vol"]
    assert result["week_pnl"] == metrics["week_pnl"]
    assert result["week_roi"] == pytest.approx(-1.963548 / 4.096978)
    assert result["month_roi"] == pytest.approx(-1.963548 / 4.096978)
    assert result["all_roi"] == pytest.approx(-1.963548 / 4.096978)
    assert updated_snapshot["week_roi"] == pytest.approx(-1.963548 / 4.096978)
    assert updated_snapshot["month_roi"] == pytest.approx(-1.963548 / 4.096978)
    assert updated_snapshot["all_roi"] == pytest.approx(-1.963548 / 4.096978)
    assert updated_snapshot["recent_trades_invested"] == 4096978
    assert updated_snapshot["recent_trades_profit"] == -1963548
    assert updated_snapshot["recent_trades_roi"] == pytest.approx(
        -1963548 / 4096978
    )

    from webapp.services.account_activity_roi import apply_roi_snapshot_to_metrics

    listed = apply_roi_snapshot_to_metrics(
        {
            "recent_trades_invested": 4096978,
            "recent_trades_profit": -1963548,
        },
        snapshot,
    )
    assert listed["recent_trades_roi"] == pytest.approx(-1963548 / 4096978)


def test_apply_local_activity_and_pnl_metrics_overrides_volume_and_total_profit(
    tmp_path,
    monkeypatch,
):
    db = Database(str(tmp_path / "local-metrics.db"))
    as_of = 2_000_001_800
    db.upsert_leaderboard_user_activity(
        WALLET,
        [
            _activity("day", as_of - 3600, 100),
            _activity("month", as_of - 8 * 24 * 3600, 200),
            _activity("old", as_of - 40 * 24 * 3600, 300),
        ],
        storage_mode="aggregate_only",
        checked_through_timestamp=as_of,
        backfill_complete=True,
    )

    import webapp.services.account_pnl as account_pnl

    monkeypatch.setattr(
        account_pnl,
        "get_or_fetch_account_pnl",
        lambda *args, **kwargs: {
            "points": [{"t": as_of - 86400, "p": 12.0}, {"t": as_of, "p": 34.5}],
            "latest_pnl": 34.5,
        },
    )

    entry = {
        "proxy_wallet": WALLET,
        "roi_as_of": as_of,
        "day_vol": 999,
        "week_vol": 999,
        "month_vol": 999,
        "all_vol": 999,
        "all_pnl": 999,
        "total_profit": 999,
    }

    result = collector.apply_local_activity_and_pnl_metrics(db, entry)

    assert result is entry
    assert entry["day_vol"] == 100
    assert entry["week_vol"] == 100
    assert entry["month_vol"] == 300
    assert entry["all_vol"] == 600
    assert entry["all_pnl"] == 34.5
    assert entry["total_profit"] == 34.5


def test_run_collect_uses_four_periods_and_profile_all_roi_filter(monkeypatch):
    """按日/周/月/全部四个周期拉候选并跨周期合并去重；候选按「全部ROI(新)>=3%」筛选；
    写入 profile 主页指标 + 曲线最新盈利；旧口径周期 ROI 不再获取（为 None）。"""
    top_calls = []
    written_entries = []
    backfill_calls = []

    def fake_fetch_top_n(period, top_n):
        top_calls.append((period, top_n))
        if period == "day":
            return [{
                "proxyWallet": "0x1111111111111111111111111111111111111111",
                "userName": "multi_user",
                "vol": 100,
                "pnl": 10,
                "rank": 3,
            }]
        if period == "week":
            return [{
                "proxyWallet": "0x1111111111111111111111111111111111111111",
                "userName": "multi_user",
                "vol": 500,
                "pnl": 50,
                "rank": 4,
            }]
        if period == "month":
            return [{
                "proxyWallet": "0x2222222222222222222222222222222222222222",
                "userName": "loss_user",
                "vol": 100,
                "pnl": -5,
                "rank": 8,
            }]
        if period == "all":
            return [{
                "proxyWallet": "0x1111111111111111111111111111111111111111",
                "userName": "multi_user",
                "vol": 1000,
                "pnl": 100,
                "rank": 7,
            }]
        return []

    monkeypatch.setattr(collector, "_fetch_top_n", fake_fetch_top_n)
    monkeypatch.setattr(collector, "_fetch_user_by_wallet", lambda period, wallet: backfill_calls.append(period) or None)
    monkeypatch.setattr(collector, "_fetch_user_stats", lambda wallet: {
        "trades": 0,
        "largest_win": 0,
        "profile_views": 0,
        "join_time": "2033-01-01T00:00:00Z",
    })
    monkeypatch.setattr(collector, "_fetch_position_stats", lambda wallet: {
        "active_positions": 2,
        "position_value": 300,
    })
    monkeypatch.setattr(collector, "_fetch_activity_data", lambda wallet: [])

    import webapp.services.user_pnl_curves as user_pnl_curves

    def fake_update_user_pnl_curves(db, wallet, user_name=""):
        if wallet == "0x1111111111111111111111111111111111111111":
            return {
                "wallet": wallet,
                "user_name": "multi_user",
                "ok": True,
                "points": 2,
                "latest_pnl": 50.0,
                "all_roi": 0.27,
                "skipped": False,
                "profile": {
                    "position_value": 900.0,
                    "total_pnl": 123.0,
                    "total_volume": 456.0,
                    "max_win": 80.0,
                    "total_predictions": 12,
                    "profile_views": 100,
                    "avatar_url": "https://example.com/a.png",
                    "user_name": "multi_user",
                },
            }
        return {"wallet": wallet, "ok": False, "all_roi": None, "skipped": True}

    monkeypatch.setattr(user_pnl_curves, "update_user_pnl_curves", fake_update_user_pnl_curves)

    class FakeDatabase:
        def get_leaderboard_tracker_wallets(self):
            return set()

        def get_leaderboard_tracker_latest_insert_wallets(self):
            return set()

        def upsert_leaderboard_trackers(self, entries):
            written_entries.extend(entries)
            return {"inserted": len(entries), "updated": 0, "total": len(entries)}

    monkeypatch.setattr(
        collector,
        "_refresh_pnl_and_score_entries",
        lambda db, entries: {"pnl_updated": 0, "score_updated": 0, "failed": 0},
    )

    result = collector.run_collect(
        db=FakeDatabase(),
        top_n_day=1,
        top_n_week=1,
        top_n_month=1,
        top_n_all=1,
    )

    # 四个周期都拉取（与 refresh 接口参数一致）
    assert top_calls == [("day", 1), ("week", 1), ("month", 1), ("all", 1)]
    # 不做周期数据补全（旧口径 ROI 已停用）
    assert backfill_calls == []
    # 同一钱包跨周期合并去重为 1 个；月排名的 loss_user(pnl<0) 被过滤；
    # 最终只保留全部ROI(新)>=3% 的 1 个
    assert result["total_candidates"] == 1
    assert len(written_entries) == 1
    entry = written_entries[0]
    assert entry["profile_total_pnl"] == 123.0
    assert entry["profile_total_volume"] == 456.0
    assert entry["profile_max_win"] == 80.0
    assert entry["profile_total_predictions"] == 12
    assert entry["total_profit"] == 50.0
    # 旧口径周期 ROI 不再获取
    assert entry["day_roi"] is None
    assert entry["week_roi"] is None
    assert entry["month_roi"] is None
    assert entry["all_roi"] is None
    # 来源标签=三个入选周期（day/week/all）+ 最新插入
    assert "日排行:3" in entry["tracker_tags"]
    assert "周排行:4" in entry["tracker_tags"]
    assert "全部排行:7" in entry["tracker_tags"]
    assert "最新插入" in entry["tracker_tags"]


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
