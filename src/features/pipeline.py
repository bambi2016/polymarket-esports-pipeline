"""特征处理管线"""
import json
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional
from .team_stats import TeamStatsFeatures
from .market_features import MarketFeatures
from .live_features import LiveFeatures


class FeaturePipeline:
    """特征处理管线 - 编排所有特征计算"""

    def __init__(self):
        self.team_stats = TeamStatsFeatures()
        self.market_features = MarketFeatures()
        self.live_features = LiveFeatures()

    def compute_pre_match(self, match_data: Dict[str, Any]) -> Dict[str, Any]:
        """整理赛前已知的队伍表现和比赛背景，形成首次预测所需的特征记录。"""
        features = {}

        # A类: 队伍历史表现
        team_feats = self.team_stats.compute(match_data)
        features.update(team_feats)

        # B类: 自交锋特征已包含在 team_stats 中

        # D类: 比赛上下文
        features["league_weight"] = self._league_weight(match_data.get("league", ""))
        features["rest_days_home"] = match_data.get("rest_days_home", 7)
        features["rest_days_away"] = match_data.get("rest_days_away", 7)
        features["format_bo"] = 3 if match_data.get("format") == "bo3" else 5

        return {
            "feature_vector": features,
            "feature_version": "v1",
            "stage": "pre_match",
        }

    def compute_pre_10h(self, match_data: Dict[str, Any],
                        market_data: Dict[str, Any]) -> Dict[str, Any]:
        """在赛前基础上加入阵容与市场信息，为临近开赛的预测更新提供特征。"""
        features = self.compute_pre_match(match_data)["feature_vector"]

        # E类: 选人/选图特征
        lineup = match_data.get("lineup", {})
        if lineup:
            features["lineup_available"] = 1.0
            features["home_pick_quality"] = lineup.get("home_pick_quality", 0.5)
            features["away_pick_quality"] = lineup.get("away_pick_quality", 0.5)
        else:
            features["lineup_available"] = 0.0
            features["home_pick_quality"] = 0.5
            features["away_pick_quality"] = 0.5

        # F类: 市场特征
        market_feats = self.market_features.compute(market_data)
        features.update(market_feats)

        return {
            "feature_vector": features,
            "feature_version": "v2",
            "stage": "pre_10h",
        }

    def compute_live(self, match_data: Dict[str, Any],
                     market_data: Dict[str, Any]) -> Dict[str, Any]:
        """把比赛进行中的实时表现叠加到赛前与市场特征上，支持盘中预测更新。"""
        features = self.compute_pre_10h(match_data, market_data)["feature_vector"]

        # G类: 实时比赛特征
        live_feats = self.live_features.compute(match_data)
        features.update(live_feats)

        return {
            "feature_vector": features,
            "feature_version": "v3",
            "stage": "live",
        }

    def _league_weight(self, league: str) -> float:
        """联赛级别权重"""
        league_lower = league.lower() if league else ""
        major_keywords = ["major", "worlds", "international", "champions league"]
        tier1_keywords = ["premier", "league", "tour", "series", "cup", "pro"]
        tier2_keywords = ["regional", "qualifier", "challenge", "open"]

        for kw in major_keywords:
            if kw in league_lower:
                return 1.0
        for kw in tier1_keywords:
            if kw in league_lower:
                return 0.8
        for kw in tier2_keywords:
            if kw in league_lower:
                return 0.6
        return 0.5