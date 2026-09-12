"""比较模型预测与市场赔率，生成交易信号。"""
import uuid
from datetime import datetime
from collections.abc import Mapping
from ..utils.logger import logger
from ..models.contracts import MarketPrices, ModelPrediction, PredictionRecord, SignalComparison


def _prediction(value: ModelPrediction | Mapping) -> ModelPrediction:
    """兼容旧版预测输入，只在入口转换。"""
    if isinstance(value, ModelPrediction):
        return value
    return ModelPrediction(value["probability"], value.get("prediction", 0), value["confidence"])


class SignalGenerator:
    """模型预测与市场赔率的信号生成器。"""

    def __init__(self, value_bet_threshold: float = 0.05,
                 whale_trade_threshold: float = 1000.0,
                 alert_price_change_pct: float = 0.10):
        self.value_bet_threshold = value_bet_threshold
        self.whale_trade_threshold = whale_trade_threshold
        self.alert_price_change_pct = alert_price_change_pct
        self.logger = logger.bind(component="signal_generator")

    def compare(self, model_pred: ModelPrediction | Mapping, market_price: float) -> SignalComparison:
        """比较胜率和市场价格，识别价值、过高估值或中性机会。"""
        model_pred = _prediction(model_pred)
        delta = model_pred.probability - market_price
        delta_pct = delta / market_price if market_price > 0 else 0
        if abs(delta_pct) >= self.value_bet_threshold and model_pred.confidence > 0.3:
            signal_type = "value_bet" if delta > 0 else "overvalued"
            signal_strength = min(abs(delta_pct) * 2, 1.0)
        else:
            signal_type = "neutral"
            signal_strength = 0.0
        return SignalComparison(model_pred.probability, market_price, delta, delta_pct,
                                signal_type, signal_strength, model_pred.confidence)

    def generate_prediction(self, match_id: str, game: str, stage: str,
                            team_home: str, team_away: str,
                            model_pred: ModelPrediction | Mapping,
                            market_data: MarketPrices | Mapping) -> PredictionRecord:
        """组装供数据库边界序列化的赛事预测记录。"""
        model_pred = _prediction(model_pred)
        if not isinstance(market_data, MarketPrices):
            market_data = MarketPrices(market_data.get("price_home", 0.5),
                                       market_data.get("price_away", 0.5))
        comparison = self.compare(model_pred, market_data.price_home)
        return PredictionRecord(
            prediction_id=str(uuid.uuid4()), match_id=match_id, game=game, stage=stage,
            team_home=team_home, team_away=team_away,
            pred_winner=team_home if model_pred.probability >= 0.5 else team_away,
            pred_confidence=model_pred.confidence, pred_prob_home=model_pred.probability,
            pred_prob_away=1 - model_pred.probability,
            polymarket_price_home=market_data.price_home,
            polymarket_price_away=market_data.price_away,
            signal_type=comparison.signal_type, signal_strength=comparison.signal_strength,
            model_version=stage, created_at=datetime.now().isoformat(),
        )
