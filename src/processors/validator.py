"""数据验证器"""
from typing import Any, Dict, List, Optional
from datetime import datetime


class DataValidator:
    """数据质量验证"""

    @staticmethod
    def validate_event(event: Dict) -> List[str]:
        """验证赛事数据完整性"""
        errors = []
        if not event.get("event_id"):
            errors.append("event_id is required")
        if not event.get("title"):
            errors.append("title is required")
        if not event.get("start_time"):
            errors.append("start_time is required")
        return errors

    @staticmethod
    def validate_market(market: Dict) -> List[str]:
        """验证市场数据完整性"""
        errors = []
        if not market.get("market_id"):
            errors.append("market_id is required")
        if not market.get("event_id"):
            errors.append("event_id is required")
        return errors

    @staticmethod
    def validate_match(match: Dict) -> List[str]:
        """验证比赛数据完整性"""
        errors = []
        if not match.get("match_id"):
            errors.append("match_id is required")
        if not match.get("team_home") or not match.get("team_away"):
            errors.append("teams are required")
        return errors