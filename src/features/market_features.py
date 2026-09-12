"""市场特征计算。"""
from typing import Any
import numpy as np
from .base import BaseFeatureEngine
from src.models.market import MarketEvent, OrderBookSnapshot


class MarketFeatures(BaseFeatureEngine):
    """Polymarket 市场特征 (F类)。"""

    def __init__(self):
        super().__init__(name="market_features")

    def compute(self, data: dict[str, Any]) -> dict[str, float]:
        """计算稳定的数值特征；输入边界同时兼容旧 JSON 字典和领域模型。"""
        market = data.get("market", {})
        orderbook = data.get("orderbook", {})
        if isinstance(market, MarketEvent):
            market = {"outcome_prices": market.outcome_prices}
        if isinstance(orderbook, OrderBookSnapshot):
            orderbook = {
                "best_bid": orderbook.best_bid, "best_ask": orderbook.best_ask,
                "spread": orderbook.spread, "midpoint": orderbook.midpoint,
            }
        market = market if isinstance(market, dict) else {}
        orderbook = orderbook if isinstance(orderbook, dict) else {}
        prices = data.get("price_history", [])
        trades = data.get("trades", [])
        outcome_prices = market.get("outcome_prices", [])
        features = {
            "price_home": float(outcome_prices[0]) if len(outcome_prices) > 0 else 0.5,
            "price_away": float(outcome_prices[1]) if len(outcome_prices) > 1 else 0.5,
            "orderbook_best_bid": float(orderbook.get("best_bid", 0.0) or 0),
            "orderbook_best_ask": float(orderbook.get("best_ask", 0.0) or 0),
            "orderbook_spread": float(orderbook.get("spread", 0.0) or 0),
            "orderbook_midpoint": float(orderbook.get("midpoint", 0.0) or 0),
        }
        values = [float(p.get("price", 0.5) or 0) for p in prices if isinstance(p, dict)]
        for window in (1, 3, 6, 24):
            features[f"price_change_{window}h"] = ((values[-1] - values[-window]) / values[-window] if len(values) >= window and values[-window] else 0.0)
        features["price_volatility"] = float(np.std(values[-24:])) if len(values) >= 24 else 0.0
        features["volume"] = float(market.get("volume", 0) or 0)
        features["volume_24h"] = float(market.get("volume_24hr", 0) or 0)
        buy = sum(float(t.get("size", 0) or 0) for t in trades if t.get("side") == "BUY")
        sell = sum(float(t.get("size", 0) or 0) for t in trades if t.get("side") == "SELL")
        features["buy_sell_ratio"] = self._safe_div(buy, sell, 1.0)
        features["total_trade_volume_1h"] = buy + sell
        features["whale_trade_count"] = float(sum(1 for t in trades if float(t.get("size", 0) or 0) >= 1000))
        return {key: float(value) for key, value in features.items()}
