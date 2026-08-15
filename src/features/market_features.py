"""市场特征计算"""
from typing import Any, Dict, List, Optional
import numpy as np
from .base import BaseFeatureEngine


class MarketFeatures(BaseFeatureEngine):
    """Polymarket 市场特征 (F类)"""

    def __init__(self):
        super().__init__(name="market_features")

    def compute(self, data: Dict[str, Any]) -> Dict[str, float]:
        """计算市场特征"""
        market = data.get("market", {})
        orderbook = data.get("orderbook", {})
        price_history = data.get("price_history", [])  # 价格时间序列
        trades = data.get("trades", [])

        features = {}

        # 当前价格
        outcome_prices = market.get("outcome_prices", [])
        features["price_home"] = float(outcome_prices[0]) if len(outcome_prices) > 0 else 0.5
        features["price_away"] = float(outcome_prices[1]) if len(outcome_prices) > 1 else 0.5

        # 订单簿特征
        features["orderbook_best_bid"] = orderbook.get("best_bid", 0.0)
        features["orderbook_best_ask"] = orderbook.get("best_ask", 0.0)
        features["orderbook_spread"] = orderbook.get("spread", 0.0)
        features["orderbook_midpoint"] = orderbook.get("midpoint", 0.0)

        # 价格趋势
        if price_history:
            prices = [p.get("price", 0.5) for p in price_history]
            for window in [1, 3, 6, 24]:
                if len(prices) >= window:
                    change = (prices[-1] - prices[-window]) / prices[-window]
                    features[f"price_change_{window}h"] = change
                else:
                    features[f"price_change_{window}h"] = 0.0

            # 价格波动率
            features["price_volatility"] = float(np.std(prices[-24:])) if len(prices) >= 24 else 0.0
        else:
            for window in [1, 3, 6, 24]:
                features[f"price_change_{window}h"] = 0.0
            features["price_volatility"] = 0.0

        # 交易量
        vol = market.get("volume", 0)
        vol_24h = market.get("volume_24hr", 0)
        features["volume"] = vol
        features["volume_24h"] = vol_24h

        # 交易特征
        if trades:
            buy_vol = sum(t.get("size", 0) for t in trades if t.get("side") == "BUY")
            sell_vol = sum(t.get("size", 0) for t in trades if t.get("side") == "SELL")
            features["buy_sell_ratio"] = self._safe_div(buy_vol, sell_vol, 1.0)
            features["total_trade_volume_1h"] = buy_vol + sell_vol

            # 大额交易
            whale_trades = [t for t in trades if t.get("size", 0) >= 1000]
            features["whale_trade_count"] = len(whale_trades)
        else:
            features["buy_sell_ratio"] = 1.0
            features["total_trade_volume_1h"] = 0.0
            features["whale_trade_count"] = 0

        return features