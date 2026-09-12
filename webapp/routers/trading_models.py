"""交易 HTTP 请求和响应契约。"""
from typing import Any
from pydantic import BaseModel, ConfigDict, Field
from webapp.services.order_request import OrderRequest
from webapp.services.contracts import OrderPreview, OrderSubmission

InputScalar = str | int | float | bool | None


class OrderRequestBody(BaseModel):
    """交易请求；保留数值字符串和旧字段，由业务服务校验。"""
    model_config = ConfigDict(extra="allow")
    token_id: InputScalar = Field(default="", description="合约标识")
    asset: InputScalar = Field(default="", description="旧版合约标识")
    side: InputScalar = Field(default="BUY", description="买卖方向")
    order_kind: InputScalar = Field(default="limit", description="订单类型")
    current_price: InputScalar = Field(default=None, description="当前价格")
    amount_usdc: InputScalar = Field(default=None, description="买入金额")
    size: InputScalar = Field(default=None, description="卖出份额")
    sell_size: InputScalar = Field(default=None, description="旧版卖出份额")
    price: InputScalar = Field(default=None, description="限价")
    slippage_pct: InputScalar = Field(default=None, description="滑点百分比")
    execution_type: InputScalar = Field(default="FAK", description="市价执行方式")
    confirm: InputScalar = Field(default=False, description="风险确认，保持原有真值判断")
    market_title: InputScalar = Field(default="", description="市场标题")
    outcome: InputScalar = Field(default="", description="合约结果")

    def to_domain(self) -> OrderRequest:
        """将 HTTP 字段交给领域入口，数值解析保留在业务服务中。"""
        return OrderRequest.from_mapping(self.model_dump(exclude_unset=True))


class OrderPreviewResponse(BaseModel):
    """订单预览成功响应。"""
    code: int = Field(default=0, description="业务状态码")
    data: OrderPreview = Field(description="已校验的订单预览")


class OrderSubmissionResponse(BaseModel):
    """订单提交成功响应。"""
    code: int = Field(default=0, description="业务状态码")
    msg: str = Field(default="下单请求已提交", description="展示消息")
    data: OrderSubmission = Field(description="提交结果与审计记录")
