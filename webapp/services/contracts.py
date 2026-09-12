"""管理后台的稳定业务结果模型。"""
from dataclasses import dataclass, field
from typing import Any
from src.domain import LegacyMapping


@dataclass
class PositionSnapshot(LegacyMapping):
    """钱包当前持仓快照；原始仓位行保留第三方字段。"""
    positions: list[dict[str, Any]]  # Data API 原始持仓
    positions_value_usdc: float  # 持仓总市值
    trades_count: int  # 交易计数
    positions_limited: bool  # 是否达到接口条数上限


@dataclass
class PnlPoint(LegacyMapping):
    """账号盈亏曲线中的标准时间点。"""
    t: int  # 秒级时间戳
    p: float  # 累计盈亏金额


@dataclass
class LeaderboardPage(LegacyMapping):
    """排行榜查询分页；行内动态指标保留数据库投影。"""
    items: list[dict[str, Any]] = field()  # 排行榜记录，显式覆盖 Mapping.items
    total: int  # 满足筛选的总数
    data_date: str  # 数据日期
    updated_at: str  # 最近更新时间


@dataclass
class TaskConfig(LegacyMapping):
    """任务调度持久化配置。"""
    task_id: str  # 注册任务标识
    cron_expr: str  # 五段 cron 表达式
    enabled: bool  # 是否启用
    updated_at: str = ""  # 配置更新时间


@dataclass
class OrderPreview(LegacyMapping):
    """通过交易校验后的订单估算，供展示及签名提交共用。"""
    token_id: str  # 合约代币标识
    side: str  # 买卖方向
    order_kind: str  # 限价或市价
    order_type: str  # 交易所执行类型
    amount_usdc: float | None  # 投入或预计回收金额
    price: float | None  # 限价
    size: float | None  # 交易份额
    estimated_price: float | None  # 预计成交均价
    max_price: float | None  # 买入最高价
    min_price: float | None  # 卖出最低价
    best_bid: float | None  # 买一价
    best_ask: float | None  # 卖一价
    tick_size: float  # 价格步长
    min_order_size: float  # 最小下单份额
    neg_risk: bool  # 负风险合约标识
    warnings: list[str]  # 展示警告
    valid: bool  # 是否通过校验
    slippage_pct: float | None = field(default=None, metadata={"omit_none": True})  # 市价滑点百分比


@dataclass
class OrderSubmission(LegacyMapping):
    """订单提交后的审计编号和交易所原始结果。"""
    attempt_id: int  # 本地审计编号
    local_trade: dict[str, Any]  # 数据库返回的本地成交记录
    order_id: str  # 交易所订单标识
    response: dict[str, Any]  # SDK 原始响应
    preview: OrderPreview  # 已校验订单
