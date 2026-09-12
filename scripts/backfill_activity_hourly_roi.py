#!/usr/bin/env python3
"""Backfill local Activity hourly cashflow data and rebuild ROI snapshots."""

import argparse
import json
import sys
import time
from datetime import datetime, time as datetime_time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.database import Database
from webapp.jobs.leaderboard_user_history_sync import (
    ACTIVITY_RECORD_LIMIT,
    CLOSED_POSITION_RECORD_LIMIT,
    HISTORY_SYNC_WORKERS,
    sync_leaderboard_user_histories,
)
from webapp.services.account_activity_roi import (
    SNAPSHOT_TIMEZONE,
    calculate_wallet_activity_rois,
)


def _snapshot_as_of(data_date: str, now_timestamp: int) -> int:
    current_date = datetime.fromtimestamp(now_timestamp, SNAPSHOT_TIMEZONE).date()
    requested_date = datetime.strptime(data_date, "%Y-%m-%d").date()
    if requested_date >= current_date:
        return now_timestamp
    end_of_day = datetime.combine(
        requested_date,
        datetime_time(23, 59, 59),
        tzinfo=SNAPSHOT_TIMEZONE,
    )
    return int(end_of_day.timestamp())


def rebuild_snapshots(
    db: Database,
    wallets: list[str],
    *,
    now_timestamp: int,
    current_only: bool,
) -> dict:
    current_date = datetime.fromtimestamp(now_timestamp, SNAPSHOT_TIMEZONE).date().isoformat()
    pairs = (
        [{"proxy_wallet": wallet, "data_date": current_date} for wallet in wallets]
        if current_only
        else db.list_leaderboard_tracker_wallet_dates(wallets)
    )
    existing_pairs = {
        (str(row.get("proxy_wallet") or "").lower(), str(row.get("data_date") or ""))
        for row in pairs
    }
    for wallet in wallets:
        existing_pairs.add((wallet, current_date))

    written = 0
    failed = []
    for wallet, data_date in sorted(existing_pairs, key=lambda item: (item[1], item[0])):
        try:
            calculate_wallet_activity_rois(
                db,
                wallet,
                as_of_timestamp=_snapshot_as_of(data_date, now_timestamp),
                save_snapshot=True,
            )
            written += 1
        except Exception as exc:
            failed.append({"wallet": wallet, "data_date": data_date, "error": str(exc)})
    return {
        "requested": len(existing_pairs),
        "written": written,
        "failed": len(failed),
        "errors": failed[:100],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="10 线程回填 Activity 小时现金流，并重建本地 ROI 快照。",
    )
    parser.add_argument(
        "--db",
        default=str(PROJECT_ROOT / "data" / "polymarket_esports.db"),
        help="SQLite 数据库路径",
    )
    parser.add_argument(
        "--wallet",
        action="append",
        default=[],
        help="只处理指定钱包；可重复传入",
    )
    parser.add_argument("--workers", type=int, default=HISTORY_SYNC_WORKERS, help="并发线程数")
    parser.add_argument(
        "--activity-limit",
        type=int,
        default=ACTIVITY_RECORD_LIMIT,
        help="每个钱包最多聚合的 Activity 条数",
    )
    parser.add_argument(
        "--closed-position-limit",
        type=int,
        default=CLOSED_POSITION_RECORD_LIMIT,
        help="每个钱包最多保存的结束持仓条数",
    )
    parser.add_argument("--skip-sync", action="store_true", help="只根据本地小时表重算快照")
    parser.add_argument("--current-only", action="store_true", help="只生成当天快照")
    args = parser.parse_args()

    db = Database(args.db)
    wallets = sorted({
        str(wallet or "").strip().lower()
        for wallet in (args.wallet or db.get_leaderboard_tracker_wallets())
        if str(wallet or "").strip()
    })
    now_timestamp = int(time.time())
    sync_result = {"status": "skipped", "total_users": len(wallets), "errors": []}
    if not args.skip_sync:
        sync_result = sync_leaderboard_user_histories(
            db=db,
            wallets=wallets,
            activity_limit=max(1, int(args.activity_limit)),
            closed_position_limit=max(1, int(args.closed_position_limit)),
            now_timestamp=now_timestamp,
            workers=max(1, int(args.workers)),
        )
        if sync_result.get("status") == "paused":
            print(json.dumps({"sync": sync_result}, ensure_ascii=False, indent=2))
            return 1

    failed_wallets = {
        str(item.get("wallet") or "").strip().lower()
        for item in (sync_result.get("errors") or [])
    }
    snapshot_result = rebuild_snapshots(
        db,
        [wallet for wallet in wallets if wallet not in failed_wallets],
        now_timestamp=now_timestamp,
        current_only=bool(args.current_only),
    )
    result = {"sync": sync_result, "snapshots": snapshot_result}
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if not failed_wallets and snapshot_result["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
