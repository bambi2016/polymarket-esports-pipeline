import asyncio
import os
import sys
import threading
import time
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.utils import database as database_module
from webapp.jobs import leaderboard_user_history_sync as history_sync
from webapp.routers import leaderboard_tracker, polymarket_stats
from webapp.services import account_activity_roi


@pytest.fixture(autouse=True)
def _reset_inspect_account_tasks():
    with leaderboard_tracker._inspect_account_lock:
        leaderboard_tracker._inspect_account_tasks.clear()
    yield
    with leaderboard_tracker._inspect_account_lock:
        leaderboard_tracker._inspect_account_tasks.clear()


def _wait_for_inspect_status(wallet, task_id, expected, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account_status(
            wallet=wallet,
            task_id=task_id,
        ))
        if result["data"]["status"] in expected:
            return result["data"]
        time.sleep(0.01)
    raise AssertionError(f"任务未在 {timeout} 秒内进入状态 {expected}")


def _bet_rows(condition_id, invested, returned, settled_at):
    asset = f"asset-{condition_id}"
    common = {
        "conditionId": condition_id,
        "asset": asset,
        "title": f"market-{condition_id}",
        "outcome": "Yes",
    }
    return [
        {
            **common,
            "type": "TRADE",
            "side": "BUY",
            "size": invested,
            "usdcSize": invested,
            "timestamp": settled_at - 100,
        },
        {
            **common,
            "type": "REDEEM",
            "usdcSize": returned,
            "timestamp": settled_at,
        },
    ]


class _LocalInspectDatabase:
    def __init__(self, activity, closed_positions):
        self.activity = activity
        self.closed_positions = closed_positions

    def get_leaderboard_user_activity_aggregate_bundle(self, wallet):
        positions = {}
        rebates = {"makerRebateUsdc": 0, "takerRebateUsdc": 0}
        unmatched = []
        for index, row in enumerate(self.activity):
            if row.get("type") in {"MAKER_REBATE", "TAKER_REBATE"}:
                key = "makerRebateUsdc" if row["type"] == "MAKER_REBATE" else "takerRebateUsdc"
                rebates[key] += row.get("usdcSize") or 0
                continue
            position_key = polymarket_stats.bet_key(row)
            item = positions.setdefault(position_key, {
                "positionKey": position_key,
                "conditionId": row.get("conditionId", ""),
                "asset": row.get("asset", ""),
                "title": row.get("title", ""),
                "outcome": row.get("outcome", ""),
                "tradeFills": 0,
                "buyFills": 0,
                "sellFills": 0,
                "buyShares": 0,
                "sellShares": 0,
                "investedUsdc": 0,
                "soldUsdc": 0,
                "redeemedUsdc": 0,
                "redeemCount": 0,
                "latestRedeemTimestamp": 0,
            })
            if row.get("type") == "TRADE":
                item["tradeFills"] += 1
                if row.get("side") == "BUY":
                    item["buyFills"] += 1
                    item["buyShares"] += row.get("size") or 0
                    item["investedUsdc"] += row.get("usdcSize") or 0
                elif row.get("side") == "SELL":
                    item["sellFills"] += 1
                    item["sellShares"] += row.get("size") or 0
                    item["soldUsdc"] += row.get("usdcSize") or 0
            elif row.get("type") == "REDEEM":
                if item["buyFills"]:
                    item["redeemCount"] += 1
                    item["redeemedUsdc"] += row.get("usdcSize") or 0
                    item["latestRedeemTimestamp"] = max(
                        item["latestRedeemTimestamp"], row.get("timestamp") or 0
                    )
                else:
                    unmatched.append({**row, "recordKey": f"row-{index}"})
        return {
            "positions": list(positions.values()),
            "rebates": rebates,
            "unmatched_redeems": unmatched,
            "history_complete": True,
        }

    def list_leaderboard_user_closed_positions(self, wallet, **kwargs):
        return list(self.closed_positions)

    def get_leaderboard_tracker(self, wallet):
        return None


