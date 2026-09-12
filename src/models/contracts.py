"""预测与市场信号领域模型。"""
from dataclasses import dataclass
from src.domain import LegacyMapping


@dataclass
class ModelPrediction(LegacyMapping):
    """单模型输出的胜率与置信度。"""
    probability: float  # 主队胜率
    prediction: int  # 二分类预测标签
    confidence: float  # 置信度，取值 0 至 1


@dataclass
class IndividualPrediction(LegacyMapping):
    """集成模型中单个成员的输出。"""
    name: str  # 子模型名称
    probability: float  # 子模型主队胜率


@dataclass
class EnsemblePrediction(ModelPrediction):
    """加权集成预测及各子模型结果。"""
    individual_predictions: list[IndividualPrediction]  # 子模型预测明细


@dataclass
class MarketPrices(LegacyMapping):
    """供胜率比较使用的双边市场价格。"""
    price_home: float = 0.5  # 主队合约价格
    price_away: float = 0.5  # 客队合约价格


@dataclass
class SignalComparison(LegacyMapping):
    """模型胜率和市场价格之间的信号。"""
    model_probability: float  # 模型主队胜率
    market_price: float  # 市场主队价格
    delta: float  # 绝对价差
    delta_pct: float  # 相对价差
    signal_type: str  # 价值、过高估值或中性
    signal_strength: float  # 信号强度
    model_confidence: float  # 模型置信度


@dataclass
class PredictionRecord(LegacyMapping):
    """用于持久化和展示的赛事预测记录。"""
    prediction_id: str  # 预测唯一标识
    match_id: str  # 赛事标识
    game: str  # 游戏类别
    stage: str  # 预测阶段
    team_home: str  # 主队名称
    team_away: str  # 客队名称
    pred_winner: str  # 预测胜者
    pred_confidence: float  # 预测置信度
    pred_prob_home: float  # 主队胜率
    pred_prob_away: float  # 客队胜率
    polymarket_price_home: float  # 主队市场价格
    polymarket_price_away: float  # 客队市场价格
    signal_type: str  # 信号类别
    signal_strength: float  # 信号强度
    model_version: str  # 模型版本
    created_at: str  # ISO 格式生成时间
