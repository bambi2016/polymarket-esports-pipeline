"""热点数据详情路由"""
import traceback
from pathlib import Path
from fastapi import APIRouter, Request, Query
from fastapi.responses import JSONResponse
from jinja2 import Template

router = APIRouter()

templates = None
stats_service = None


def init(_templates, _stats_service):
    global templates, stats_service
    templates = _templates
    stats_service = _stats_service


@router.get("/hotdata", tags=["hotdata"])
async def hotdata_page(request: Request):
    """热点数据详情页面"""
    return templates.TemplateResponse(
        request=request, name="hotdata.html", context={"active_page": "hotdata"},
    )


@router.get("/api/hotdata/events", tags=["hotdata"])
async def hot_events_api(
    game: str = Query(default="", description="游戏筛选"),
    source: str = Query(default="", description="数据源筛选"),
    limit: int = Query(default=10, ge=1, le=100),
):
    """热点事件 API"""
    try:
        events = stats_service.hot_events(game=game, source=source, limit=limit)
        return {"code": 0, "data": events}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/hotdata/markets", tags=["hotdata"])
async def hot_markets_api(
    game: str = Query(default="", description="游戏筛选"),
    source: str = Query(default="", description="数据源筛选"),
    limit: int = Query(default=20, ge=1, le=100),
):
    """热点市场 API"""
    try:
        markets = stats_service.hot_markets(game=game, source=source, limit=limit)
        return {"code": 0, "data": markets}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/hotdata/price-series", tags=["hotdata"])
async def price_series_api(
    market_id: str = Query(..., description="市场 ID"),
    limit: int = Query(default=50, ge=1, le=500),
):
    """价格曲线 API"""
    try:
        series = stats_service.price_series(market_id, limit=limit)
        return {"code": 0, "data": series}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/hotdata/orderbook", tags=["hotdata"])
async def orderbook_api(
    market_id: str = Query(..., description="市场 ID"),
    limit: int = Query(default=20, ge=1, le=100),
):
    """订单簿深度 API"""
    try:
        depth = stats_service.orderbook_depth(market_id)
        return {"code": 0, "data": depth}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/hotdata/mapping-stats", tags=["hotdata"])
async def mapping_stats_api():
    """数据源匹配统计 API"""
    try:
        stats = stats_service.mapping_stats()
        return {"code": 0, "data": stats}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})