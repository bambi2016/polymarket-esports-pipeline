"""比赛状态机 - 跟踪比赛状态变化"""
from enum import Enum
from typing import Any, Dict, Optional
from ..utils.logger import logger


class MatchStatus(Enum):
    """比赛状态枚举"""
    UNKNOWN = "unknown"
    UPCOMING = "upcoming"
    PRE_10H = "pre_10h"
    LIVE = "live"
    FINISHED = "finished"
    CANCELLED = "cancelled"
    POSTPONED = "postponed"


class MatchStateMachine:
    """比赛状态机 - 管理比赛生命周期"""

    STATUS_TRANSITIONS = {
        MatchStatus.UNKNOWN: [MatchStatus.UPCOMING],
        MatchStatus.UPCOMING: [MatchStatus.PRE_10H, MatchStatus.LIVE,
                                MatchStatus.CANCELLED, MatchStatus.POSTPONED],
        MatchStatus.PRE_10H: [MatchStatus.LIVE, MatchStatus.CANCELLED,
                               MatchStatus.POSTPONED],
        MatchStatus.LIVE: [MatchStatus.FINISHED, MatchStatus.CANCELLED],
        MatchStatus.FINISHED: [],
        MatchStatus.CANCELLED: [],
        MatchStatus.POSTPONED: [MatchStatus.UPCOMING, MatchStatus.CANCELLED],
    }

    def __init__(self):
        self._matches: Dict[str, MatchStatus] = {}
        self.logger = logger.bind(component="state_machine")

    def get_status(self, match_id: str) -> MatchStatus:
        """获取比赛当前状态"""
        return self._matches.get(match_id, MatchStatus.UNKNOWN)

    def set_status(self, match_id: str, new_status: MatchStatus) -> bool:
        """设置比赛状态（带转换验证）"""
        current = self.get_status(match_id)

        if current == new_status:
            return True

        allowed = self.STATUS_TRANSITIONS.get(current, [])
        if new_status in allowed:
            self._matches[match_id] = new_status
            self.logger.info("status transition",
                            match_id=match_id,
                            from_status=current.value,
                            to_status=new_status.value)
            return True
        else:
            self.logger.warning("invalid transition",
                              match_id=match_id,
                              from_status=current.value,
                              to_status=new_status.value)
            return False

    def should_enter_pre_10h(self, match_id: str, start_time: str,
                              hours_before: int = 10) -> bool:
        """判断是否应该进入赛前10小时阶段"""
        from datetime import datetime, timedelta
        try:
            match_start = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
            now = datetime.now(match_start.tzinfo)
            time_diff = (match_start - now).total_seconds() / 3600
            return 0 < time_diff <= hours_before
        except Exception:
            return False

    def should_enter_live(self, match_id: str, external_status: str) -> bool:
        """判断是否应该进入比赛阶段"""
        return external_status.lower() == "live"

    def should_mark_finished(self, match_id: str, external_status: str) -> bool:
        """判断是否应该标记为已结束"""
        return external_status.lower() in ("finished", "completed", "resolved")