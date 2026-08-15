"""Polymarket 电竞赛事数据预测管线 - 主入口"""
import argparse
import sys
import os
from pathlib import Path

# 确保项目根目录在路径中
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.utils.logger import logger
from src.utils.config import config
from src.utils.database import Database
from src.orchestrator.scheduler import PipelineScheduler


def main():
    parser = argparse.ArgumentParser(
        description="Polymarket 电竞赛事数据预测管线"
    )
    parser.add_argument(
        "--mode", "-m",
        choices=["full", "pre_match", "pre_10h", "live", "collect", "init_db"],
        default="full",
        help="运行模式: full (全部), pre_match (赛前), pre_10h (赛前10小时), "
             "live (比赛期间), collect (仅采集), init_db (初始化数据库)"
    )
    parser.add_argument(
        "--config", "-c",
        default=None,
        help="配置文件路径"
    )
    parser.add_argument(
        "--once", action="store_true",
        help="live 模式下运行一次即退出（不循环）"
    )

    args = parser.parse_args()

    logger.info("starting pipeline", mode=args.mode, once=args.once)

    if args.mode == "init_db":
        # 仅初始化数据库
        db = Database()
        logger.info("database initialized", path=db.db_path)
        return

    # 初始化调度器
    scheduler = PipelineScheduler()

    if args.mode == "full":
        scheduler.run_all()
    elif args.mode == "pre_match":
        scheduler.run_pre_match()
    elif args.mode == "pre_10h":
        scheduler.run_pre_10h()
    elif args.mode == "live":
        if args.once:
            scheduler.run_live()
        else:
            while True:
                scheduler.run_live()
                import time
                time.sleep(30)
    elif args.mode == "collect":
        scheduler.run_pre_match()
        logger.info("collect mode completed")

    logger.info("pipeline finished", mode=args.mode)


if __name__ == "__main__":
    main()