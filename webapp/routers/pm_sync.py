"""出兵同步状态路由

用于查看 Polymarket Gamma 事件是否采集到位，
以及每个事件关联的 Tachio / PandaScore 外部比赛是否有同步。
"""
import traceback
from fastapi import APIRouter, Request, Query
from fastapi.responses import JSONResponse

router = APIRouter()

templates = None
stats_service = None


def init(_templates, _stats_service):
    global templates, stats_service
    templates = _templates
    stats_service = _stats_service


@router.get("/pm-sync", tags=["pm_sync"])
async def pm_sync_page(request: Request):
    """PM 同步状态页面"""
    return templates.TemplateResponse(
        request=request, name="pm_sync.html", context={"active_page": "pm_sync"},
    )


@router.get("/api/pm-sync/events", tags=["pm_sync"])
async def pm_events_api(
    game: str = Query(default="", description="游戏筛选"),
    sync_status: str = Query(default="", description="同步状态筛选: pending/synced/no_match/error"),
    source: str = Query(default="", description="外部源筛选: tachio/pandascore"),
    live_only: int = Query(default=0, description="仅进行中事件(1/0)"),
    sort_by: str = Query(default="start_time", description="排序字段: start_time/volume/volume_24hr/open_interest/liquidity/comment"),
    sort_dir: str = Query(default="asc", description="排序方向: asc/desc"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """PM 事件列表（含同步状态、热度、市场数、外部关联 match_id）"""
    try:
        data = stats_service.pm_events_with_sync(
            game=game, sync_status=sync_status, source=source,
            live_only=bool(live_only), sort_by=sort_by, sort_dir=sort_dir,
            limit=limit, offset=offset,
        )
        return {"code": 0, "data": data}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/pm-sync/match-detail", tags=["pm_sync"])
async def match_detail_api(
    match_id: str = Query(..., description="外部比赛 ID"),
):
    """外部比赛详情（跳转到 Tachio / PandaScore 数据详情）"""
    try:
        detail = stats_service.match_detail_by_id(match_id)
        return {"code": 0, "data": detail}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})