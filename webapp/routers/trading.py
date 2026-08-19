"""Polymarket 下单接口。"""

import traceback
from typing import Any, Dict

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from webapp.services.trading import PolymarketTradingService, TradingError

router = APIRouter(tags=["trading"])

_service: PolymarketTradingService | None = None


def init():
    global _service
    _service = PolymarketTradingService()


@router.post("/api/trading/order-preview")
async def order_preview(payload: Dict[str, Any] = Body(...)):
    try:
        if _service is None:
            init()
        return {"code": 0, "data": _service.preview_order(payload)}
    except TradingError as e:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(e)})
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/trading/place-order")
async def place_order(payload: Dict[str, Any] = Body(...)):
    try:
        if _service is None:
            init()
        result = await _service.place_order(payload)
        return {"code": 0, "msg": "下单请求已提交", "data": result}
    except TradingError as e:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(e)})
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})
