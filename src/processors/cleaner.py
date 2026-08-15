"""数据清洗模块"""
import json
from datetime import datetime
from typing import Any, Dict, List, Optional


class DataCleaner:
    """数据清洗和标准化"""

    @staticmethod
    def clean_event(raw_event: Dict) -> Dict:
        """清洗赛事数据"""
        return {
            "event_id": raw_event.get("id", raw_event.get("event_id", "")),
            "slug": raw_event.get("slug", ""),
            "title": raw_event.get("title", ""),
            "game": DataCleaner._infer_game(raw_event),
            "league": "",
            "start_time": raw_event.get("start_date", raw_event.get("start_time")),
            "end_time": raw_event.get("end_date"),
            "status": raw_event.get("status", "pending"),
            "teams": raw_event.get("teams", []),
            "tag_ids": raw_event.get("tag_ids", []),
            "series_id": raw_event.get("series_id"),
            "raw_data": raw_event,
        }

    @staticmethod
    def clean_market(raw_market: Dict) -> Dict:
        """清洗市场数据"""
        outcome_prices = raw_market.get("outcomePrices", [])
        if isinstance(outcome_prices, str):
            try:
                outcome_prices = json.loads(outcome_prices)
            except json.JSONDecodeError:
                outcome_prices = []

        return {
            "market_id": raw_market.get("id", raw_market.get("market_id", "")),
            "event_id": raw_market.get("event_id", ""),
            "condition_id": raw_market.get("condition_id", ""),
            "clob_token_ids": raw_market.get("clobTokenIds", []),
            "question": raw_market.get("question", ""),
            "outcomes": raw_market.get("outcomes", []),
            "outcome_prices": outcome_prices,
            "volume": float(raw_market.get("volume", 0) or 0),
            "liquidity": float(raw_market.get("liquidity", 0) or 0),
            "volume_24hr": float(raw_market.get("volume24hr", 0) or 0),
            "end_date": raw_market.get("end_date"),
            "active": raw_market.get("active", True),
            "closed": raw_market.get("closed", False),
            "raw_data": raw_market,
        }

    @staticmethod
    def clean_match(raw_match: Dict, source: str) -> Dict:
        """清洗比赛数据"""
        return {
            "match_id": raw_match.get("id", raw_match.get("match_id", "")),
            "game": DataCleaner._infer_game(raw_match),
            "team_home": raw_match.get("team_home", raw_match.get("opponents", [{}])[0].get("name", "")),
            "team_away": raw_match.get("team_away", raw_match.get("opponents", [{}])[1].get("name", "")),
            "start_time": raw_match.get("start_time", raw_match.get("scheduled_at")),
            "status": raw_match.get("status", "upcoming"),
            "score_home": raw_match.get("score_home", 0),
            "score_away": raw_match.get("score_away", 0),
            "league": raw_match.get("league", {}).get("name", "") if isinstance(raw_match.get("league"), dict) else raw_match.get("league", ""),
            "format": raw_match.get("format", "bo3"),
            "current_map": raw_match.get("current_map", ""),
            "odds_home": float(raw_match.get("odds_home", 0) or 0),
            "odds_away": float(raw_match.get("odds_away", 0) or 0),
            "source": source,
            "raw_data": raw_match,
        }

    @staticmethod
    def _infer_game(raw_data: Dict) -> str:
        """推断游戏类型"""
        title = str(raw_data.get("title", "")).lower()
        game = str(raw_data.get("game", "")).lower()
        tags = raw_data.get("tag_ids", [])
        tag_str = " ".join(str(t) for t in tags)

        if "dota" in title or game == "dota2" or "dota" in tag_str:
            return "dota2"
        elif "league of legends" in title or game == "lol" or "lol" in tag_str:
            return "lol"
        elif "counter-strike" in title or game == "cs2" or "cs2" in tag_str or "csgo" in tag_str:
            return "cs2"
        return game or "unknown"