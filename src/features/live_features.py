"""实时比赛特征计算"""
from typing import Any, Dict, List, Optional
from .base import BaseFeatureEngine


class LiveFeatures(BaseFeatureEngine):
    """实时比赛特征 (G类)"""

    def __init__(self):
        super().__init__(name="live_features")

    def compute(self, data: Dict[str, Any]) -> Dict[str, float]:
        """计算实时比赛特征"""
        match = data.get("match", {})
        events = data.get("events", [])  # 比赛事件列表

        features = {}

        # 当前比分
        features["score_home"] = match.get("score_home", 0)
        features["score_away"] = match.get("score_away", 0)
        features["score_diff"] = features["score_home"] - features["score_away"]

        # 比赛进程
        total_maps = 3 if match.get("format") == "bo3" else 5
        maps_played = features["score_home"] + features["score_away"]
        features["maps_played"] = maps_played
        features["maps_remaining"] = total_maps - maps_played
        features["progress_pct"] = self._safe_div(maps_played, total_maps)

        # 重要事件
        first_blood = sum(1 for e in events if e.get("type") == "first_blood" and e.get("team") == "home")
        first_tower = sum(1 for e in events if e.get("type") == "first_tower" and e.get("team") == "home")
        features["first_blood_home"] = first_blood
        features["first_tower_home"] = first_tower

        # 实时经济/击杀 (Dota 2 / LoL)
        current_kills = match.get("current_kills", {})
        features["kill_diff"] = current_kills.get("home", 0) - current_kills.get("away", 0)
        features["kill_total"] = current_kills.get("home", 0) + current_kills.get("away", 0)

        # CS2 特定特征
        current_map = match.get("current_map", "")
        if current_map:
            ct_rounds = match.get("ct_rounds", 0)
            t_rounds = match.get("t_rounds", 0)
            features["ct_rounds"] = ct_rounds
            features["t_rounds"] = t_rounds
            features["round_diff"] = ct_rounds - t_rounds

        return features