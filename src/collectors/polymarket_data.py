"""Polymarket Data API 采集器 - 交易历史和持仓数据"""
import requests
from typing import Any, Dict, List, Optional
from .base import BaseCollector
from ..utils.config import config


class PolymarketDataCollector(BaseCollector):
    """Data API 采集器: 获取交易历史和持仓"""

    def __init__(self):
        super().__init__(
            name="polymarket_data",
            rate_limit=15000,
            rate_period=10.0
        )
        self.base_url = config["apis"]["py"]["data_base_url"]

    def _get(self, endpoint: str, params: Dict = None) -> Dict:
        url = f"{self.base_url}{endpoint}"
        resp = self._rate_limited_request(
            requests.get, url, params=params, timeout=10
        )
        resp.raise_for_status()
        return resp.json()

    def get_trades(self, market: str, limit: int = 50) -> List[Dict]:
        """获取交易历史"""
        return self._get("/trades", {"market": market, "limit": limit})

    def get_positions(self, condition_id: str) -> List[Dict]:
        """获取持仓"""
        return self._get("/positions", {"condition_id": condition_id})

    def collect(self, market_ids: List[str]) -> Dict[str, List[Dict]]:
        """采集多个市场的交易数据"""
        result = {}
        for market_id in market_ids:
            try:
                trades = self.get_trades(market=market_id)
                result[market_id] = trades
            except Exception as e:
                self.logger.error("collect trades failed", market_id=market_id, error=str(e))
                result[market_id] = []
        return result