def _patch_local_inspect(monkeypatch, activity, closed_positions, positions=None):
    local_db = _LocalInspectDatabase(activity, closed_positions)
    monkeypatch.setattr(database_module, "Database", lambda: local_db)
    monkeypatch.setattr(
        polymarket_stats,
        "fetch_positions",
        lambda api, wallet: list(positions or []),
    )
    return local_db


def test_polymarket_stats_calculates_recent_settled_bet_rois():
    now = 2_000_000_000
    activity = []
    activity += _bet_rows("day", 100, 120, now - 60)
    activity += _bet_rows("week", 50, 40, now - 2 * 86400)
    activity += _bet_rows("month", 30, 45, now - 10 * 86400)
    activity += _bet_rows("old", 100, 95, now - 40 * 86400)

    bets, stats = polymarket_stats.aggregate(activity, [], [])
    recent_rois = polymarket_stats.calculate_recent_rois(bets, now)
    summary = polymarket_stats.build_summary(bets, stats, recent_rois)

    assert summary["total_predictions"] == 4
    assert summary["total_volume"] == 280
    assert summary["net_profit"] == 20
    assert summary["total_roi"] == 20 / 280
    assert recent_rois["recent_24h_positions"] == 1
    assert recent_rois["recent_24h_invested"] == Decimal("100")
    assert recent_rois["recent_24h_profit"] == Decimal("20")
    assert recent_rois["recent_24h_roi"] == Decimal("0.2")
    assert recent_rois["recent_week_positions"] == 2
    assert recent_rois["recent_week_invested"] == Decimal("150")
    assert recent_rois["recent_week_profit"] == Decimal("10")
    assert recent_rois["recent_week_roi"] == Decimal("10") / Decimal("150")
    assert recent_rois["recent_month_positions"] == 3
    assert recent_rois["recent_month_invested"] == Decimal("180")
    assert recent_rois["recent_month_profit"] == Decimal("25")
    assert recent_rois["recent_month_roi"] == Decimal("25") / Decimal("180")
    assert summary["recent_24h_invested"] == 100
    assert summary["recent_24h_profit"] == 20
    assert summary["recent_24h_positions"] == 1
    assert [item["title"] for item in summary["top_5_profits"]] == ["market-day", "market-month"]
    assert [item["title"] for item in summary["top_5_losses"]] == ["market-week", "market-old"]


def test_polymarket_stats_analyze_wallet_recomputes_roi_from_displayed_amounts(monkeypatch):
    wallet = "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c"
    settled_at = 2_000_000_000
    local_db = _LocalInspectDatabase(
        _bet_rows("local", 100, 120, settled_at - 2 * 86400),
        [],
    )
    roi = {
        "roi_data_source": "activity_hourly_cashflow",
        "roi_as_of": "2033-05-18T03:33:20+00:00",
        "day_roi": None,
        "week_roi": 1.94,
        "month_roi": 1.94,
        "all_roi": 1.94,
        "day_complete": True,
        "week_complete": True,
        "month_complete": True,
        "all_complete": True,
        "day_calculable": False,
        "week_calculable": True,
        "month_calculable": True,
        "all_calculable": True,
    }

    monkeypatch.setattr(
        account_activity_roi,
        "sync_and_calculate_wallet_activity_rois",
        lambda *args, **kwargs: {"sync": {}, "roi": roi},
    )
    monkeypatch.setattr(
        polymarket_stats,
        "fetch_wallet",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("raw Activity fetch must not be used")
        ),
    )
    monkeypatch.setattr(polymarket_stats, "fetch_positions", lambda api, value: [])

    _, stats, recent = polymarket_stats.analyze_wallet(
        wallet,
        api=object(),
        db=local_db,
        now_timestamp=settled_at,
    )

    assert recent["recent_24h_roi"] is None
    assert recent["recent_week_roi"] == pytest.approx(0.2)
    assert recent["recent_month_roi"] == pytest.approx(0.2)
    assert stats["activity_total_roi"] == 1.94
    assert stats["roi_data_source"] == "activity_hourly_cashflow"

    summary = polymarket_stats.build_summary([], stats, recent)
    assert summary["total_roi"] == 0.2


