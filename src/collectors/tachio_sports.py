"""Tachio Sports API 采集器 - 免费电竞数据"""
import requests
from typing import Any, Dict, List, Optional
from .base import BaseCollector
from ..utils.config import config


class TachioSportsCollector(BaseCollector):
    """Tachio Sports 采集器: 比赛日程、实时比分、队伍信息"""

    def __init__(self):
        super().__init__(
            name="tachio_sports",
            rate_limit=300,
            rate_period=60.0
        )
        self.base_url = config["apis"]["tachio_sports"]["base_url"]
        self.api_key = config["apis"]["tachio_sports"]["api_key"]

    def _get(self, endpoint: str, params: Dict = None) -> Dict:
        url = f"{self.base_url}{endpoint}"
        headers = {"x-api-key": self.api_key}
        resp = self._rate_limited_request(
            requests.get, url, headers=headers, params=params, timeout=10
        )
        resp.raise_for_status()
        return resp.json()

    def get_schedule(self, game: str) -> List[Dict]:
        """获取比赛日程"""
        return self._get(f"/esports/schedule/{game}")

    def get_live(self, game: str) -> List[Dict]:
        """获取实时比赛"""
        return self._get(f"/esports/live/{game}")

    def get_match(self, match_id: str) -> Dict:
        """获取比赛详情"""
        return self._get(f"/esports/match/{match_id}")

    def get_teams(self, game: str) -> List[Dict]:
        """获取队伍信息"""
        return self._get(f"/esports/teams/{game}")

    def collect(self, games: List[str] = None) -> Dict[str, List[Dict]]:
        """采集所有游戏的比赛数据"""
        if games is None:
            games = ["lol", "dota2", "cs2"]

        result = {}
        for game in games:
            self.logger.info("collecting tachio data", game=game)
            try:
                schedule = self.get_schedule(game)
                result[f"{game}_schedule"] = schedule
            except Exception as e:
                self.logger.error("schedule fetch failed", game=game, error=str(e))
                result[f"{game}_schedule"] = []

            try:
                live = self.get_live(game)
                result[f"{game}_live"] = live
            except Exception as e:
                self.logger.error("live fetch failed", game=game, error=str(e))
                result[f"{game}_live"] = []

        return result