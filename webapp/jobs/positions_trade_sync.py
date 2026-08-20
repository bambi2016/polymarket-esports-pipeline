"""持仓管理交易历史同步任务。"""

from typing import Any, Dict

from webapp.services.user_positions import sync_user_trades


def sync_positions_trade_history() -> Dict[str, Any]:
    """同步当前钱包成交历史，并重建本地聚合持仓。"""
    return sync_user_trades()
