"""Polymarket CLOB API 采集器 - 获取订单簿和价格"""
import requests
from typing import Any, Dict, List, Optional
from .base import BaseCollector
from ..utils.config import config


class PolymarketCLOBCollector(BaseCollector):
    """CLOB API 采集器: 获取订单簿深度、实时价格"""

    def __init__(self):
        super().__init__(
            name="polymarket_clob",
            rate_limit=15000,
            rate_period=10.0
        )
        self.base_url = config["apis"]["py"]["clob_base_url"]

    def _get(self, endpoint: str, params: Dict = None) -> Dict:
        url = f"{self.base_url}{endpoint}"
        resp = self._rate_limited_request(
            requests.get, url, params=params, timeout=10
        )
        resp.raise_for_status()
        return resp.json()

    def get_book(self, token_id: str) -> Dict:
        """获取订单簿"""
        return self._get("/book", {"token_id": token_id})

    def get_price(self, token_id: str, side: str = "BUY") -> Dict:
        """获取价格"""
        return self._get("/price", {"token_id": token_id, "side": side})

    def get_midpoint(self, token_id: str) -> Dict:
        """获取中间价"""
        return self._get("/midpoint", {"token_id": token_id})

    def get_prices_history(self, token_id: str, interval: str = "1h",
                           start_ts: int = None, end_ts: int = None) -> Dict:
        """获取价格历史"""
        params = {"token_id": token_id, "interval": interval}
        if start_ts:
            params["start_ts"] = start_ts
        if end_ts:
            params["end_ts"] = end_ts
        return self._get("/prices-history", params)

    def collect_book_snapshot(self, token_id: str, market_id: str) -> Dict:
        """采集订单簿快照（结构化输出）"""
        try:
            book = self.get_book(token_id)
            bids = book.get("bids", [])
            asks = book.get("asks", [])

            best_bid = float(bids[0]["price"]) if bids else 0.0
            best_ask = float(asks[0]["price"]) if asks else 0.0
            midpoint = (best_bid + best_ask) / 2 if best_bid and best_ask else 0.0
            spread = best_ask - best_bid if best_bid and best_ask else 0.0

            return {
                "token_id": token_id,
                "market_id": market_id,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "midpoint": midpoint,
                "spread": spread,
                "bids": [{"price": float(b["price"]), "size": float(b["size"])}
                         for b in bids[:20]],
                "asks": [{"price": float(a["price"]), "size": float(a["size"])}
                         for a in asks[:20]],
                "tick_size": book.get("tick_size"),
                "min_order_size": book.get("min_order_size"),
            }
        except Exception as e:
            self.logger.error("book snapshot failed", token_id=token_id, error=str(e))
            raise

    def collect(self, token_ids: List[str], market_id: str) -> List[Dict]:
        """采集多个 token 的订单簿"""
        snapshots = []
        for token_id in token_ids:
            try:
                snapshot = self.collect_book_snapshot(token_id, market_id)
                snapshots.append(snapshot)
            except Exception as e:
                self.logger.error("collect book failed", token_id=token_id, error=str(e))
        return snapshots