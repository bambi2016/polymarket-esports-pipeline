"""数据清洗模块"""
import json
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence


class DataCleaner:
    """数据清洗和标准化"""

    @staticmethod
    def _extract_opponents(raw_match: Dict) -> tuple:
        """从 raw_match 中安全提取 team_home 和 team_away

        PandaScore 结构: opponents = [{type:"Team", opponent:{id,name,slug,acronym}}]
        Tachio 结构:     team_home / team_away 直接字符串
        兜底:            opponents = ["TeamA", "TeamB"] 或空列表
        """
        home = raw_match.get("team_home")
        away = raw_match.get("team_away")
        # 已填充则直接返回
        if home and away:
            return home, away

        # Tachio 结构: teams: {home: {name}, away: {name}}
        teams = raw_match.get("teams")
        if isinstance(teams, dict):
            t_home = teams.get("home")
            t_away = teams.get("away")
            if isinstance(t_home, dict):
                team_home = home or t_home.get("name", "")
            else:
                team_home = home or str(t_home or "")
            if isinstance(t_away, dict):
                team_away = away or t_away.get("name", "")
            else:
                team_away = away or str(t_away or "")
            if team_home or team_away:
                return team_home, team_away

        opponents = raw_match.get("opponents", [])
        team_home = home or ""
        team_away = away or ""

        if len(opponents) >= 1:
            item0 = opponents[0]
            if isinstance(item0, dict):
                if "opponent" in item0 and isinstance(item0["opponent"], dict):
                    team_home = team_home or item0["opponent"].get("name", "")
                else:
                    team_home = team_home or item0.get("name", "")
            else:
                team_home = team_home or str(item0)

        if len(opponents) >= 2:
            item1 = opponents[1]
            if isinstance(item1, dict):
                if "opponent" in item1 and isinstance(item1["opponent"], dict):
                    team_away = team_away or item1["opponent"].get("name", "")
                else:
                    team_away = team_away or item1.get("name", "")
            else:
                team_away = team_away or str(item1)

        return team_home, team_away

    @staticmethod
    def _extract_teams_from_raw(raw_event: Dict) -> List[str]:
        """从 raw_event 的 series/participants/teams 兜底提取队伍名

        Gamma 事件的结构可能为：
          1. raw_event["teams"] -> [{"name":"T1","ordering":"home",...}, {"name":"DRX","ordering":"away"}]
          2. raw_event["series"]["participants"] -> [{"name":"T1"}, ...]
          3. raw_event["participants"] -> [{"name":"T1"}, ...]
          4. raw_event["series"]["competitors"] -> [{"name":"T1"}, ...]
        返回纯名字列表（如 ["T1","DRX"]），按 home/away 顺序。
        """
        # 规范化：把任意结构转换为 (name, ordering) 列表
        items = []  # list of (name, ordering)

        teams = raw_event.get("teams", [])
        if isinstance(teams, list):
            for t in teams:
                name, order = DataCleaner._team_name_ordering(t)
                if name:
                    items.append((name, order))

        # 兜底：从 series.participants 提取
        if not items:
            series = raw_event.get("series", {})
            if isinstance(series, dict):
                for key in ("participants", "competitors"):
                    plist = series.get(key, [])
                    if isinstance(plist, list):
                        for p in plist:
                            name, order = DataCleaner._team_name_ordering(p)
                            if name:
                                items.append((name, order))
                    if items:
                        break

        # 兜底：raw_event.participants
        if not items:
            participants = raw_event.get("participants", [])
            if isinstance(participants, list):
                for p in participants:
                    name, order = DataCleaner._team_name_ordering(p)
                    if name:
                        items.append((name, order))

        # 按 ordering 排序：home 在前，away 在后，无 order 保持原有顺序
        def sort_key(item):
            order = item[1] or ""
            if order == "home":
                return (0, 0)
            if order == "away":
                return (0, 1)
            return (1, 0)

        items.sort(key=sort_key)
        return [name for name, _ in items]

    @staticmethod
    def _team_name_ordering(item: Any) -> tuple:
        """从单个队伍项中提取 (name, ordering)"""
        if isinstance(item, dict):
            name = ""
            if "name" in item:
                name = item.get("name", "")
            elif "team" in item and isinstance(item["team"], dict):
                name = item["team"].get("name", "")
            elif "team" in item:
                name = item.get("team", "")
            order = item.get("ordering", "") or item.get("side", "")
            return str(name), str(order).lower()
        if isinstance(item, str):
            return item, ""
        return "", ""

    @staticmethod
    def _first_non_empty(raw_data: Dict, keys: Sequence[str], default: Any = None) -> Any:
        for key in keys:
            value = raw_data.get(key)
            if value not in (None, ""):
                return value
        return default

    @staticmethod
    def _extract_event_status(raw_event: Dict) -> str:
        status = raw_event.get("status")
        if status:
            return str(status)
        if raw_event.get("closed") is True:
            return "ended"
        if raw_event.get("active") is False:
            return "inactive"
        if raw_event.get("live") is True:
            return "live"
        return "pending"

    @staticmethod
    def _extract_event_tag_ids(raw_event: Dict) -> List[Any]:
        tag_ids = raw_event.get("tag_ids")
        if isinstance(tag_ids, list) and tag_ids:
            return tag_ids

        tags = raw_event.get("tags") or []
        if not isinstance(tags, list):
            return []

        values = []
        for tag in tags:
            if isinstance(tag, dict):
                value = tag.get("slug") or tag.get("id") or tag.get("tag_id")
            else:
                value = tag
            if value not in (None, ""):
                values.append(value)
        return values

    @staticmethod
    def clean_event(raw_event: Dict) -> Dict:
        """清洗赛事数据"""
        start_time = DataCleaner._first_non_empty(
            raw_event,
            ("eventStartTime", "gameStartTime", "startTime", "startDate", "start_date", "start_time"),
        )
        end_time = DataCleaner._first_non_empty(
            raw_event,
            ("endDate", "endTime", "end_date", "end_time"),
        )

        return {
            "event_id": raw_event.get("id", raw_event.get("event_id", "")),
            "slug": raw_event.get("slug", ""),
            "title": raw_event.get("title", ""),
            "game": DataCleaner._infer_game(raw_event),
            "league": raw_event.get("market_event_tag_slug", ""),
            "start_time": start_time,
            "end_time": end_time,
            "status": DataCleaner._extract_event_status(raw_event),
            "teams": DataCleaner._extract_teams_from_raw(raw_event),
            "tag_ids": DataCleaner._extract_event_tag_ids(raw_event),
            "series_id": raw_event.get("series_id"),
            # ── Polymarket 热度与官方链接（Phase A 采集增强）──
            "volume": float(raw_event.get("volume", 0) or 0),
            "volume_24hr": float(raw_event.get("volume24hr", 0) or 0),
            "open_interest": float(raw_event.get("openInterest", 0) or 0),
            "liquidity": float(raw_event.get("liquidity", 0) or 0),
            "comment_count": int(raw_event.get("commentCount", 0) or 0),
            "live": int(bool(raw_event.get("live", False))),
            "data_updated_at": raw_event.get("updatedAt"),
            "pm_sport": DataCleaner._extract_pm_sport(raw_event),
            "pm_url": DataCleaner._build_pm_url(raw_event),
            "raw_data": raw_event,
        }

    @staticmethod
    def is_esports_event(raw_event: Dict) -> bool:
        """判断 event 是否属于电竞（tags 含 esports / league-of-legends 等）"""
        tags = raw_event.get("tags") or []
        slugs = set()
        for t in tags:
            if isinstance(t, dict):
                s = t.get("slug")
            elif isinstance(t, str):
                s = t
            else:
                continue
            if s:
                slugs.add(s)
        return bool(slugs & {"esports", "league-of-legends", "dota-2", "counter-strike"})

    @staticmethod
    def _extract_pm_sport(raw_event: Dict) -> str:
        """提取官方详情页 category 段（如 'lol'/'ufc'），用于构造 polymarket.com/zh/sports/{sport}/{slug}"""
        sport = raw_event.get("sport")
        if isinstance(sport, dict) and sport.get("sport"):
            return str(sport["sport"])
        if isinstance(sport, str) and sport:
            return sport
        # 从 game 回退
        game = DataCleaner._infer_game(raw_event)
        pm_map = {"lol": "lol", "dota2": "dota-2", "cs2": "cs-go"}
        if pm_map.get(game):
            return pm_map[game]
        # 从 slug 前缀回退（如 "lol-xxx" → "lol"）
        slug = raw_event.get("slug") or raw_event.get("ticker") or ""
        if slug and "-" in slug:
            prefix = slug.split("-")[0].lower()
            prefix_map = {"lol": "lol", "dota": "dota-2", "cs": "cs-go", "valorant": "valorant", "dota2": "dota-2"}
            if prefix in prefix_map:
                return prefix_map[prefix]
        # 从 tags 中找 sport 标签
        tags = raw_event.get("tags", [])
        if isinstance(tags, list):
            tag_slugs = [t.get("slug", "").lower() for t in tags if isinstance(t, dict)]
            tag_map = {"lol": "lol", "league-of-legends": "lol", "dota-2": "dota-2", "dota2": "dota-2",
                       "counter-strike": "cs-go", "cs2": "cs-go", "csgo": "cs-go", "valorant": "valorant"}
            for slug in tag_slugs:
                if slug in tag_map:
                    return tag_map[slug]
        return ""

    @staticmethod
    def _build_pm_url(raw_event: Dict) -> str:
        """构造 polymarket 官方事件详情链接: https://polymarket.com/zh/sports/{sport}/{slug}"""
        slug = raw_event.get("slug") or raw_event.get("ticker") or raw_event.get("id")
        if not slug:
            return ""
        sport = DataCleaner._extract_pm_sport(raw_event)
        if not sport:
            return ""
        return f"https://polymarket.com/zh/sports/{sport}/{slug}"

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
        team_home, team_away = DataCleaner._extract_opponents(raw_match)

        # 处理联赛名
        league = raw_match.get("league", "")
        if isinstance(league, dict):
            league = league.get("name", "")

        return {
            "match_id": raw_match.get("id", raw_match.get("match_id", "")),
            "game": DataCleaner._infer_game(raw_match),
            "team_home": team_home,
            "team_away": team_away,
            "start_time": raw_match.get("start_time", raw_match.get("scheduled_at")),
            "status": raw_match.get("status", "upcoming"),
            "score_home": raw_match.get("score_home", 0),
            "score_away": raw_match.get("score_away", 0),
            "league": league,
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

        # 优先从 title 关键词推断
        if "dota" in title:
            return "dota2"
        elif "league of legends" in title or " lol" in title or title.startswith("lol"):
            return "lol"
        elif "counter-strike" in title or "csgo" in title or "cs2" in title:
            return "cs2"
        elif "dota 2" in title or "dota2" in title:
            return "dota2"

        # 从 videogame 字段推断（PandaScore 结构）
        videogame = raw_data.get("videogame", {})
        if isinstance(videogame, dict):
            vg_slug = str(videogame.get("slug", "")).lower()
            if vg_slug == "cs-2" or vg_slug == "csgo":
                return "cs2"
            elif vg_slug == "league-of-legends" or vg_slug == "lol":
                return "lol"
            elif vg_slug == "dota-2" or vg_slug == "dota2":
                return "dota2"

        # 从 videogame_title 字段推断（PandaScore 备选）
        vg_title = str(raw_data.get("videogame_title", "")).lower()
        if vg_title == "cs-2" or vg_title == "csgo":
            return "cs2"
        elif vg_title == "league-of-legends" or vg_title == "lol":
            return "lol"
        elif vg_title == "dota-2" or vg_title == "dota2":
            return "dota2"

        # 从 tag 推断
        if "dota" in tag_str:
            return "dota2"
        elif "lol" in tag_str:
            return "lol"
        elif "cs2" in tag_str or "csgo" in tag_str:
            return "cs2"

        return game or "unknown"
