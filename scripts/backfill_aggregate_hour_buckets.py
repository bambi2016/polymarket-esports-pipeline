#!/usr/bin/env python3
"""回填 leaderboard_user_activity_aggregates 的小时桶（hour_start >= 0）。

背景：v2 结构在 aggregates 表新增 hour_start 维度，ROI 区间计算以小时桶为主
数据源。升级迁移只把旧全历史行搬入 hour_start=-1 哨兵行，小时桶需要从明细
表（leaderboard_user_activity）重算回填。本脚本按钱包批量回填，支持断点续跑。

用法：
  .venv/bin/python scripts/backfill_aggregate_hour_buckets.py            # 全部钱包
  .venv/bin/python scripts/backfill_aggregate_hour_buckets.py --wallet 0xabc
  .venv/bin/python scripts/backfill_aggregate_hour_buckets.py --limit 100
  .venv/bin/python scripts/backfill_aggregate_hour_buckets.py --resume  # 跳过已有小时桶的钱包

说明：
- 复用 Database.ensure_aggregates_hourly_backfill（幂等：已有小时桶的钱包跳过）。
- 只写小时桶行，不触碰全历史行/明细/旁路表。
- aggregate_only 库没有明细，回填会跳过（ROI 区间计算将回退明细或全历史口径）。
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.utils.database import Database


def iter_wallets(db: Database, wallet: str = "", limit: int = 0):
    conn = db._get_conn()
    try:
        if wallet:
            rows = conn.execute(
                "SELECT DISTINCT proxy_wallet FROM leaderboard_user_activity "
                "WHERE proxy_wallet = ? ORDER BY proxy_wallet",
                (str(wallet).strip().lower(),),
            ).fetchall()
        else:
            sql = "SELECT DISTINCT proxy_wallet FROM leaderboard_user_activity ORDER BY proxy_wallet"
            params: list = []
            if limit > 0:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(sql, params).fetchall()
        return [str(r["proxy_wallet"]) for r in rows]
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="", help="指定 SQLite 库路径（默认取配置 storage.path）")
    parser.add_argument("--wallet", default="", help="只回填指定钱包")
    parser.add_argument("--limit", type=int, default=100, help="最多回填钱包数（用于小批量试跑）")
    parser.add_argument("--resume", action="store_true", help="跳过已有小时桶的钱包（断点续跑）")
    args = parser.parse_args()

    db = Database(args.db) if args.db else Database()
    wallets = iter_wallets(db, wallet=args.wallet, limit=args.limit)
    print(f"待回填钱包数: {len(wallets)}", flush=True)

    done = skipped = 0
    for i, wallet in enumerate(wallets, 1):
        try:
            backfilled = db.ensure_aggregates_hourly_backfill(wallet)
        except Exception as exc:  # noqa: BLE001 - 单个钱包失败不阻断批量
            print(f"[{i}/{len(wallets)}] FAIL {wallet}: {exc}", flush=True)
            continue
        if backfilled:
            done += 1
            print(f"[{i}/{len(wallets)}] OK   {wallet}（小时桶已回填）", flush=True)
        else:
            skipped += 1
            if args.resume:
                print(f"[{i}/{len(wallets)}] SKIP {wallet}（已有小时桶或无明细）", flush=True)
    print(f"完成：回填 {done} 个钱包，跳过 {skipped} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
