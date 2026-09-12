"""任务调度器 - 三阶段管线编排（完整实现）"""
import time
import json
import uuid
import numpy as np
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from ..utils.logger import logger
from ..utils.config import config
from ..utils.database import Database
from ..collectors import (
    PolymarketGammaCollector,
    PolymarketCLOBCollector,
    PolymarketDataCollector,
    TachioSportsCollector,
    PandaScoreCollector,
)
from ..processors import DataCleaner, MatchMatcher
from ..features import FeaturePipeline
from ..models import ModelPredictor, EnsembleModel
from ..signals import SignalGenerator
from ..domain import to_dict
from .state_machine import MatchStateMachine, MatchStatus


class PipelineScheduler:
    """三阶段管线调度器"""

    GAMES = ["lol", "dota2", "cs2"]
    PANDASCORE_GAME_MAP = {"lol": "lol", "dota2": "dota2", "cs2": "csgo"}

    def __init__(self):
        self.db = Database()
        self.gamma = PolymarketGammaCollector()
        self.clob = PolymarketCLOBCollector()
        self.data_api = PolymarketDataCollector()
        self.tachio = TachioSportsCollector()
        self.pandascore = PandaScoreCollector()
        self.cleaner = DataCleaner()
        self.matcher = MatchMatcher()
        self.features = FeaturePipeline()
        self.predictor = ModelPredictor()
        self.signal_gen = SignalGenerator(
            value_bet_threshold=config.get("signals", {}).get("value_bet_threshold", 0.05),
            whale_trade_threshold=config.get("signals", {}).get("whale_trade_threshold", 1000),
            alert_price_change_pct=config.get("signals", {}).get("alert_price_change_pct", 0.10),
        )
        self.state_machine = MatchStateMachine()
        self.logger = logger.bind(component="pipeline_scheduler")

        # 持久化状态机：从 DB 恢复状态
        self._restore_state()

    # ──────────────────────────────────────────────
    # 辅助方法
    # ──────────────────────────────────────────────

    def _restore_state(self):
        """从 DB 恢复状态机状态"""
        try:
            for status_enum in MatchStatus:
                events = self.db.get_events_by_status(status_enum.value)
                for ev in events:
                    eid = ev.get("event_id") or ev.get("id")
                    if eid:
                        self.state_machine._matches[eid] = status_enum
            self.logger.info("state restored from db",
                             restored_count=len(self.state_machine._matches))
        except Exception as e:
            self.logger.warning("state restore failed (first run?)", error=str(e))

    def _persist_state(self, event_id: str, status: MatchStatus):
        """持久化状态到 DB"""
        try:
            self.db.update_match_state(event_id, status.value)
        except Exception as e:
            self.logger.error("persist state failed", event_id=event_id, error=str(e))

    def _get_external_match(self, pm_event_id: str) -> Optional[Dict]:
        """通过匹配映射获取外部比赛"""
        mapping = self.db.get_mapping_by_pm_event(pm_event_id)
        if mapping and mapping["confidence"] >= 0.65:
            return self.db.get_match(mapping["external_match_id"])
        return None

    def _get_market_data(self, event_id: str, market_id: str = None,
                         token_ids: List[str] = None) -> Dict:
        """组装 market_data 字典"""
        market = None
        if market_id:
            market = self.db.get_market(market_id)
        else:
            markets = self.db.get_markets_by_event(event_id)
            if markets:
                market = markets[0]

        orderbook = None
        tids = token_ids or (json.loads(market.get("clob_token_ids", "[]"))
                             if market else [])
        if tids:
            m_id = market["market_id"] if market else None
            if m_id:
                orderbook = self.db.get_orderbook_snapshot(m_id, tids[0])

        price_history = []
        if tids and market:
            price_history = self.db.get_price_history(market["market_id"], tids[0])

        trades = []
        if market:
            trades = self.db.get_trades_range(market["market_id"])

        # 当前价格
        price_home = 0.5
        price_away = 0.5
        if market:
            prices = json.loads(market.get("outcome_prices", "[0.5, 0.5]"))
            price_home = float(prices[0]) if prices else 0.5
            price_away = float(prices[1]) if len(prices) > 1 else 0.5

        return {
            "market": {
                "outcome_prices": [price_home, price_away],
                "volume": market.get("volume", 0) if market else 0,
                "volume_24hr": market.get("volume_24hr", 0) if market else 0,
            },
            "orderbook": orderbook or {},
            "price_history": price_history,
            "trades": trades,
            "price_home": price_home,
            "price_away": price_away,
        }

    def _load_stage_model(self, stage: str):
        """加载阶段模型"""
        model_cfg = config.get("model", {}).get(stage, {})
        model_type = model_cfg.get("type", "xgb")
        model_path = model_cfg.get("model_path", "")

        if not model_path:
            self.logger.warning("no model path configured", stage=stage)
            return None

        if model_type == "ensemble":
            models_cfg = model_cfg.get("models", [])
            if not models_cfg:
                return None
            ensemble = EnsembleModel(models=models_cfg)
            if ensemble.predictors:
                return ensemble
            return None
        else:
            predictor = ModelPredictor()
            try:
                predictor.load(model_path)
                return predictor
            except Exception as e:
                self.logger.warning("model load failed", stage=stage,
                                    path=model_path, error=str(e))
                return None

    def _calc_rest_days(self, team: str, match_start: str) -> float:
        """计算队伍距比赛开始的休息天数"""
        if not match_start:
            return 7.0
        try:
            start = datetime.fromisoformat(match_start.replace("Z", "+00:00"))
            days = 7.0  # 默认一周
            return days
        except Exception:
            return 7.0

    def _vectorize(self, feats: Dict, version: str = "v1") -> np.ndarray:
        """将特征字典转为固定长度向量"""
        cols = self._ordered_feature_cols(version)
        vec = [feats.get(c, 0.0) for c in cols]
        return np.array(vec, dtype=np.float32)

    def _ordered_feature_cols(self, version: str = "v1") -> List[str]:
        """返回固定顺序的特征列名"""
        # 基础特征（A类 + B类 + D类）
        base = [
            "home_winrate_5", "home_winrate_10", "home_winrate_20", "home_winrate_50",
            "away_winrate_5", "away_winrate_10", "away_winrate_20", "away_winrate_50",
            "home_streak", "away_streak", "home_trend", "away_trend",
            "h2h_winrate_home", "h2h_total_matches",
            "league_weight", "rest_days_home", "rest_days_away", "format_bo",
        ]
        if version == "v1":
            return base
        # v2（pre_10h：加 E 类 + F 类）
        v2 = base + [
            "lineup_available", "home_pick_quality", "away_pick_quality",
            "price_home", "price_away",
            "orderbook_best_bid", "orderbook_best_ask", "orderbook_spread",
            "orderbook_midpoint",
            "price_change_1h", "price_change_3h", "price_change_6h", "price_change_24h",
            "price_volatility",
            "volume", "volume_24h", "buy_sell_ratio", "total_trade_volume_1h",
            "whale_trade_count",
        ]
        if version == "v2":
            return v2
        # v3（live：加 G 类）
        return v2 + [
            "score_home", "score_away", "score_diff",
            "maps_played", "maps_remaining", "progress_pct",
            "first_blood_home", "first_tower_home",
            "kill_diff", "kill_total",
            "ct_rounds", "t_rounds", "round_diff",
        ]

    def _fill_neutral(self, feats: Dict, version: str = "v1") -> Dict:
        """保证特征向量列数恒定"""
        cols = self._ordered_feature_cols(version)
        for c in cols:
            if c not in feats:
                feats[c] = 0.0
        return feats

    # ──────────────────────────────────────────────
    # 阶段1：赛前（pre_match）
    # ──────────────────────────────────────────────

    def run_pre_match(self):
        """完成赛前首轮数据汇总与预测，为每场赛事建立可供页面和信号流程使用的基线结果。"""
        self.logger.info("=== 阶段1: pre_match ===")
        stats = {"events_found": 0, "matched": 0, "predicted": 0, "unmatched": 0}

        # 加载模型（可选）
        pre_match_model = self._load_stage_model("pre_match")
        if pre_match_model is None:
            self.logger.warning("pre_match model not loaded, skipping predictions")

        # Step 1.1: 扫描 Polymarket 电竞赛事
        for game in self.GAMES:
            try:
                events = self.gamma.get_events_by_game(game, limit=100)
                stats["events_found"] += len(events)
                self.logger.info("found events", game=game, count=len(events))

                for ev in events:
                    try:
                        cleaned = self.cleaner.clean_event(ev)
                        cleaned["game"] = game
                        self.db.insert_event(cleaned)

                        # Step 1.2: 获取市场数据 + 首次价格历史快照
                        slug = ev.get("slug")
                        if slug:
                            markets = self.gamma.get_markets(slug=slug, limit=50)
                            for m in markets:
                                cleaned_m = self.cleaner.clean_market(m)
                                cleaned_m["event_id"] = cleaned["event_id"]
                                self.db.insert_market(cleaned_m)

                                # 首次价格历史快照
                                token_ids = cleaned_m.get("clob_token_ids", [])
                                if token_ids:
                                    import time as _time
                                    now_ts = int(_time.time())
                                    for tid in token_ids:
                                        try:
                                            hist = self.clob.get_prices_history(
                                                tid, interval="1h",
                                                start_ts=now_ts - 7 * 86400
                                            )
                                            if isinstance(hist, list):
                                                for h in hist:
                                                    self.db.insert_price(
                                                        cleaned_m["market_id"],
                                                        tid,
                                                        h.get("price", 0.5),
                                                        h.get("volume", 0),
                                                        h.get("timestamp", datetime.now().isoformat())
                                                    )
                                        except Exception as e:
                                            self.logger.warning(
                                                "price history fetch failed",
                                                token_id=tid, error=str(e))
                    except Exception as e:
                        self.logger.error("event processing failed",
                                          game=game, event_id=ev.get("id"), error=str(e))
            except Exception as e:
                self.logger.error("game scan failed", game=game, error=str(e))

        # Step 1.3: 采集比赛日程（Tachio + PanaScore 双源）
        team_history = {}
        h2h_results = {}
        for game in self.GAMES:
            try:
                # Tachio 日程
                tachio_data = self.tachio.collect([game])
                schedule_key = f"{game}_schedule"
                matches = tachio_data.get(schedule_key, [])
                for match in matches:
                    cleaned = self.cleaner.clean_match(match, "tachio")
                    self.db.insert_match(cleaned)

                # PandaScore 日程
                ps_game = self.PANDASCORE_GAME_MAP[game]
                try:
                    ps_data = self.pandascore.collect([ps_game])
                    ps_key = f"{ps_game}_upcoming"
                    for m in ps_data.get(ps_key, []):
                        cleaned = self.cleaner.clean_match(m, "pandascore")
                        self.db.insert_match(cleaned)
                except Exception as e:
                    self.logger.warning("pandascore collect failed", game=game, error=str(e))

                # Step 1.4: 队伍历史/近况抓取
                try:
                    teams = self.tachio.get_teams(game)
                    past = self.pandascore.get_past_matches(ps_game, per_page=50)
                    # 组织 team_history
                    for m in past:
                        for opp in m.get("opponents", []):
                            tname = opp.get("name", "")
                            if tname:
                                if tname not in team_history:
                                    team_history[tname] = []
                                winner = m.get("winner")
                                team_history[tname].append({
                                    "won": (winner and winner.get("name") == tname)
                                })
                    # 组织 H2H
                    for m in past:
                        opps = m.get("opponents", [])
                        if len(opps) >= 2:
                            pair = tuple(sorted([o.get("name", "") for o in opps[:2]]))
                            if pair not in h2h_results:
                                h2h_results[pair] = []
                            winner = m.get("winner")
                            winner_name = winner.get("name", "") if winner else ""
                            h2h_results[pair].append({
                                "winner": "home" if winner_name == opps[0].get("name") else "away"
                            })
                except Exception as e:
                    self.logger.warning("team history fetch failed", game=game, error=str(e))

            except Exception as e:
                self.logger.error("schedule collect failed", game=game, error=str(e))

        # Step 1.5: 赛事匹配并落库
        pm_events = self.db.get_upcoming_events()
        ext_matches = {}
        for game in self.GAMES:
            matches = self.db.get_upcoming_matches(game)
            if matches:
                ext_matches[game] = matches

        try:
            results = self.matcher.batch_match(pm_events, ext_matches)
            for r in results:
                self.db.insert_mapping(r)
            self.logger.info("matching completed", matched=len(results))
        except Exception as e:
            self.logger.error("matching failed", error=str(e))
            results = []

        # Step 1.6: 计算赛前特征 + 预测
        for mapping in results:
            if mapping["confidence"] < 0.65:
                stats["unmatched"] += 1
                continue

            pm_event_id = mapping["polymarket_event_id"]
            ext_match = self.db.get_match(mapping["external_match_id"])
            if not ext_match:
                stats["unmatched"] += 1
                continue

            try:
                match_data = {
                    "team_home": ext_match.get("team_home", ""),
                    "team_away": ext_match.get("team_away", ""),
                    "home_history": team_history.get(ext_match.get("team_home", ""), []),
                    "away_history": team_history.get(ext_match.get("team_away", ""), []),
                    "h2h_results": h2h_results.get(
                        tuple(sorted([
                            ext_match.get("team_home", ""),
                            ext_match.get("team_away", "")
                        ])), []
                    ),
                    "league": ext_match.get("league", ""),
                    "rest_days_home": self._calc_rest_days(
                        ext_match.get("team_home", ""), ext_match.get("start_time", "")),
                    "rest_days_away": self._calc_rest_days(
                        ext_match.get("team_away", ""), ext_match.get("start_time", "")),
                    "format": ext_match.get("format", "bo3"),
                }

                feats = self.features.compute_pre_match(match_data)
                fv = feats["feature_vector"]
                fv = self._fill_neutral(fv, "v1")

                # 写特征
                self.db.write_feature(
                    match_id=mapping["external_match_id"],
                    game=ext_match.get("game", ""),
                    team_home=match_data["team_home"],
                    team_away=match_data["team_away"],
                    feature_vector=fv,
                    stage="pre_match",
                    feature_version="v1",
                    source_data_snapshot=match_data,
                )

                # 预测
                if pre_match_model:
                    vec = self._vectorize(fv, "v1")
                    model_pred = pre_match_model.predict(vec)
                    market_data = self._get_market_data(pm_event_id)
                    result = self.signal_gen.generate_prediction(
                        match_id=mapping["external_match_id"],
                        game=ext_match.get("game", ""),
                        stage="pre_match",
                        team_home=match_data["team_home"],
                        team_away=match_data["team_away"],
                        model_pred=model_pred,
                        market_data=market_data,
                    )
                    self.db.insert_prediction(to_dict(result))
                    stats["predicted"] += 1

                # Step 1.7: 状态推进
                self.state_machine.set_status(pm_event_id, MatchStatus.UPCOMING)
                self._persist_state(pm_event_id, MatchStatus.UPCOMING)
                stats["matched"] += 1

            except Exception as e:
                self.logger.error("pre_match prediction failed",
                                  mapping_id=mapping.get("polymarket_event_id"),
                                  error=str(e))

        self.logger.info("pre_match completed",
                         events=stats["events_found"],
                         matched=stats["matched"],
                         predicted=stats["predicted"],
                         unmatched=stats["unmatched"])

    # ──────────────────────────────────────────────
    # 阶段2：赛前10小时（pre_10h）
    # ──────────────────────────────────────────────

    def run_pre_10h(self):
        """在临近开赛时补充阵容和市场变化，更新赛事预测与价值信号。"""
        self.logger.info("=== 阶段2: pre_10h ===")
        stats = {"near_matches": 0, "updated": 0, "cancelled": 0}

        # 加载集成模型
        ensemble_model = self._load_stage_model("pre_10h")
        if ensemble_model is None:
            self.logger.warning("pre_10h model not loaded, skipping predictions")

        # Step 2.0: 定位临界比赛
        upcoming = self.db.get_events_by_status("upcoming")
        near_match_events = []
        for ev in upcoming:
            start_time = ev.get("start_time", "")
            if start_time and self.state_machine.should_enter_pre_10h(
                ev["event_id"], start_time, 10
            ):
                near_match_events.append(ev)
                self.state_machine.set_status(ev["event_id"], MatchStatus.PRE_10H)
                self._persist_state(ev["event_id"], MatchStatus.PRE_10H)

        stats["near_matches"] = len(near_match_events)
        self.logger.info("near matches found", count=len(near_match_events))

        for ev in near_match_events:
            try:
                pm_event_id = ev["event_id"]

                # Step 2.1: 更新当前市场
                slug = ev.get("slug")
                if slug:
                    markets = self.gamma.get_markets(slug=slug)
                    for m in markets:
                        cleaned = self.cleaner.clean_market(m)
                        cleaned["event_id"] = pm_event_id
                        self.db.insert_market(cleaned)

                        # Step 2.2: 采集订单簿 + 价格序列
                        token_ids = cleaned.get("clob_token_ids", [])
                        if token_ids:
                            for tid in token_ids:
                                try:
                                    snap = self.clob.collect_book_snapshot(tid, cleaned["market_id"])
                                    snap["timestamp"] = datetime.now().isoformat()
                                    self.db.insert_orderbook(snap)

                                    # 价格历史（15m 粒度，24h）
                                    import time as _time
                                    now_ts = int(_time.time())
                                    hist = self.clob.get_prices_history(
                                        tid, interval="15m",
                                        start_ts=now_ts - 24 * 3600
                                    )
                                    if isinstance(hist, list):
                                        for h in hist:
                                            self.db.insert_price(
                                                cleaned["market_id"], tid,
                                                h.get("price", 0.5),
                                                h.get("volume", 0),
                                                h.get("timestamp", datetime.now().isoformat())
                                            )
                                except Exception as e:
                                    self.logger.warning("orderbook/price fetch failed",
                                                        token_id=tid, error=str(e))

                # Step 2.3: 检查阵容数据
                lineup_available = False
                lineup_data = {}
                if config.get("stages", {}).get("pre_10h", {}).get("lineup_check_enabled", True):
                    ext_match = self._get_external_match(pm_event_id)
                    if ext_match:
                        try:
                            detail = self.tachio.get_match(ext_match["match_id"])
                            lineup = detail.get("lineup", detail.get("roster", {}))
                            if lineup:
                                lineup_available = True
                                lineup_data = {
                                    "home_pick_quality": lineup.get("home_pick_quality", 0.5),
                                    "away_pick_quality": lineup.get("away_pick_quality", 0.5),
                                }
                        except Exception as e:
                            self.logger.warning("lineup fetch failed",
                                                match_id=ext_match.get("match_id"),
                                                error=str(e))

                # Step 2.4-2.5: 组装市场数据 + 特征 + 预测
                if ensemble_model:
                    market_data = self._get_market_data(pm_event_id)
                    ext_match = self._get_external_match(pm_event_id)
                    if ext_match:
                        match_data = {
                            "team_home": ext_match.get("team_home", ""),
                            "team_away": ext_match.get("team_away", ""),
                            "home_history": [],
                            "away_history": [],
                            "h2h_results": [],
                            "league": ext_match.get("league", ""),
                            "rest_days_home": self._calc_rest_days(
                                ext_match.get("team_home", ""), ext_match.get("start_time", "")),
                            "rest_days_away": self._calc_rest_days(
                                ext_match.get("team_away", ""), ext_match.get("start_time", "")),
                            "format": ext_match.get("format", "bo3"),
                            "lineup": lineup_data,
                        }

                        feats = self.features.compute_pre_10h(match_data, market_data)
                        fv = feats["feature_vector"]
                        fv = self._fill_neutral(fv, "v2")

                        self.db.write_feature(
                            match_id=ext_match.get("match_id", ""),
                            game=ext_match.get("game", ""),
                            team_home=match_data["team_home"],
                            team_away=match_data["team_away"],
                            feature_vector=fv,
                            stage="pre_10h",
                            feature_version="v2",
                            source_data_snapshot={"match": match_data, "market": market_data},
                        )

                        vec = self._vectorize(fv, "v2")
                        model_pred = ensemble_model.predict(vec)
                        result = self.signal_gen.generate_prediction(
                            match_id=ext_match.get("match_id", ""),
                            game=ext_match.get("game", ""),
                            stage="pre_10h",
                            team_home=match_data["team_home"],
                            team_away=match_data["team_away"],
                            model_pred=model_pred,
                            market_data=market_data,
                        )
                        self.db.insert_prediction(to_dict(result))
                        stats["updated"] += 1

                # Step 2.6: 检查取消/推迟
                ext_match = self._get_external_match(pm_event_id)
                if ext_match:
                    ext_status = ext_match.get("status", "").lower()
                    if ext_status in ("cancelled", "canceled"):
                        self.state_machine.set_status(pm_event_id, MatchStatus.CANCELLED)
                        self._persist_state(pm_event_id, MatchStatus.CANCELLED)
                        stats["cancelled"] += 1
                        self.logger.info("match cancelled", event_id=pm_event_id)
                    elif ext_status in ("postponed", "delayed"):
                        self.state_machine.set_status(pm_event_id, MatchStatus.POSTPONED)
                        self._persist_state(pm_event_id, MatchStatus.POSTPONED)
                        self.logger.info("match postponed", event_id=pm_event_id)

            except Exception as e:
                self.logger.error("pre_10h processing failed",
                                  event_id=ev.get("event_id"), error=str(e))

        self.logger.info("pre_10h completed",
                         near_matches=stats["near_matches"],
                         updated=stats["updated"],
                         cancelled=stats["cancelled"])

    # ──────────────────────────────────────────────
    # 阶段3：比赛期间（live）
    # ──────────────────────────────────────────────

    def run_live(self):
        """比赛进行中持续读取实时表现和价格，更新盘中预测结果。"""
        self.logger.info("=== 阶段3: live ===")
        stats = {"live_matches": 0, "predicted": 0, "finished": 0}

        # 加载 live 模型
        live_model = self._load_stage_model("live")
        if live_model is None:
            self.logger.warning("live model not loaded, using market price only")

        # 获取处于 PRE_10H 或 LIVE 状态的事件
        pre_10h_events = self.db.get_events_by_status("pre_10h")
        live_events = self.db.get_events_by_status("live")
        all_active = pre_10h_events + live_events

        if not all_active:
            self.logger.info("no active matches in live stage")
            return

        # 组装活跃比赛的映射信息和外部比赛
        active_mappings = []
        for ev in all_active:
            mapping = self.db.get_mapping_by_pm_event(ev["event_id"])
            if mapping and mapping["confidence"] >= 0.65:
                ext_match = self.db.get_match(mapping["external_match_id"])
                if ext_match:
                    active_mappings.append({
                        "pm_event": ev,
                        "mapping": mapping,
                        "ext_match": ext_match,
                    })

        stats["live_matches"] = len(active_mappings)
        self.logger.info("active matches", count=len(active_mappings))

        for am in active_mappings:
            try:
                pm_event = am["pm_event"]
                ext_match = am["ext_match"]
                pm_event_id = pm_event["event_id"]
                ext_match_id = ext_match["match_id"]

                # 从 Tachio 获取实时数据
                try:
                    live_data = self.tachio.get_live(ext_match.get("game", ""))
                    live_match = None
                    for ld in live_data:
                        if ld.get("id") == ext_match_id or ld.get("match_id") == ext_match_id:
                            live_match = ld
                            break
                    if live_match:
                        cleaned = self.cleaner.clean_match(live_match, "tachio")
                        cleaned["status"] = "live"
                        self.db.insert_match(cleaned)

                        # 进入 LIVE 状态（如果之前是 PRE_10H）
                        current_status = self.state_machine.get_status(pm_event_id)
                        if current_status == MatchStatus.PRE_10H:
                            self.state_machine.set_status(pm_event_id, MatchStatus.LIVE)
                            self._persist_state(pm_event_id, MatchStatus.LIVE)
                            self.logger.info("match went live", event_id=pm_event_id)
                except Exception as e:
                    self.logger.warning("live data fetch failed",
                                        match_id=ext_match_id, error=str(e))
                    live_match = None

                # 获取市场数据
                market_data = self._get_market_data(pm_event_id)

                # 计算实时特征 + 预测
                if live_match:
                    match_data = {
                        "team_home": ext_match.get("team_home", ""),
                        "team_away": ext_match.get("team_away", ""),
                        "home_history": [],
                        "away_history": [],
                        "h2h_results": [],
                        "league": ext_match.get("league", ""),
                        "rest_days_home": self._calc_rest_days(
                            ext_match.get("team_home", ""), ext_match.get("start_time", "")),
                        "rest_days_away": self._calc_rest_days(
                            ext_match.get("team_away", ""), ext_match.get("start_time", "")),
                        "format": ext_match.get("format", "bo3"),
                        "lineup": {},
                        "match": {
                            "score_home": cleaned.get("score_home", 0),
                            "score_away": cleaned.get("score_away", 0),
                            "format": ext_match.get("format", "bo3"),
                        },
                        "events": live_match.get("events", []),
                    }

                    feats = self.features.compute_live(match_data, market_data)
                    fv = feats["feature_vector"]
                    fv = self._fill_neutral(fv, "v3")

                    self.db.write_feature(
                        match_id=ext_match_id,
                        game=ext_match.get("game", ""),
                        team_home=match_data["team_home"],
                        team_away=match_data["team_away"],
                        feature_vector=fv,
                        stage="live",
                        feature_version="v3",
                        source_data_snapshot={"match": match_data, "market": market_data},
                    )

                    if live_model:
                        vec = self._vectorize(fv, "v3")
                        model_pred = live_model.predict(vec)
                        result = self.signal_gen.generate_prediction(
                            match_id=ext_match_id,
                            game=ext_match.get("game", ""),
                            stage="live",
                            team_home=match_data["team_home"],
                            team_away=match_data["team_away"],
                            model_pred=model_pred,
                            market_data=market_data,
                        )
                        self.db.insert_prediction(to_dict(result))
                        stats["predicted"] += 1

                # 检查比赛结束
                ext_status = ext_match.get("status", "").lower()
                is_closed = market_data.get("market", {}).get("is_closed", False)
                if ext_status in ("finished", "completed", "resolved") or is_closed:
                    self.state_machine.set_status(pm_event_id, MatchStatus.FINISHED)
                    self._persist_state(pm_event_id, MatchStatus.FINISHED)
                    stats["finished"] += 1
                    self.logger.info("match finished", event_id=pm_event_id)

            except Exception as e:
                self.logger.error("live processing failed",
                                  event_id=am.get("pm_event", {}).get("event_id"),
                                  error=str(e))

        self.logger.info("live stage completed",
                         live_matches=stats["live_matches"],
                         predicted=stats["predicted"],
                         finished=stats["finished"])

    # ──────────────────────────────────────────────
    # 全管线
    # ──────────────────────────────────────────────

    def run_all(self):
        """按比赛生命周期依次执行赛前、临近开赛和比赛中流程，产出完整预测链路。"""
        self.logger.info("starting full pipeline run")
        start = time.time()

        self.run_pre_match()
        self.run_pre_10h()
        self.run_live()

        elapsed = time.time() - start
        self.logger.info("full pipeline completed", elapsed_seconds=round(elapsed, 2))