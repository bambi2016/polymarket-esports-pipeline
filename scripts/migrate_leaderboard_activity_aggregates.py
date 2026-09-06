#!/usr/bin/env python3
"""Aggregate a frozen leaderboard_user_activity snapshot in resumable batches."""

import argparse
import json
import sys
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.database import Database
from scripts.validate_leaderboard_activity_aggregates import reconcile_all


def main() -> int:
    parser = argparse.ArgumentParser(
        description="聚合 leaderboard_user_activity 快照，不删除原始数据。",
    )
    parser.add_argument(
        "--db",
        default=str(PROJECT_ROOT / "data" / "polymarket_esports.db"),
        help="SQLite 数据库路径",
    )
    parser.add_argument("--batch-size", type=int, default=10000, help="每批处理记录数")
    parser.add_argument(
        "--max-batches",
        type=int,
        default=0,
        help="最多处理批次数；0 表示持续到快照处理完成",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="完成后逐钱包对账成交、金额及日/周/月/总 ROI",
    )
    args = parser.parse_args()

    db = Database(args.db)
    preparation = db.prepare_leaderboard_user_activity_migration()
    print(json.dumps({"preparation": preparation}, ensure_ascii=False, sort_keys=True))
    batches = 0
    while True:
        result = db.migrate_leaderboard_user_activity_batch(args.batch_size)
        batches += 1
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        if result.get("completed"):
            break
        if args.max_batches > 0 and batches >= args.max_batches:
            break

    state = db.get_leaderboard_user_activity_migration_state()
    if args.validate and state.get("completed"):
        additive_validation = db.validate_leaderboard_user_activity_aggregates()
        wallet_validation = reconcile_all(db, "", int(time.time()))
        validation = {
            "additive": additive_validation,
            "wallets": wallet_validation,
            "matches": bool(additive_validation.get("matches") and wallet_validation.get("matches")),
        }
        print(json.dumps(validation, ensure_ascii=False, sort_keys=True))
        return 0 if validation.get("matches") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
