import asyncio
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from webapp.routers import leaderboard_tracker, polymarket_stats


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


def test_inspect_account_calls_polymarket_stats_and_prints_rois(monkeypatch, capsys):
    wallet = "0x29b52d98ac9ef9414b04164246c95bc63d74cc6c"
    activity = _bet_rows("day", 100, 120, 2_000_000_000 - 60)
    bets, stats = polymarket_stats.aggregate(activity, [], [])
    recent_rois = polymarket_stats.calculate_recent_rois(bets, 2_000_000_000)
    calls = []

    def fake_analyze_wallet(value):
        calls.append(value)
        return bets, stats, recent_rois

    monkeypatch.setattr(polymarket_stats, "analyze_wallet", fake_analyze_wallet)

    result = asyncio.run(leaderboard_tracker.followed_accounts_inspect_account({
        "identifier": wallet,
        "enabled": True,
    }))

    assert calls == [wallet]
    assert result["code"] == 0
    assert result["data"]["summary"]["recent_24h_roi"] == 0.2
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
    for row in activity:
        row["name"] = "Alice"
        row["proxyWallet"] = wallet

    monkeypatch.setattr(
        polymarket_stats,
        "fetch_wallet",
        lambda api, value: (activity, [], []),
    )

    _, stats, recent_rois = polymarket_stats.analyze_wallet(
        wallet,
        api=object(),
        now_timestamp=2_000_000_000,
    )
    polymarket_stats.print_stats(stats, recent_rois)

    assert stats["user_name"] == "Alice"
    assert stats["user_id"] == wallet
    output = capsys.readouterr().out
    assert "用户名:             Alice" in output
    assert f"用户ID:             {wallet}" in output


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
