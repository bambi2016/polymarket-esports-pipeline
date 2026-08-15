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

    # ---- 游戏 -> tag_slug 映射（与 config 中 esports_tag 一致） ----
    GAME_TAG_SLUG_MAP = {
        "lol": "league-of-legends",
        "dota2": "dota-2",
        "cs2": "counter-strike",
        "valorant": "valorant",
    }

    # ---- 额外标题关键词过滤（二次保险，防误命中） ----
    GAME_TITLE_KEYWORDS = {
        "lol": ["league of legends", "lol", "worlds", "lck", "lec", "lpl", "msi"],
        "dota2": ["dota", "the international", "dreamleague", "esl one"],
        "cs2": ["counter-strike", "cs2", "csgo", "blast", "esl pro", "iem"],
    }

    def get_events(self, tag_id: int = None, active: bool = True,
                   closed: bool = False, limit: int = 100,
                   tag_slug: str = None, offset: int = 0) -> List[Dict]:
        """获取赛事列表

        核心改动：支持 tag_slug 服务端过滤（按分类正确筛选电竞比赛）。
        Gamma API 支持 ?tag_slug=<slug>&active=true&closed=false&limit=500&offset=0。
        """
        params = {"limit": limit, "closed": "false" if not closed else "true"}
        if tag_id:
            params["tag_id"] = tag_id
        if tag_slug:
            params["tag_slug"] = tag_slug
        if active:
            params["active"] = "true"
        if offset > 0:
            params["offset"] = offset
        return self._get("/events", params)

    def get_events_by_game(self, game: str, limit: int = 500,
                           max_pages: int = 5) -> List[Dict]:
        """按游戏名称获取赛事（使用 tag_slug 服务端过滤 + 分页）

        修复了根因：之前是"全量拉非电竞前100条 + title 子串过滤"，
        现在改为先按 tag_slug 服务端过滤，再按 title 关键词二次保险。
        """
        tag_slug = self.GAME_TAG_SLUG_MAP.get(game)
        if not tag_slug:
            return []

        title_keywords = self.GAME_TITLE_KEYWORDS.get(game, [tag_slug])

        # 分页拉取
        all_events = []
        for page in range(max_pages):
            offset = page * limit
            try:
                page_data = self.get_events(
                    active=True, tag_slug=tag_slug, limit=limit, offset=offset
                )
            except Exception as e:
                logger.warning("gamma page fetch failed", game=game,
                               page=page, error=str(e))
                break
            if not page_data or not isinstance(page_data, list):
                break
            all_events.extend(page_data)
            if len(page_data) < limit:
                break  # 已拉完

        # 二次保险：按 title 关键词过滤，排除误命中
        game_events = []
        for ev in all_events:
            title = ev.get("title", "").lower()
            # 任一关键词命中即可
            if any(kw in title for kw in title_keywords):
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
            # 无参数时按游戏列表逐个拉取（含 tag_slug 过滤）
            events = []
            for g in self.GAME_TAG_SLUG_MAP:
                events.extend(self.get_events_by_game(g))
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