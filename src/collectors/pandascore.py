"""PandaScore API 采集器 - 补充电竞数据源"""
import requests
from typing import Any, Dict, List, Optional
from .base import BaseCollector
from ..utils.external_apis import PANDASCORE_BASE_URL
from ..utils.config import config


# PandaScore 游戏 slug 映射（官方 videogame.slug 值）
PS_GAME_MAP = {
    "lol": "lol",
    "dota2": "dota-2",
    "cs2": "cs-go",
    "csgo": "cs-go",
    "valorant": "valorant",
}


class PandaScoreCollector(BaseCollector):
    """PandaScore 采集器: 补充比赛日程、历史数据、选手信息"""

    def __init__(self):
        super().__init__(
            name="pandascore",
            rate_limit=1000,
            rate_period=3600.0
        )
        self.base_url = PANDASCORE_BASE_URL
        self.api_key = config["apis"]["pandascore"]["api_key"]

    def _get(self, endpoint: str, params: Dict = None) -> List[Dict]:
        """GET 请求，使用 ?token= 认证（官方标准）"""
        url = f"{self.base_url}{endpoint}"
        get_params = dict(params or {})
        get_params["token"] = self.api_key
        resp = self._rate_limited_request(
            requests.get, url, params=get_params, timeout=15
        )
        resp.raise_for_status()
        return resp.json()

    def _video_game_param(self, game: str) -> str:
        """将内部游戏名转为 PandaScore slug"""
        return PS_GAME_MAP.get(game, game)

    def get_upcoming_matches(self, game: str, per_page: int = 50) -> List[Dict]:
        """获取即将到来的比赛"""
        return self._get(f"/{game}/matches/upcoming", {"per_page": per_page})

    def get_running_matches(self, game: str) -> List[Dict]:
        """获取进行中的比赛"""
        return self._get(f"/{game}/matches/running")

    def get_past_matches(self, game: str, per_page: int = 50, page: int = 1) -> List[Dict]:
        """获取已结束的比赛（分页，支持历史数据采集）"""
        return self._get(f"/{game}/matches/past", {
            "per_page": per_page, "page": page
        })

    def get_match_by_id(self, match_id: int) -> Dict:
        """按 ID 获取单场比赛详情（供 Phase C 按映射抓取）"""
        result = self._get(f"/matches/{match_id}")
        if isinstance(result, list) and len(result) > 0:
            return result[0]
        return result if isinstance(result, dict) else {}

    def get_teams(self, game: str) -> List[Dict]:
        """获取队伍信息"""
        return self._get(f"/{game}/teams")

    def get_series(self, game: str) -> List[Dict]:
        """获取联赛/系列赛信息"""
        return self._get(f"/{game}/series")

    def fetch_all_past_matches(self, game: str, max_pages: int = 5) -> List[Dict]:
        """拉取多页历史比赛"""
        all_matches = []
        for page in range(1, max_pages + 1):
            try:
                page_data = self.get_past_matches(game, page=page)
                if not page_data:
                    break
                all_matches.extend(page_data)
            except Exception as e:
                self.logger.warning("past page fetch failed", game=game, page=page, error=str(e))
                break
        return all_matches

    def collect(self, games: List[str] = None) -> Dict[str, List[Dict]]:
        """采集主入口"""
        if games is None:
            games = ["lol", "dota2", "csgo"]

        result = {}
        for game in games:
            self.logger.info("collecting pandascore data", game=game)
            ps_game = self._video_game_param(game)
            try:
                upcoming = self.get_upcoming_matches(ps_game)
                result[f"{game}_upcoming"] = upcoming
            except Exception as e:
                self.logger.error("upcoming fetch failed", game=game, error=str(e))
                result[f"{game}_upcoming"] = []

            try:
                running = self.get_running_matches(ps_game)
                result[f"{game}_running"] = running
            except Exception as e:
                self.logger.error("running fetch failed", game=game, error=str(e))
                result[f"{game}_running"] = []

        return result
