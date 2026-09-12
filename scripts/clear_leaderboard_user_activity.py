#!/usr/bin/env python3
"""Clear retained raw leaderboard activity in small, resumable transactions."""

import argparse
import sqlite3
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description="分批清空 leaderboard_user_activity 原始明细。")
    parser.add_argument(
        "--db",
        default=str(PROJECT_ROOT / "data" / "polymarket_esports.db"),
        help="SQLite 数据库路径",
    )
    parser.add_argument("--batch-size", type=int, default=5000, help="每批删除数量")
    args = parser.parse_args()

    batch_size = max(100, min(int(args.batch_size), 10000))
    conn = sqlite3.connect(args.db, timeout=60.0)
    conn.execute("PRAGMA busy_timeout = 60000")
    started_at = time.monotonic()
    deleted = 0
    batches = 0
    try:
        while True:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM leaderboard_user_activity WHERE id IN ("
                "SELECT id FROM leaderboard_user_activity ORDER BY id LIMIT ?)",
                (batch_size,),
            )
            batch_deleted = max(0, int(cursor.rowcount or 0))
            conn.commit()
            deleted += batch_deleted
            batches += 1
            if batches == 1 or batches % 100 == 0 or batch_deleted < batch_size:
                elapsed = int(time.monotonic() - started_at)
                print(
                    f"batches={batches} deleted={deleted} "
                    f"last_batch={batch_deleted} elapsed_seconds={elapsed}",
                    flush=True,
                )
            if batch_deleted == 0:
                break
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
