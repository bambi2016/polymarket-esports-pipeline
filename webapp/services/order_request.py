"""交易输入的领域契约及旧字典入口适配。"""
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from src.domain import LegacyMapping

NumberInput = str | int | float | Decimal | None


@dataclass
class OrderRequest(LegacyMapping):
    """尚未通过业务校验的订单；数值字符串由交易服务统一解析。"""
    token_id: str = ""  # 合约标识
    asset: str = ""  # 旧版合约别名
    side: str = "BUY"  # 下单方向
    order_kind: str = "limit"  # 订单类别
    current_price: NumberInput = None  # 当前展示价格
    amount_usdc: NumberInput = None  # 买入金额
    size: NumberInput = None  # 卖出份额
    sell_size: NumberInput = None  # 旧版卖出份额
    price: NumberInput = None  # 限价
    slippage_pct: NumberInput = None  # 滑点百分比
    execution_type: str = "FAK"  # 市价执行方式
    confirm: bool = False  # 风险确认
    market_title: str = ""  # 市场标题
    outcome: str = ""  # 合约结果名称

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "OrderRequest":
        """在旧字典入口提取已知字段，不改变业务默认值和数值解析。"""
        from dataclasses import fields
        return cls(**{f.name: payload[f.name] for f in fields(cls) if f.name in payload})
