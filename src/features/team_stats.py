"""队伍统计特征计算"""
from typing import Any, Dict, List, Optional
from .base import BaseFeatureEngine


class TeamStatsFeatures(BaseFeatureEngine):
    """队伍历史表现特征 (A类)"""

    def __init__(self):
        super().__init__(name="team_stats")

    def compute(self, data: Dict[str, Any]) -> Dict[str, float]:
        """计算队伍统计特征"""
        team_home = data.get("team_home", "")
        team_away = data.get("team_away", "")
        home_history = data.get("home_history", [])  # List[Dict] with "won" field
        away_history = data.get("away_history", [])
        h2h_results = data.get("h2h_results", [])  # 两队交锋历史

        features = {}

        # 近期胜率
        for window in [5, 10, 20, 50]:
            home_wins = [m.get("won", False) for m in home_history[-window:]]
            away_wins = [m.get("won", False) for m in away_history[-window:]]

            features[f"home_winrate_{window}"] = self._rolling_winrate(home_wins, window)
            features[f"away_winrate_{window}"] = self._rolling_winrate(away_wins, window)

        # 近期连胜/连败
        home_streak = self._compute_streak(home_history)
        away_streak = self._compute_streak(away_history)
        features["home_streak"] = home_streak
        features["away_streak"] = away_streak

        # 近5场趋势 (递增权重)
        home_trend = self._compute_trend(home_history[-5:])
        away_trend = self._compute_trend(away_history[-5:])
        features["home_trend"] = home_trend
        features["away_trend"] = away_trend

        # 交锋历史
        h2h_home_wins = sum(1 for r in h2h_results if r.get("winner") == "home")
        h2h_total = len(h2h_results)
        features["h2h_winrate_home"] = self._safe_div(h2h_home_wins, h2h_total)
        features["h2h_total_matches"] = h2h_total

        return features

    def _compute_streak(self, history: List[Dict]) -> int:
        """计算连胜/连败场次"""
        streak = 0
        for match in reversed(history):
            if match.get("won", False):
                streak = streak + 1 if streak >= 0 else 1
            else:
                streak = streak - 1 if streak <= 0 else -1
        return streak

    def _compute_trend(self, recent: List[Dict]) -> float:
        """计算近期趋势 (最近5场加权)"""
        if not recent:
            return 0.0
        weights = [1, 2, 3, 4, 5]
        weighted_sum = 0
        total_weight = 0
        for i, match in enumerate(recent):
            w = weights[i]
            weighted_sum += w * (1 if match.get("won", False) else 0)
            total_weight += w
        return self._safe_div(weighted_sum, total_weight)