#!/usr/bin/env python3
"""批量更新盈亏曲线页缓存（薄封装，逻辑在 webapp/services/user_pnl_curves.py）。

对关注账号 ∪ 跟单追踪列表的用户逐个：
  1. 调 user-pnl 接口拉取全量盈亏曲线（interval=all, fidelity=1d）；
  2. 抓用户页头像；
  3. 计算全部ROI = 总盈亏/交易量（取 leaderboard_trackers 最新采集值）；
  4. 写入 user_pnl_cache，并记录 fetched_at 作为"上次更新时间"。

用法：
    .venv/bin/python scripts/update_user_pnl_curves.py            # 全部用户
    .venv/bin/python scripts/update_user_pnl_curves.py --wallet 0x...  # 指定钱包
    .venv/bin/python scripts/update_user_pnl_curves.py --limit 10 # 只更新前 10 个
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webapp.services.user_pnl_curves import run_update


def main():
    parser = argparse.ArgumentParser(description="批量更新盈亏曲线缓存")
    parser.add_argument("--limit", type=int, default=0, help="只更新前 N 个用户")
    parser.add_argument("--wallet", type=str, default="", help="只更新指定钱包")
    args = parser.parse_args()
    run_update(limit=args.limit, only_wallet=args.wallet)


if __name__ == "__main__":
    main()
