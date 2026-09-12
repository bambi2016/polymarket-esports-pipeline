"""Polymarket 下单接口。"""

import traceback
from typing import Any, Dict

import requests
from fastapi import APIRouter, Body
from fastapi import Query
from fastapi.responses import JSONResponse

from src.utils.external_apis import CLOB_PRICES_HISTORY_API
from webapp.services.trading import PolymarketTradingService, TradingError
from .trading_models import OrderRequestBody, OrderPreviewResponse, OrderSubmissionResponse
from src.domain import to_dict

router = APIRouter(tags=["trading"])

_service: PolymarketTradingService | None = None


def init():
    global _service
    _service = PolymarketTradingService()


@router.get("/api/trading/price-history")
async def price_history(
    market: str = Query(..., description="token id"),
    interval: str = Query(default="1h", description="1h/6h/1d/1w/max"),
    fidelity: int = Query(default=1, ge=1, description="分钟级精度"),
    start_ts: int | None = Query(default=None, ge=0),
    end_ts: int | None = Query(default=None, ge=0),
):
    """代理获取 Polymarket CLOB 价格历史。"""
    try:
        market = str(market or "").strip()
        if not market:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "market 不能为空"})
        params: Dict[str, Any] = {
            "market": market,
            "interval": interval,
            "fidelity": fidelity,
        }
        if start_ts is not None:
            params["startTs"] = start_ts
        if end_ts is not None:
            params["endTs"] = end_ts
        resp = requests.get(CLOB_PRICES_HISTORY_API, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        return {"code": 0, "data": data}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/trading/order-preview", response_model=OrderPreviewResponse)
async def order_preview(payload: OrderRequestBody = Body(...)):
    try:
        if _service is None:
            init()
        result = _service.preview_order(payload.to_domain())
        response = OrderPreviewResponse(data=result)
        return JSONResponse(content={"code": response.code, "data": to_dict(response.data)})
    except TradingError as e:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(e)})
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/trading/place-order", response_model=OrderSubmissionResponse)
def place_order(payload: OrderRequestBody = Body(...)):
    try:
        if _service is None:
            init()
        result = _service.place_order(payload.model_dump(exclude_unset=True))
        response = OrderSubmissionResponse(data=result)
        return JSONResponse(content={"code": response.code, "msg": response.msg,
                                     "data": to_dict(response.data)})
    except TradingError as e:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(e)})
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})
