"""信号生成器 - 比较模型预测与市场赔率，生成交易信号"""
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional
from ..utils.logger import logger


class SignalGenerator:
    """信号生成器 - 模型预测 vs 市场赔率对比"""

    def __init__(self, value_bet_threshold: float = 0.05,
                 whale_trade_threshold: float = 1000.0,
                 alert_price_change_pct: float = 0.10):
        self.value_bet_threshold = value_bet_threshold
        self.whale_trade_threshold = whale_trade_threshold
        self.alert_price_change_pct = alert_price_change_pct
        self.logger = logger.bind(component="signal_generator")

    def compare(self, model_pred: Dict, market_price: float) -> Dict:
        """比较模型预测与市场赔率"""
        model_prob = model_pred["probability"]
        model_confidence = model_pred["confidence"]

        # 模型预测 vs 市场赔率的差异
        delta = model_prob - market_price
        delta_pct = delta / market_price if market_price > 0 else 0

        # 信号类型判断
        if abs(delta_pct) >= self.value_bet_threshold and model_confidence > 0.3:
            if delta > 0:
                signal_type = "value_bet"
                signal_strength = min(abs(delta_pct) * 2, 1.0)
            else:
                signal_type = "overvalued"
                signal_strength = min(abs(delta_pct) * 2, 1.0)
        else:
            signal_type = "neutral"
            signal_strength = 0.0

        return {
            "model_probability": model_prob,
            "market_price": market_price,
            "delta": delta,
            "delta_pct": delta_pct,
            "signal_type": signal_type,
            "signal_strength": signal_strength,
            "model_confidence": model_confidence,
        }

    def generate_prediction(self, match_id: str, game: str, stage: str,
                            team_home: str, team_away: str,
                            model_pred: Dict, market_data: Dict) -> Dict:
        """生成完整的预测记录"""
        market_price_home = market_data.get("price_home", 0.5)
        market_price_away = market_data.get("price_away", 0.5)
        model_prob_home = model_pred["probability"]

        # 对比
        comparison = self.compare(model_pred, market_price_home)

        # 预测胜者
        pred_winner = team_home if model_prob_home >= 0.5 else team_away
        pred_prob_home = model_prob_home
        pred_prob_away = 1 - model_prob_home

        return {
            "prediction_id": str(uuid.uuid4()),
            "match_id": match_id,
            "game": game,
            "stage": stage,
            "team_home": team_home,
            "team_away": team_away,
            "pred_winner": pred_winner,
            "pred_confidence": model_pred["confidence"],
            "pred_prob_home": pred_prob_home,
            "pred_prob_away": pred_prob_away,
            "polymarket_price_home": market_price_home,
            "polymarket_price_away": market_price_away,
            "signal_type": comparison["signal_type"],
            "signal_strength": comparison["signal_strength"],
            "model_version": stage,
            "created_at": datetime.now().isoformat(),
        }