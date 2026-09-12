#!/usr/bin/env python3
"""Compare retained raw activity with the position aggregates, wallet by wallet."""

import argparse
import json
import sys
import time
from decimal import Decimal
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.database import Database
from webapp.routers import polymarket_stats


def _decode_rows(db: Database, table: str, wallet: str) -> list[dict]:
    with db._get_conn() as conn:
        rows = conn.execute(
            f"SELECT raw_data FROM {table} WHERE proxy_wallet = ? ORDER BY timestamp ASC, id ASC",
            (wallet,),
        ).fetchall()
    decoded = []
    for row in rows:
        try:
            item = json.loads(row["raw_data"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            item = {}
        if isinstance(item, dict):
            decoded.append(item)
    return decoded


def _wallets(db: Database, requested_wallet: str) -> list[str]:
    if requested_wallet:
        return [requested_wallet.strip().lower()]
    with db._get_conn() as conn:
        rows = conn.execute("""
            SELECT proxy_wallet FROM leaderboard_user_activity
            UNION
            SELECT proxy_wallet FROM leaderboard_user_activity_aggregates
            ORDER BY proxy_wallet
        """).fetchall()
    return [str(row["proxy_wallet"] or "").lower() for row in rows if row["proxy_wallet"]]


def _number(value) -> float:
    return float(value) if isinstance(value, Decimal) else float(value or 0)


def _performance(stats: dict, recent: dict, redeem_count: int) -> dict:
    invested = stats["invested"]
    pnl = stats["pnl"]
    return {
        "trade_fills": int(stats["trade_fills"]),
        "buy_fills": int(stats["buy_fills"]),
        "sell_fills": int(stats["sell_fills"]),
        "redeem_count": int(redeem_count),
        "invested_usdc": _number(invested),
        "returned_usdc": _number(stats["returned"]),
        "rebates_usdc": _number(stats["rebates"]),
        "net_profit_usdc": _number(pnl),
        "total_roi": _number(pnl / invested) if invested else 0.0,
        "recent_24h_invested_usdc": _number(recent["recent_24h_invested"]),
        "recent_24h_profit_usdc": _number(recent["recent_24h_profit"]),
        "recent_24h_roi": _number(recent["recent_24h_roi"]),
        "recent_week_invested_usdc": _number(recent["recent_week_invested"]),
        "recent_week_profit_usdc": _number(recent["recent_week_profit"]),
        "recent_week_roi": _number(recent["recent_week_roi"]),
        "recent_month_invested_usdc": _number(recent["recent_month_invested"]),
        "recent_month_profit_usdc": _number(recent["recent_month_profit"]),
        "recent_month_roi": _number(recent["recent_month_roi"]),
    }


def reconcile_wallet(db: Database, wallet: str, now_timestamp: int) -> dict:
    raw_rows = _decode_rows(db, "leaderboard_user_activity", wallet)
    closed_rows = _decode_rows(db, "leaderboard_user_closed_positions", wallet)
    bundle = db.get_leaderboard_user_activity_aggregate_bundle(wallet)

    raw_bets, raw_stats = polymarket_stats.aggregate(raw_rows, [], closed_rows)
    aggregate_bets, aggregate_stats = polymarket_stats.aggregate_activity_summaries(
        bundle["positions"],
        bundle["rebates"],
        bundle["unmatched_redeems"],
        [],
        closed_rows,
    )
    raw_recent = polymarket_stats.calculate_recent_rois(raw_bets, now_timestamp)
    aggregate_recent = polymarket_stats.calculate_recent_rois(aggregate_bets, now_timestamp)
    raw_redeems = sum(row.get("type") == "REDEEM" for row in raw_rows)
    aggregate_redeems = sum(
        int(row.get("redeemCount") or 0) for row in bundle["positions"]
    ) + len(bundle["unmatched_redeems"])
    raw_result = _performance(raw_stats, raw_recent, raw_redeems)
    aggregate_result = _performance(aggregate_stats, aggregate_recent, aggregate_redeems)
    differences = {
        key: aggregate_result[key] - raw_result[key]
        for key in raw_result
    }
    return {
        "wallet": wallet,
        "history_complete": bool(bundle["history_complete"]),
        "raw": raw_result,
        "aggregate": aggregate_result,
        "differences": differences,
        "matches": all(abs(value) < 0.000001 for value in differences.values()),
    }


def reconcile_all(db: Database, requested_wallet: str, now_timestamp: int) -> dict:
    wallets = _wallets(db, requested_wallet)
    results = [reconcile_wallet(db, wallet, now_timestamp) for wallet in wallets]
    failed = [result["wallet"] for result in results if not result["matches"]]
    return {
        "wallets": len(results),
        "matched_wallets": len(results) - len(failed),
        "failed_wallets": failed,
        "matches": not failed,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按钱包校验 activity 原始表与聚合表的成交、金额和 ROI。",
    )
    parser.add_argument(
        "--db",
        default=str(PROJECT_ROOT / "data" / "polymarket_esports.db"),
        help="SQLite 数据库路径",
    )
    parser.add_argument("--wallet", default="", help="可选钱包地址；留空校验全库")
    parser.add_argument(
        "--now-timestamp",
        type=int,
        default=0,
        help="ROI 统计截止时间；0 表示当前时间",
    )
    args = parser.parse_args()

    db = Database(args.db)
    now_timestamp = args.now_timestamp or int(time.time())
    result = reconcile_all(db, args.wallet, now_timestamp)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get("matches") else 1


if __name__ == "__main__":
    raise SystemExit(main())
