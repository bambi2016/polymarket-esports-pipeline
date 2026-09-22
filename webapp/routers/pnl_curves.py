"""盈亏曲线页路由。

数据：关注账号 ∪ 跟单追踪列表的用户（leaderboard_trackers 指标 + user_pnl_cache 曲线缓存）。
曲线来源：https://user-pnl-api.polymarket.com/user-pnl?user_address=...&interval=all&fidelity=1d
自动刷新：查询时若用户缓存上次更新时间距当前超过 24 小时，后台线程触发批量更新。
"""

import json
import threading
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from src.utils.database import Database
from webapp.services import user_pnl_curves as pnl_service

router = APIRouter(tags=["pnl_curves"])
templates = Jinja2Templates(directory="webapp/templates")

_db_lock = threading.Lock()
_db_cache: Optional[Database] = None


def _get_db() -> Database:
    global _db_cache
    with _db_lock:
        if _db_cache is None:
            _db_cache = Database()
        return _db_cache


@router.get("/pnl-curves", response_class=HTMLResponse)
def pnl_curves_page(request: Request):
    return templates.TemplateResponse(
        request,
        "pnl_curves.html",
        {"active_page": "pnl_curves"},
    )


@router.get("/api/pnl-curves/list")
def pnl_curves_list(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    sort_by: str = Query(default="all_roi", description="all_roi/position_value/total_pnl/total_volume/max_win/total_predictions/profile_views/user_name"),
    sort_dir: str = Query(default="desc"),
    keyword: str = Query(default="", description="用户名或钱包关键词"),
    min_all_roi: float = Query(default=None),
    max_all_roi: float = Query(default=None),
    min_position_value: float = Query(default=None),
    max_position_value: float = Query(default=None),
    min_total_pnl: float = Query(default=None),
    max_total_pnl: float = Query(default=None),
    min_total_volume: float = Query(default=None),
    max_total_volume: float = Query(default=None),
    min_max_win: float = Query(default=None),
    max_max_win: float = Query(default=None),
    min_total_predictions: float = Query(default=None),
    max_total_predictions: float = Query(default=None),
    min_profile_views: float = Query(default=None),
    max_profile_views: float = Query(default=None),
    auto_refresh: bool = Query(default=False, description="是否在有过期用户时自动触发后台批量刷新；默认 false=仅查库，只有主动点击「刷新盈亏曲线」才去 Polymarket"),
):
    db = _get_db()
    filters = {}
    for name in [
        "all_roi", "position_value", "total_pnl", "total_volume",
        "max_win", "total_predictions", "profile_views",
    ]:
        min_val = locals().get(f"min_{name}")
        max_val = locals().get(f"max_{name}")
        if min_val is not None:
            filters[f"min_{name}"] = min_val
        if max_val is not None:
            filters[f"max_{name}"] = max_val
    data = db.list_user_pnl_dashboard(
        limit=limit,
        offset=offset,
        sort_by=sort_by,
        sort_dir=sort_dir,
        keyword=keyword.strip(),
        filters=filters,
    )
    items = data["items"]
    # 计算每个用户缓存是否过期
    now = datetime.now()
    for item in items:
        item["cache_stale"] = pnl_service.is_stale(item.get("fetched_at"), now)
    # 若存在过期用户且没有任务在跑，后台触发整批刷新（24 小时规则）；auto_refresh=false 时仅查库不触发
    if auto_refresh and any(item["cache_stale"] for item in items) and not pnl_service.is_refreshing():
        pnl_service.trigger_refresh()
    return {
        "code": 0,
        "data": {
            "total": data["total"],
            "items": items,
            "refreshing": pnl_service.is_refreshing(),
            "refresh_state": pnl_service.get_refresh_state(),
        },
    }


@router.get("/api/pnl-curves/curve")
def pnl_curves_curve(
    wallet: str = Query(..., description="用户钱包地址"),
):
    db = _get_db()
    cache = db.get_user_pnl_cache(wallet)
    if cache is None:
        return {"code": 0, "data": {"wallet": wallet, "points": [], "fetched_at": "", "stale": True}}
    try:
        points = json.loads(cache.get("points_json") or "[]")
    except (TypeError, ValueError):
        points = []
    stale = pnl_service.is_stale(cache.get("fetched_at"))
    # 不自动触发批量刷新：只有用户主动点击「刷新盈亏曲线」才去 Polymarket
    return {
        "code": 0,
        "data": {
            "wallet": wallet,
            "points": points,
            "fetched_at": cache.get("fetched_at") or "",
            "latest_pnl": cache.get("latest_pnl") or 0,
            "stale": stale,
            "refreshing": pnl_service.is_refreshing(),
        },
    }


@router.post("/api/pnl-curves/refresh")
def pnl_curves_refresh(
    wallets: str = Query(default="", description="逗号分隔的钱包地址列表；为空则全量刷新"),
):
    """手动触发批量更新（已有任务在跑时返回 started=false）。wallets 指定只刷新这些用户。"""
    wallet_list = [w.strip() for w in wallets.split(",") if w.strip()] if wallets else None
    started = pnl_service.trigger_refresh(wallets=wallet_list)
    return {
        "code": 0,
        "data": {
            "started": started,
            "refreshing": pnl_service.is_refreshing(),
            "refresh_state": pnl_service.get_refresh_state(),
        },
    }


@router.post("/api/pnl-curves/sync-leaderboard")
def pnl_curves_sync_leaderboard(
    max_offset: int = Query(default=1000, ge=0, le=10000, description="月榜拉取 offset 上限"),
    day_offset: int = Query(default=500, ge=0, le=10000, description="日榜拉取 offset 上限"),
    week_offset: int = Query(default=500, ge=0, le=10000, description="周榜拉取 offset 上限"),
):
    """手动触发排行榜用户盈亏曲线同步：依次拉取月榜/日榜/周榜并更新盈亏曲线。

    与定时任务共用 sync_leaderboard_pnl；三榜用户并集去重，边拉边更新。
    执行期间会占用本服务一个后台线程（不阻塞事件循环）。
    """
    try:
        from webapp.jobs.leaderboard_pnl_sync import sync_leaderboard_pnl

        result = sync_leaderboard_pnl(
            max_offset=max_offset,
            day_offset=day_offset,
            week_offset=week_offset,
        )
        return {"code": 0, "data": result}
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={
                "code": 1,
                "msg": f"同步失败: {e}",
                "data": {"status": "error", "message": str(e)},
            },
        )


@router.get("/api/pnl-curves/refresh-status")
def pnl_curves_refresh_status():
    return {
        "code": 0,
        "data": {
            "refreshing": pnl_service.is_refreshing(),
            "refresh_state": pnl_service.get_refresh_state(),
        },
    }
