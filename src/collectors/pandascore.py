"""PandaScore API 采集器 - 补充电竞数据源"""
import requests
from typing import Any, Dict, List, Optional
from .base import BaseCollector
from ..utils.config import config


class PandaScoreCollector(BaseCollector):
    """PandaScore 采集器: 补充比赛日程、历史数据、选手信息"""

    def __init__(self):
        super().__init__(
            name="pandascore",
            rate_limit=1000,
            rate_period=3600.0
        )
        self.base_url = config["apis"]["pandascore"]["base_url"]
        self.api_key = config["apis"]["pandascore"]["api_key"]

    def _get(self, endpoint: str, params: Dict = None) -> List[Dict]:
        url = f"{self.base_url}{endpoint}"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        resp = self._rate_limited_request(
            requests.get, url, headers=headers, params=params, timeout=15
        )
        resp.raise_for_status()
        return resp.json()

    def get_upcoming_matches(self, game: str, per_page: int = 50) -> List[Dict]:
        """获取即将到来的比赛"""
        return self._get(f"/{game}/matches/upcoming", {"per_page": per_page})

    def get_running_matches(self, game: str) -> List[Dict]:
        """获取进行中的比赛"""
        return self._get(f"/{game}/matches/running")

    def get_past_matches(self, game: str, per_page: int = 50, page: int = 1) -> List[Dict]:
        """获取已结束的比赛"""
        return self._get(f"/{game}/matches/past", {
            "per_page": per_page, "page": page
        })

    def get_teams(self, game: str) -> List[Dict]:
        """获取队伍信息"""
        return self._get(f"/{game}/teams")

    def get_series(self, game: str) -> List[Dict]:
        """获取联赛/系列赛信息"""
        return self._get(f"/{game}/series")

    def collect(self, games: List[str] = None) -> Dict[str, List[Dict]]:
        """采集主入口"""
        if games is None:
            games = ["lol", "dota2", "csgo"]

        result = {}
        for game in games:
            self.logger.info("collecting pandascore data", game=game)
            try:
                upcoming = self.get_upcoming_matches(game)
                result[f"{game}_upcoming"] = upcoming
            except Exception as e:
                self.logger.error("upcoming fetch failed", game=game, error=str(e))
                result[f"{game}_upcoming"] = []

            try:
                running = self.get_running_matches(game)
                result[f"{game}_running"] = running
            except Exception as e:
                self.logger.error("running fetch failed", game=game, error=str(e))
                result[f"{game}_running"] = []

        return result