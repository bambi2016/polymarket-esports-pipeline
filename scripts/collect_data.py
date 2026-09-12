#!/usr/bin/env python3
"""Polymarket 电竞数据采集脚本

三阶段编排（A -> B -> C）:
    Phase A: Polymarket Gamma 增量采集（事件 + 市场，历史 + 新增）
    Phase B: 跨源关联（生成 data_source_mapping，将 Gamma 事件与 Tachio/PandaScore 比赛配对）
    Phase C: 按映射抓取外部比赛数据（Tachio/PandaScore 的比赛过程数据）

用法示例:
    # 只采集 Polymarket 电竞赛事 + 市场（增量）
    python -m scripts.collect_data --sources gamma

    # 关联 + 抓取外部比赛数据（需先有 gamma 事件落库）
    python -m scripts.collect_data --sources tachio pandascore

    # 完整流程
    python -m scripts.collect_data --all

    # 只跑 CS2
    python -m scripts.collect_data --sources gamma tachio --games cs2

    # 仅预览不落库
    python -m scripts.collect_data --sources gamma --dry-run

CLI 参数保持与 Web 后台 collector.py 兼容（--sources/--games/--dry-run/--all）。
`--sources` 决定执行哪些阶段：
    - 含 gamma   -> 同时触发 Phase A(gamma) + Phase B(匹配) + Phase C（若同时含外部源）
    - 含外部源   -> 触发 Phase B(匹配) + Phase C(抓取外部过程数据)
    - 含 clob    -> 采集订单簿快照（依赖已落库市场）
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
    from src.processors.matcher import MatchMatcher
except Exception as e:  # pragma: no cover
    print(f"[collect_data] 模块导入失败: {e}", file=sys.stderr)
    raise

ALL_SOURCES = ["tachio", "pandascore", "gamma", "clob"]
ALL_GAMES = ["lol", "dota2", "cs2"]
EXTERNAL_SOURCES = ["tachio", "pandascore"]
# 关联阈值
MATCHER_CONF_THRESHOLD = config.get("matcher", {}).get("confidence_threshold", 0.65)


def _load_collector(name: str):
    """按采集任务需要加载数据源，避免无关外部服务配置阻断其他同步流程。"""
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


# ---------------------------------------------------------------------------
# Phase A: Polymarket Gamma 增量采集
# ---------------------------------------------------------------------------
def collect_gamma(col, games, dry_run: bool, db) -> dict:
    """Gamma: 事件 + 市场，按已存 event_id 增量采集（含 closed 历史）"""
    summary = {"events_new": 0, "events_existing": 0, "markets": 0,
               "saved_events": 0, "saved_markets": 0, "history_events": 0}

    # 增量判断：已存在的 event_id 集合
    existing_ids = db.get_existing_event_ids() if db and not dry_run else set()
    existing_ids = existing_ids or set()

    collected_events = []
    for g in games:
        try:
            collected_events.extend(col.collect(game=g))
        except Exception as e:
            logger.warning("gamma collect failed", game=g, error=str(e))

    seen = set()
    for ev in collected_events:
        eid = ev.get("id")
        if not eid or eid in seen:
            continue
        # 过滤非电竞事件（防御：确保只落库 esports 标签的比赛）
        if not DataCleaner.is_esports_event(ev):
            continue
        seen.add(eid)
        cleaned_ev = DataCleaner.clean_event(ev)

        is_new = eid not in existing_ids
        if is_new:
            summary["events_new"] += 1
        else:
            summary["events_existing"] += 1

        if not dry_run:
            summary["saved_events"] += 1 if db.insert_event(cleaned_ev) else 0

        # 仅对新增事件抓取市场（增量核心：避免重复拉取已存在事件的市场）
        if not dry_run and is_new:
            try:
                raw_markets = col.get_markets(event_id=eid)
            except Exception as e:
                logger.warning("market fetch failed", event_id=eid, error=str(e))
                raw_markets = []
            for rm in raw_markets:
                summary["markets"] += 1
                cleaned_mkt = DataCleaner.clean_market(rm)
                summary["saved_markets"] += 1 if db.insert_market(cleaned_mkt) else 0

    # 历史数据补齐：拉取已关闭赛事的 Gamma 事件（按各游戏的 tag_slug 过滤，仅保存电竞）
    try:
        for g in games:
            tag_slug = col.GAME_TAG_SLUG_MAP.get(g)
            if not tag_slug:
                continue
            closed_events = col.get_events(active=False, closed=True,
                                           limit=100, tag_slug=tag_slug)
            for ev in closed_events:
                eid = ev.get("id")
                if not eid or eid in seen or eid in existing_ids:
                    continue
                if not DataCleaner.is_esports_event(ev):
                    continue
                seen.add(eid)
                cleaned_ev = DataCleaner.clean_event(ev)
                summary["history_events"] += 1
                if not dry_run:
                    summary["saved_events"] += 1 if db.insert_event(cleaned_ev) else 0
                    try:
                        raw_markets = col.get_markets(event_id=eid)
                    except Exception as e:
                        logger.warning("market fetch failed", event_id=eid, error=str(e))
                        raw_markets = []
                    for rm in raw_markets:
                        summary["markets"] += 1
                        summary["saved_markets"] += 1 if db.insert_market(DataCleaner.clean_market(rm)) else 0
    except Exception as e:
        logger.warning("gamma history collect failed", error=str(e))

    return summary


# ---------------------------------------------------------------------------
# Phase B: 跨源关联（生成 data_source_mapping）
# ---------------------------------------------------------------------------
def _fetch_external_matches_by_game(game: str) -> dict:
    """拉取某游戏外部源的比赛列表（tachio + pandascore）"""
    ext_by_source = {}
    try:
        tachio = _load_collector("tachio")
        t_matches = tachio.get_live(game)
        for m in t_matches:
            m["source"] = "tachio"
        ext_by_source["tachio"] = t_matches
    except Exception as e:
        logger.warning("tachio fetch failed", game=game, error=str(e))
        ext_by_source["tachio"] = []

    try:
        pandascore = _load_collector("pandascore")
        ps_game = pandascore._video_game_param(game)
        ps_matches = []
        try:
            ps_matches += pandascore.get_upcoming_matches(ps_game)
        except Exception as e:
            logger.debug("pandascore upcoming skip", game=game, error=str(e))
        try:
            ps_matches += pandascore.get_running_matches(ps_game)
        except Exception as e:
            logger.debug("pandascore running skip", game=game, error=str(e))
        for m in ps_matches:
            m["source"] = "pandascore"
        ext_by_source["pandascore"] = ps_matches
    except Exception as e:
        logger.warning("pandascore fetch failed", game=game, error=str(e))
        ext_by_source["pandascore"] = []

    return ext_by_source


def run_matching(db, games, dry_run: bool) -> dict:
    """生成 data_source_mapping：将 Gamma 事件与外部源比赛关联并落库"""
    summary = {"candidates": 0, "mapped": 0, "mapped_by_source": {}}
    if dry_run or db is None:
        logger.info("matching skipped (dry-run or no db)")
        return summary

    matcher_cfg = config.get("matcher", {})
    matcher = MatchMatcher(config=matcher_cfg)

    for game in games:
        # 未配对的 Gamma 事件（排除已有映射的）
        pm_events = db.get_upcoming_events(game=game)
        pending = []
        for ev in pm_events:
            mapped_t = db.get_mapping_by_event_and_source(ev["event_id"], "tachio")
            mapped_p = db.get_mapping_by_event_and_source(ev["event_id"], "pandascore")
            if not mapped_t or not mapped_p:
                pending.append(ev)
        if not pending:
            continue

        # 拉取外部比赛
        ext_matches = _fetch_external_matches_by_game(game)

        # 记录每个事件在每个源上是否匹配成功
        matched_events = set()

        # 匹配（按外部源分别匹配，保证每个源都有映射）
        for source, matches in ext_matches.items():
            if not matches:
                # 该源无可匹配赛事，全部标记 no_match
                for ev in pending:
                    db.upsert_event_sync(ev["event_id"], source, "no_match",
                                         f"{source} 未返回任何比赛数据")
                continue
            match_list = {f"{game}": matches}
            results = matcher.batch_match(pending, match_list)
            for r in results:
                r["external_source"] = source
                saved = db.insert_mapping(r)
                if saved:
                    pm_id = r.get("polymarket_event_id")
                    if pm_id:
                        matched_events.add((pm_id, source))
                    summary["mapped"] += 1
                    summary["mapped_by_source"][source] = summary["mapped_by_source"].get(source, 0) + 1
            summary["candidates"] += len(results)

            # 对未匹配到该源的事件写入 no_match 同步状态
            for ev in pending:
                pm_id = ev["event_id"]
                if (pm_id, source) not in matched_events:
                    db.upsert_event_sync(pm_id, source, "no_match",
                                         f"未匹配到 {source} 比赛")

    return summary


# ---------------------------------------------------------------------------
# Phase C: 按映射抓取外部比赛过程数据
# ---------------------------------------------------------------------------
def collect_by_mapping(db, games, dry_run: bool) -> dict:
    """按 data_source_mapping 抓取外部比赛数据并落库到 match_data"""
    summary = {"fetched": 0, "saved": 0, "errors": 0}
    if dry_run or db is None:
        logger.info("external-by-mapping skipped (dry-run or no db)")
        return summary

    mappings = db.get_mappings(confidence_min=0.6)

    # 按源分组，减少重复加载采集器
    loaders = {}

    for m in mappings:
        source = m.get("external_source")
        ext_id = m.get("external_match_id")
        pm_id = m.get("polymarket_event_id")
        if not ext_id or not source:
            # 跳过无效映射（source 或 external_match_id 为空）
            continue
        if source not in ("pandascore", "tachio"):
            continue

        # 跳过比赛已结束且已落库的（增量：只抓新的）
        existing = db.get_match(str(ext_id))
        if existing:
            if existing.get("status") == "finished":
                summary["fetched"] += 0  # 已完成，跳过
                if pm_id:
                    db.upsert_event_sync(pm_id, source, "synced", "外部比赛已落库")
                continue
            summary["fetched"] += 0  # 已落库，仅刷状态

        try:
            if source not in loaders:
                loaders[source] = _load_collector(source)
            col = loaders[source]

            if source == "pandascore":
                raw = col.get_match_by_id(int(ext_id))
            elif source == "tachio":
                raw = col.get_match(ext_id)
            else:
                continue

            cleaned = DataCleaner.clean_match(raw, source=source)
            summary["fetched"] += 1
            saved = db.insert_match(cleaned)
            summary["saved"] += 1 if saved else 0
            if pm_id:
                db.upsert_event_sync(
                    pm_id, source,
                    "synced" if saved else "error",
                    "" if saved else f"{source} 比赛数据写入失败"
                )
        except Exception as e:
            summary["errors"] += 1
            logger.debug("mapping fetch error", source=source, ext_id=str(ext_id), error=str(e))
            if pm_id:
                db.upsert_event_sync(pm_id, source, "error", f"{source} 抓取失败: {e}")

    return summary


# ---------------------------------------------------------------------------
# Phase: CLOB 订单簿
# ---------------------------------------------------------------------------
def collect_clob(col, dry_run: bool, db) -> dict:
    """Polymarket CLOB: 读取已落库市场的 clob_token_ids，抓订单簿快照"""
    summary = {"snapshots": 0, "saved": 0}
    if dry_run or db is None:
        logger.info("clob dry-run 需要已落库的市场，跳过订单簿抓取")
        return summary

    try:
        rows = db.get_markets_by_event(None) if hasattr(db, "get_markets_by_event") else []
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
# 主流程（三阶段编排）
# ---------------------------------------------------------------------------
def run(args) -> int:
    sources = args.all and ALL_SOURCES or args.sources
    games = args.games or ALL_GAMES

    db = None if args.dry_run else Database()
    results = {}

    has_gamma = "gamma" in sources
    has_external = any(s in sources for s in EXTERNAL_SOURCES)
    has_clob = "clob" in sources

    # ---- Phase A: Gamma 增量采集 ----
    if has_gamma:
        logger.info("=== Phase A: Gamma 事件/市场 增量采集", games=",".join(games))
        try:
            col = _load_collector("gamma")
            results["gamma"] = collect_gamma(col, games, args.dry_run, db)
            logger.info("Phase A done", summary=results["gamma"])
        except Exception as e:
            logger.error("Phase A failed", error=str(e))
            results["gamma"] = {"error": str(e)}

    # ---- Phase B: 跨源关联（需 gamma 数据 + 外部源）----
    if has_external:
        logger.info("=== Phase B: 跨源关联 (data_source_mapping)")
        results["matching"] = run_matching(db, games, args.dry_run)
        logger.info("Phase B done", summary=results["matching"])

        # ---- Phase C: 按映射抓取外部比赛过程数据 ----
        logger.info("=== Phase C: 按映射抓取外部比赛数据")
        results["match_data"] = collect_by_mapping(db, games, args.dry_run)
        logger.info("Phase C done", summary=results["match_data"])

    # ---- 可选: 单独采集外部源原始数据（不经映射，兼容旧行为）----
    for src in sources:
        if src in EXTERNAL_SOURCES and not has_gamma:
            # 仅外部源直采（无 gamma 引导时，直接抓 upcoming/running 落库）
            logger.info("=== 外部源直采", source=src)
            try:
                col = _load_collector(src)
                if src == "tachio":
                    r = {"lives": 0, "saved_matches": 0}
                    for g in games:
                        for rm in col.get_live(g):
                            cleaned = DataCleaner.clean_match(rm, source="tachio")
                            r["lives"] += 1
                            if not args.dry_run:
                                r["saved_matches"] += 1 if db.insert_match(cleaned) else 0
                    results[src] = r
                elif src == "pandascore":
                    r = {"fetched": 0, "saved_matches": 0}
                    for g in games:
                        psg = col._video_game_param(g)
                        for rm in col.get_upcoming_matches(psg) + col.get_running_matches(psg):
                            cleaned = DataCleaner.clean_match(rm, source="pandascore")
                            r["fetched"] += 1
                            if not args.dry_run:
                                r["saved_matches"] += 1 if db.insert_match(cleaned) else 0
                    results[src] = r
            except Exception as e:
                logger.error("external direct collect failed", source=src, error=str(e))
                results[src] = {"error": str(e)}

    # ---- CLOB（依赖已落库市场，通常单独运行）----
    if has_clob:
        logger.info("=== 订单簿快照 (clob)")
        try:
            col = _load_collector("clob")
            results["clob"] = collect_clob(col, args.dry_run, db)
        except Exception as e:
            logger.error("clob collect failed", error=str(e))
            results["clob"] = {"error": str(e)}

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
    parser = argparse.ArgumentParser(description="Polymarket 电竞数据采集脚本（三阶段编排）")
    parser.add_argument("--sources", nargs="+", choices=ALL_SOURCES,
                        default=["tachio"], help="指定数据源")
    parser.add_argument("--games", nargs="+", choices=ALL_GAMES,
                        default=None, help="指定游戏")
    parser.add_argument("--all", action="store_true",
                        help="采集全部数据源（完整 A->B->C 流程）")
    parser.add_argument("--dry-run", action="store_true",
                        help="仅预览不落库")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())