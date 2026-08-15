#!/usr/bin/env python3
"""Polymarket 电竞数据采集脚本

独立入口：在配置好 API Key 后，从各数据源拉取原始数据，
清洗后落库到 SQLite，并输出采集摘要。可配合 --dry-run 预览。

用法示例:
    # 采集 Tachio 的 lol/dota2/cs2 赛程和实时数据并落库
    python -m scripts.collect_data --sources tachio

    # 采集 Tachio + PandaScore 双源，仅预览不落库
    python -m scripts.collect_data --sources tachio pandascore --dry-run

    # 只采集 CS2
    python -m scripts.collect_data --sources tachio pandascore --games cs2

    # 采集 Polymarket 电竞赛事 + 市场 + 订单簿
    python -m scripts.collect_data --sources gamma clob

    # 全部数据源
    python -m scripts.collect_data --all
"""
import argparse
import json
import sys
from pathlib import Path
from datetime import datetime

# ---- 路径与包导入 ----
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    from src.utils.logger import logger
    from src.utils.config import config
    from src.utils.database import Database
    from src.processors.cleaner import DataCleaner
except Exception as e:  # pragma: no cover
    print(f"[collect_data] 模块导入失败: {e}", file=sys.stderr)
    raise

ALL_SOURCES = ["tachio", "pandascore", "gamma", "clob"]
ALL_GAMES = ["lol", "dota2", "cs2"]


def _load_collector(name: str):
    """懒加载采集器，避免未使用的源因密钥缺失报错"""
    if name == "tachio":
        from src.collectors.tachio_sports import TachioSportsCollector
        return TachioSportsCollector()
    if name == "pandascore":
        from src.collectors.pandascore import PandaScoreCollector
        return PandaScoreCollector()
    if name == "gamma":
        from src.collectors.polymarket_gamma import PolymarketGammaCollector
        return PolymarketGammaCollector()
    if name == "clob":
        from src.collectors.polymarket_clob import PolymarketCLOBCollector
        return PolymarketCLOBCollector()
    raise ValueError(f"未知数据源: {name}")


def _sum(opt: dict, key: str, default=0):
    return opt.get(key, default)


# ---------------------------------------------------------------------------
# 各数据源采集方法
# ---------------------------------------------------------------------------
def collect_tachio(col, games, dry_run: bool, db):
    """Tachio: 赛程 + 实时"""
    summary = {"schedules": 0, "lives": 0, "saved_matches": 0}
    for g in games:
        raw_schedule = col.get_schedule(g)
        raw_live = col.get_live(g)
        summary["schedules"] += len(raw_schedule)
        summary["lives"] += len(raw_live)

        for rm in raw_schedule:
            cleaned = DataCleaner.clean_match(rm, source="tachio")
            if not dry_run:
                summary["saved_matches"] += 1 if db.insert_match(cleaned) else 0
        for rm in raw_live:
            cleaned = DataCleaner.clean_match(rm, source="tachio")
            if not dry_run:
                summary["saved_matches"] += 1 if db.insert_match(cleaned) else 0
    return summary


def collect_pandascore(col, games, dry_run: bool, db):
    """PandaScore: upcoming + running（注意 cs2 -> csgo slug）"""
    summary = {"upcoming": 0, "running": 0, "saved_matches": 0}
    ps_games = ["csgo" if g == "cs2" else g for g in games]
    for g in ps_games:
        raw_up = col.get_upcoming_matches(g)
        raw_run = col.get_running_matches(g)
        summary["upcoming"] += len(raw_up)
        summary["running"] += len(raw_run)

        for rm in raw_up:
            cleaned = DataCleaner.clean_match(rm, source="pandascore")
            if not dry_run:
                summary["saved_matches"] += 1 if db.insert_match(cleaned) else 0
        for rm in raw_run:
            cleaned = DataCleaner.clean_match(rm, source="pandascore")
            if not dry_run:
                summary["saved_matches"] += 1 if db.insert_match(cleaned) else 0
    return summary


