"""市场事件与订单簿的稳定领域模型。"""
from dataclasses import dataclass, field
from typing import Any
from src.domain import LegacyMapping


@dataclass
class MarketEvent(LegacyMapping):
    """市场事件；保留接口原始字段供兼容性读取。"""
    market_id: str  # 市场唯一标识
    condition_id: str = ""  # 条件合约标识
    title: str = ""  # 市场标题
    slug: str = ""  # 市场短链接
    outcomes: list[str] = field(default_factory=list)  # 结果名称
    outcome_prices: list[float] = field(default_factory=list)  # 结果价格
    active: bool = True  # 是否仍在交易
    raw_data: dict[str, Any] = field(default_factory=dict)  # API 原始数据


@dataclass
class OrderBookLevel(LegacyMapping):
    """订单簿单档价格与数量。"""
    price: float  # 价格
    size: float  # 可成交数量


@dataclass
class OrderBookSnapshot(LegacyMapping):
    """订单簿快照；用于特征计算和数据库边界转换。"""
    token_id: str  # 代币标识
    market_id: str = ""  # 市场标识
    timestamp: int = 0  # 秒级时间戳
    bids: list[OrderBookLevel] = field(default_factory=list)  # 买方档位
    asks: list[OrderBookLevel] = field(default_factory=list)  # 卖方档位
    best_bid: float = 0.0  # 买一价
    best_ask: float = 0.0  # 卖一价
    spread: float = 0.0  # 买卖价差
    midpoint: float = 0.0  # 中间价
    raw_data: dict[str, Any] = field(default_factory=dict)  # API 原始数据
