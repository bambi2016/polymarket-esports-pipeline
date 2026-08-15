"""Polymarket Gamma API 采集器 - 发现电竞赛事和市场"""
import requests
from typing import Any, Dict, List, Optional
from .base import BaseCollector
from ..utils.logger import logger
from ..utils.config import config


class PolymarketGammaCollector(BaseCollector):
    """Gamma API 采集器: 发现电竞赛事、获取市场详情"""

    def __init__(self):
        super().__init__(
            name="polymarket_gamma",
            rate_limit=4000,
            rate_period=10.0
        )
        self.base_url = config["apis"]["py"]["base_url"]

    def _get(self, endpoint: str, params: Dict = None) -> Dict:
        """GET 请求封装"""
        url = f"{self.base_url}{endpoint}"
        resp = self._rate_limited_request(
            requests.get, url, params=params, timeout=15
        )
        resp.raise_for_status()
        return resp.json()

    def get_sports(self) -> List[Dict]:
        """获取所有体育分类和 tag_id"""
        return self._get("/sports")

    def get_esports_tags(self) -> List[int]:
        """获取电竞赛事相关的 tag_id"""
        sports = self.get_sports()
        esports_tags = []
        for sport in sports:
            if "esport" in sport.get("name", "").lower():
                esports_tags.append(sport.get("tag_id"))
        return esports_tags

    def get_events(self, tag_id: int = None, active: bool = True,
                   closed: bool = False, limit: int = 100) -> List[Dict]:
        """获取赛事列表"""
        params = {"limit": limit, "closed": "false" if not closed else "true"}
        if tag_id:
            params["tag_id"] = tag_id
        if active:
            params["active"] = "true"
        return self._get("/events", params)

    def get_events_by_game(self, game: str, limit: int = 100) -> List[Dict]:
        """按游戏名称获取赛事"""
        game_tag_map = {
            "lol": "league-of-legends",
            "dota2": "dota-2",
            "cs2": "counter-strike",
            "valorant": "valorant",
        }
        esports_tag = game_tag_map.get(game)
        if not esports_tag:
            return []

        # 先获取所有活跃赛事，再按 title 过滤
        events = self.get_events(active=True, limit=limit)
        game_events = []
        for ev in events:
            title = ev.get("title", "").lower()
            if esports_tag in title:
                game_events.append(ev)
        return game_events

    def get_markets(self, slug: str = None, event_id: str = None,
                    limit: int = 50) -> List[Dict]:
        """获取市场详情"""
        params = {"limit": limit}
        if slug:
            params["slug"] = slug
        if event_id:
            params["event_id"] = event_id
        return self._get("/markets", params)

    def get_market_by_id(self, market_id: str) -> Dict:
        """按 ID 获取市场"""
        return self._get(f"/markets/{market_id}")

    def get_tags(self) -> List[Dict]:
        """获取所有标签"""
        return self._get("/tags")

    def collect(self, game: str = None) -> List[Dict]:
        """采集主入口：获取所有活跃电竞赛事"""
        self.logger.info("collecting polymarket events", game=game)

        if game:
            events = self.get_events_by_game(game)
        else:
            esports_tags = self.get_esports_tags()
            events = []
            for tag_id in esports_tags:
                events.extend(self.get_events(tag_id=tag_id, active=True))
            # 去重
            seen = set()
            unique_events = []
            for ev in events:
                eid = ev.get("id")
                if eid not in seen:
                    seen.add(eid)
                    unique_events.append(ev)
            events = unique_events

        self.logger.info("found polymarket events", count=len(events))
        return events