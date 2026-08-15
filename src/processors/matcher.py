"""赛事匹配器 - 关联 Polymarket 赛事与电竞数据源"""
import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple


class MatchMatcher:
    """多源赛事匹配器: 将 Polymarket 赛事与电竞数据源中的比赛关联"""

    def __init__(self, config: dict = None):
        self.mapping_cache = {}  # polymarket_event_id -> external info
        self._config = config or {}

    def _extract_team_name(self, raw_match: Dict, index: int) -> str:
        """从 PandaScore 包裹结构、Tachio teams 结构或平铺结构中提取队伍名

        PandaScore: opponents = [{type: "Team", opponent: {id, name, slug, acronym}}]
        Tachio:     teams = {home: {name}, away: {name}}
        兜底:       opponents = ["TeamA", "TeamB"]
        """
        # Tachio 结构: teams: {home: {name}, away: {name}}
        teams = raw_match.get("teams")
        if isinstance(teams, dict):
            side = "home" if index == 0 else "away"
            t = teams.get(side)
            if isinstance(t, dict):
                return t.get("name", "")
            return str(t or "")

        opponents = raw_match.get("opponents", [])
        if index < len(opponents):
            item = opponents[index]
            if isinstance(item, dict):
                # PandaScore 包裹结构: {opponent: {name}}
                if "opponent" in item and isinstance(item["opponent"], dict):
                    return item["opponent"].get("name", "")
                # 平铺: {name}
                return item.get("name", "")
            # 纯字符串列表
            return str(item)
        return ""

    def _normalize_name(self, name: str) -> str:
        """标准化队伍名称"""
        name = name.lower().strip()
        name = name.replace(" ", "").replace("-", "").replace("_", "")
        name = name.replace("'", "").replace("`", "")
        # 去除常见后缀
        for suffix in ["esports", "gaming", "team", "club"]:
            if name.endswith(suffix) and len(name) > len(suffix) + 2:
                name = name[:-len(suffix)]
        return name

    def _levenshtein_distance(self, s1: str, s2: str) -> float:
        """计算编辑距离"""
        if len(s1) < len(s2):
            return self._levenshtein_distance(s2, s1)
        if len(s2) == 0:
            return len(s1)
        previous_row = range(len(s2) + 1)
        for i, c1 in enumerate(s1):
            current_row = [i + 1]
            for j, c2 in enumerate(s2):
                insertions = previous_row[j + 1] + 1
                deletions = current_row[j] + 1
                substitutions = previous_row[j] + (c1 != c2)
                current_row.append(min(insertions, deletions, substitutions))
            previous_row = current_row
        return previous_row[-1] / max(len(s1), len(s2))

    def match_by_name(self, pm_teams: List[str], ext_team_home: str,
                      ext_team_away: str) -> Tuple[float, bool]:
        """按队伍名称匹配"""
        if len(pm_teams) < 2:
            return 0.0, False

        pm_team1 = self._normalize_name(pm_teams[0])
        pm_team2 = self._normalize_name(pm_teams[1])
        ext_home = self._normalize_name(ext_team_home)
        ext_away = self._normalize_name(ext_team_away)

        d1 = self._levenshtein_distance(pm_team1, ext_home)
        d2 = self._levenshtein_distance(pm_team2, ext_away)

        if d1 < 0.3 and d2 < 0.3:
            return 1.0 - (d1 + d2) / 2, True
        return 0.0, False

    def match_by_time(self, pm_start: str, ext_start: str,
                      max_diff_minutes: int = 120) -> float:
        """按时间窗口匹配（默认 ±2 小时）"""
        try:
            pm_time = datetime.fromisoformat(pm_start.replace("Z", "+00:00"))
            ext_time = datetime.fromisoformat(ext_start.replace("Z", "+00:00"))
            diff = abs((pm_time - ext_time).total_seconds()) / 60
            if diff <= max_diff_minutes:
                return 1.0 - (diff / max_diff_minutes)
            return 0.0
        except Exception:
            return 0.0

    def _normalize_league(self, league_str: str) -> str:
        """标准化联赛名"""
        return league_str.lower().strip().replace(" ", "").replace("-", "").replace("_", "")

    def _compare_league(self, pm_title: str, ext_league: str) -> bool:
        """比较联赛名是否一致（从 PM 标题中提取关键词）"""
        if not pm_title or not ext_league:
            return False
        n_league = self._normalize_league(ext_league)
        # 如果联赛名出现在 PM 标题中，视为一致
        return n_league in self._normalize_name(pm_title)

    def match(self, pm_event: Dict, ext_match: Dict) -> Tuple[float, str]:
        """综合匹配 PM 赛事和外部比赛"""
        pm_teams = pm_event.get("teams", [])
        pm_start = pm_event.get("start_time", "")
        pm_title = pm_event.get("title", "")

        ext_team_home = ext_match.get("team_home", self._extract_team_name(ext_match, 0))
        ext_team_away = ext_match.get("team_away", self._extract_team_name(ext_match, 1))
        ext_start = ext_match.get("start_time", ext_match.get("scheduled_at", ""))
        # 联赛名：PandaScore 传 league.name，Tachio 传 league 字符串
        ext_league = ""
        league_raw = ext_match.get("league")
        if isinstance(league_raw, dict):
            ext_league = league_raw.get("name", "")
        elif isinstance(league_raw, str):
            ext_league = league_raw

        if isinstance(pm_teams, str):
            try:
                pm_teams = json.loads(pm_teams)
            except json.JSONDecodeError:
                pm_teams = []

        name_score, name_match = self.match_by_name(pm_teams, ext_team_home, ext_team_away)
        time_score = self.match_by_time(pm_start, ext_start)
        league_match = self._compare_league(pm_title, ext_league)

        # 综合评分：名称匹配占主导
        if name_match:
            total_score = 0.7 * name_score + 0.3 * time_score
            method = "name+time"
            # 联赛名加分：当 name 匹配度在边缘区间时，联赛一致 +0.15
            if 0.4 <= name_score <= 0.65 and league_match:
                total_score = min(total_score + 0.15, 1.0)
                method = "name+time+league"
        elif time_score > 0.8:
            total_score = time_score * 0.8
            method = "time_only"
        else:
            total_score = 0.0
            method = "no_match"

        return total_score, method

    def batch_match(self, pm_events: List[Dict],
                    ext_matches: Dict[str, List[Dict]]) -> List[Dict]:
        """批量匹配"""
        results = []
        for pm_ev in pm_events:
            best_score = 0.0
            best_match = None
            best_method = "no_match"

            for game, matches in ext_matches.items():
                for ext_match in matches:
                    score, method = self.match(pm_ev, ext_match)
                    if score > best_score:
                        best_score = score
                        best_match = ext_match
                        best_method = method

            # 阈值 0.6 自动落库，与 config 对齐
            threshold = self._config.get("confidence_threshold", 0.65)
            if best_score > threshold:
                # 取 external_league
                ext_league = ""
                league_raw = best_match.get("league") if best_match else None
                if isinstance(league_raw, dict):
                    ext_league = league_raw.get("name", "")
                elif isinstance(league_raw, str):
                    ext_league = league_raw

                results.append({
                    "polymarket_event_id": pm_ev.get("event_id", pm_ev.get("id")),
                    "polymarket_event_title": pm_ev.get("title"),
                    "external_match_id": best_match.get("match_id", best_match.get("id")),
                    "external_source": best_match.get("source", "unknown"),
                    "external_team_home": best_match.get("team_home",
                                                         self._extract_team_name(best_match, 0)),
                    "external_team_away": best_match.get("team_away",
                                                         self._extract_team_name(best_match, 1)),
                    "external_league": ext_league,
                    "confidence": best_score,
                    "mapping_method": best_method,
                })

        return results