def collect_gamma(col, games, dry_run: bool, db):
    """Polymarket Gamma: 事件 + 市场"""
    summary = {"events": 0, "markets": 0, "saved_events": 0, "saved_markets": 0}
    collected_events = []
    for g in games:
        collected_events.extend(col.collect(game=g))

    seen = set()
    for ev in collected_events:
        eid = ev.get("id")
        if eid in seen:
            continue
        seen.add(eid)
        cleaned_ev = DataCleaner.clean_event(ev)
        summary["events"] += 1
        if not dry_run:
            summary["saved_events"] += 1 if db.insert_event(cleaned_ev) else 0

        # 取该事件的市场
        try:
            raw_markets = col.get_markets(event_id=eid)
        except Exception as e:
            logger.warning("market fetch failed", event_id=eid, error=str(e))
            raw_markets = []
        for rm in raw_markets:
            cleaned_mkt = DataCleaner.clean_market(rm)
            summary["markets"] += 1
            if not dry_run:
                summary["saved_markets"] += 1 if db.insert_market(cleaned_mkt) else 0
    return summary


def collect_clob(col, games, dry_run: bool, db):
    """Polymarket CLOB: 读取已落库市场的 clob_token_ids，抓订单簿快照"""
    summary = {"snapshots": 0, "saved": 0}
    if dry_run:
        logger.info("clob dry-run 需要已落库的市场，跳过订单簿抓取")
        return summary

    # 从数据库取最近的市场 token
    try:
        rows = db.get_markets_by_event(None) if hasattr(db, "get_markets_by_event") else []
        # 兜底: 直接查 markets 表
        if not rows:
            conn = db._get_conn()
            try:
                cur = conn.execute(
                    "SELECT market_id, clob_token_ids FROM markets "
                    "WHERE clob_token_ids IS NOT NULL AND clob_token_ids != '[]' "
                    "LIMIT 50"
                )
                rows = [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
    except Exception as e:
        logger.warning("load markets for clob failed", error=str(e))
        rows = []

    for row in rows:
        market_id = row.get("market_id")
        mkt_clob = row.get("clob_token_ids") or row.get("clobTokenIds")
        if isinstance(mkt_clob, str):
            try:
                token_ids = json.loads(mkt_clob)
            except json.JSONDecodeError:
                token_ids = []
        else:
            token_ids = mkt_clob or []
        for token_id in token_ids[:2]:
            try:
                snapshot = col.collect_book_snapshot(token_id, market_id)
                summary["snapshots"] += 1
                summary["saved"] += 1 if db.insert_orderbook(snapshot) else 0
            except Exception as e:
                logger.debug("snapshot skip", token_id=str(token_id), error=str(e))
    return summary


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run(args) -> int:
    sources = args.all and ALL_SOURCES or args.sources
    games = args.games or ALL_GAMES

    db = None if args.dry_run else Database()
    results = {}

    for src in sources:
        logger.info("=== 开始采集", source=src, games=",".join(games))
        try:
            col = _load_collector(src)
            if src == "tachio":
                r = collect_tachio(col, games, args.dry_run, db)
            elif src == "pandascore":
                r = collect_pandascore(col, games, args.dry_run, db)
            elif src == "gamma":
                r = collect_gamma(col, games, args.dry_run, db)
            elif src == "clob":
                r = collect_clob(col, games, args.dry_run, db)
            else:
                continue
            results[src] = r
            logger.info("采集完成", source=src, summary=r)
        except Exception as e:
            logger.error("采集失败", source=src, error=str(e))
            results[src] = {"error": str(e)}

    # 输出摘要
    print("\n========== 采集摘要 ==========")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    print("================================")
    if args.dry_run:
        print("[dry-run] 未写入数据库")
    else:
        print(f"[ok] 数据已写入: {db.db_path if db else 'N/A'}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Polymarket 电竞数据采集脚本")
    parser.add_argument("--sources", nargs="+", choices=ALL_SOURCES,
                        default=["tachio"], help="指定数据源")
    parser.add_argument("--games", nargs="+", choices=ALL_GAMES,
                        default=None, help="指定游戏")
    parser.add_argument("--all", action="store_true",
                        help="采集全部数据源")
    parser.add_argument("--dry-run", action="store_true",
                        help="仅预览不落库")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())