def test_inspect_account_runs_in_background_and_reuses_running_task(monkeypatch, capsys):
    wallet = "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c"
    activity = _bet_rows("day", 100, 120, int(time.time()) - 60)
    bets, stats = polymarket_stats.aggregate(activity, [], [])
    recent_rois = polymarket_stats.calculate_recent_rois(bets, 2_000_000_000)
    calls = []
    started = threading.Event()
    release = threading.Event()

    _patch_local_inspect(monkeypatch, activity, [], [])

    def fake_sync(db, api, value, **kwargs):
        calls.append(value)
        started.set()
        release.wait(timeout=2)
        return {
            "errors": [],
            "activity": {"inserted": 1, "stored": len(activity)},
            "closed_positions": {"inserted": 0, "stored": 0},
        }

    monkeypatch.setattr(history_sync, "_sync_wallet", fake_sync)

    submitted_at = time.monotonic()
    result = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account({
        "identifier": wallet,
        "enabled": True,
    }))
    submit_elapsed = time.monotonic() - submitted_at

    assert submit_elapsed < 0.5
    assert result["code"] == 0
    assert result["data"]["status"] == "running"
    assert result["data"]["already_running"] is False
    assert started.wait(timeout=1)

    duplicate = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account({
        "identifier": wallet.upper(),
        "enabled": False,
    }))

    assert calls == [wallet]
    assert duplicate["msg"] == "该账号查询任务正在处理中"
    assert duplicate["data"]["already_running"] is True
    assert duplicate["data"]["task_id"] == result["data"]["task_id"]

    release.set()
    task = _wait_for_inspect_status(wallet, result["data"]["task_id"], {"done"})
    assert task["result"]["summary"]["recent_24h_roi"] == 0.2
    assert task["result"]["enabled"] is True
    output = capsys.readouterr().out
    for label in (
        "最近24小时ROI:",
        "周ROI:",
        "月ROI:",
        "总ROI:",
    ):
        assert label in output
    assert output.count("投资金额:") == 4
    assert output.count("收益金额:") == 4
    assert output.count("持仓量:") == 3


def test_inspect_account_runs_different_wallets_concurrently(monkeypatch):
    wallets = [
        "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c",
        "0x1111111111111111111111111111111111111111",
    ]
    activity = _bet_rows("day", 100, 120, int(time.time()) - 60)
    bets, stats = polymarket_stats.aggregate(activity, [], [])
    recent_rois = polymarket_stats.calculate_recent_rois(bets, 2_000_000_000)
    started = {wallet: threading.Event() for wallet in wallets}
    release = threading.Event()

    _patch_local_inspect(monkeypatch, activity, [], [])

    def fake_sync(db, api, wallet, **kwargs):
        started[wallet].set()
        release.wait(timeout=2)
        return {
            "errors": [],
            "activity": {"inserted": 1, "stored": len(activity)},
            "closed_positions": {"inserted": 0, "stored": 0},
        }

    monkeypatch.setattr(history_sync, "_sync_wallet", fake_sync)

    tasks = []
    for wallet in wallets:
        response = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account({
            "identifier": wallet,
            "enabled": False,
        }))
        tasks.append(response["data"])

    assert all(event.wait(timeout=1) for event in started.values())
    assert all(task["status"] == "running" for task in tasks)

    release.set()
    for wallet, task in zip(wallets, tasks):
        status = _wait_for_inspect_status(wallet, task["task_id"], {"done"})
        assert status["result"]["wallet"] == wallet


def test_inspect_account_records_background_error(monkeypatch):
    wallet = "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c"

    def fake_sync(*args, **kwargs):
        raise RuntimeError("Polymarket 暂时不可用")

    monkeypatch.setattr(history_sync, "_sync_wallet", fake_sync)

    result = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account({
        "identifier": wallet,
        "enabled": False,
    }))
    task = _wait_for_inspect_status(wallet, result["data"]["task_id"], {"error"})

    assert task["error_msg"] == "Polymarket 暂时不可用"
    assert task["finished_at"]


def test_print_stats_formats_large_amounts_in_ten_thousands(capsys):
    stats = {
        "bets": 1,
        "trade_fills": 1,
        "buy_fills": 1,
        "sell_fills": 0,
        "wins": 0,
        "losses": 1,
        "flats": 0,
        "open": 0,
        "invested": Decimal("12345.67"),
        "returned": Decimal("10000"),
        "current_value": Decimal("10000.01"),
        "pnl": Decimal("-12500"),
        "rebates": Decimal("0"),
        "pnl_with_rebates": Decimal("-12500"),
        "unmatched_redeems": 0,
    }

    polymarket_stats.print_stats(stats)

    output = capsys.readouterr().out
    assert "总投资:             1.23 万 USDC" in output
    assert "已回款:             10,000.00 USDC" in output
    assert "未结算持仓现值:     1.00 万 USDC" in output
    assert "下注净盈亏:         -1.25 万 USDC" in output
    assert "含返佣净盈亏:       -1.25 万 USDC" in output


def test_analyze_wallet_adds_user_name_and_id_to_printed_stats(monkeypatch, capsys):
    wallet = "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c"
    activity = _bet_rows("identity", 100, 120, 2_000_000_000 - 60)
    local_db = _LocalInspectDatabase(activity, [])
    local_db.get_leaderboard_tracker = lambda value: {"user_name": "Alice"}
    monkeypatch.setattr(
        account_activity_roi,
        "sync_and_calculate_wallet_activity_rois",
        lambda *args, **kwargs: {
            "sync": {},
            "roi": {
                "roi_data_source": "activity_hourly_cashflow",
                "roi_as_of": "2033-05-18T03:33:20+00:00",
                "day_roi": 0.2,
                "week_roi": 0.2,
                "month_roi": 0.2,
                "all_roi": 0.2,
                "day_complete": True,
                "week_complete": True,
                "month_complete": True,
                "all_complete": True,
                "day_calculable": True,
                "week_calculable": True,
                "month_calculable": True,
                "all_calculable": True,
            },
        },
    )
    monkeypatch.setattr(polymarket_stats, "fetch_positions", lambda api, value: [])
    elapsed_ticks = iter([100.0, 225.4])
    monkeypatch.setattr(polymarket_stats.time, "perf_counter", lambda: next(elapsed_ticks))

    _, stats, recent_rois = polymarket_stats.analyze_wallet(
        wallet,
        api=object(),
        db=local_db,
        now_timestamp=2_000_000_000,
    )
    polymarket_stats.print_stats(stats, recent_rois)

    assert stats["user_name"] == "Alice"
    assert stats["user_id"] == wallet
    assert stats["elapsed_seconds"] == pytest.approx(125.4)
    output = capsys.readouterr().out
    assert "用户名:             Alice" in output
    assert f"用户ID:             {wallet}" in output
    assert "统计耗时:           2分钟 5秒" in output


def test_unmatched_redeem_uses_half_as_estimated_profit(capsys):
    now = 2_000_000_000
    redeem = {
        "type": "REDEEM",
        "conditionId": "missing-buy",
        "title": "missing buy market",
        "outcome": "Yes",
        "usdcSize": "200",
        "timestamp": now - 60,
    }

    bets, stats = polymarket_stats.aggregate([redeem], [], [])
    recent_rois = polymarket_stats.calculate_recent_rois(bets, now)
    polymarket_stats.print_stats(stats, recent_rois)

    assert stats["unmatched_redeems"] == 1
    assert stats["estimated_redeem_profit"] == Decimal("100")
    assert stats["pnl"] == Decimal("100")
    assert len(bets) == 1
    assert bets[0].estimated is True
    assert recent_rois["recent_24h_positions"] == 1
    assert recent_rois["recent_24h_invested"] == Decimal("0")
    assert recent_rois["recent_24h_profit"] == Decimal("100")
    output = capsys.readouterr().out
    assert "已按 REDEEM 金额的 50% 估算盈利" in output
    assert "未计入逐单结果" not in output
