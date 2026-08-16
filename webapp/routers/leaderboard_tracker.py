"""热门跟单账号追踪路由

展示 Polymarket 排行榜中筛选出的高盈利率跟单账号。
支持异步后台刷新任务，避免长时间阻塞前端。
"""

import threading
import traceback
from datetime import date, datetime
from typing import Any, Dict, Optional
from fastapi import APIRouter, Request, Query
from fastapi.responses import JSONResponse

router = APIRouter()

templates = None
stats_service = None

# ── 后台任务状态管理 ──
_refresh_lock = threading.Lock()
_refresh_task: Optional[Dict[str, Any]] = None
"""后台任务状态:
{
    "status": "running" | "done" | "error",
    "result": {...} | None,
    "error_msg": str | None,
    "started_at": "YYYY-MM-DD HH:MM:SS",
    "finished_at": "YYYY-MM-DD HH:MM:SS" | None,
}
"""


def init(_templates, _stats_service):
    global templates, stats_service
    templates = _templates
    stats_service = _stats_service


@router.get("/leaderboard-tracker", tags=["leaderboard_tracker"])
async def leaderboard_tracker_page(request: Request):
    """跟单账号追踪页面"""
    return templates.TemplateResponse(
        request=request,
        name="leaderboard_tracker.html",
        context={"active_page": "leaderboard_tracker"},
    )


@router.get("/api/leaderboard-tracker/list", tags=["leaderboard_tracker"])
async def leaderboard_tracker_list(
    data_date: str = Query(default="", description="采集日期 YYYY-MM-DD，为空则返回最新日期"),
    sort_by: str = Query(default="all_roi", description="排序字段: day_roi/week_roi/month_roi/all_roi"),
    sort_dir: str = Query(default="desc", description="排序方向: asc/desc"),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    pred_min: Optional[int] = Query(default=None, ge=0, description="总预测数最小值"),
    pred_max: Optional[int] = Query(default=None, ge=0, description="总预测数最大值"),
    pos_min: Optional[int] = Query(default=None, ge=0, description="生效持仓最小值"),
    pos_max: Optional[int] = Query(default=None, ge=0, description="生效持仓最大值"),
    min_day_roi: float = Query(default=0, ge=0, description="日ROI最小值，小数如 0.03"),
    min_week_roi: float = Query(default=0, ge=0, description="周ROI最小值"),
    min_month_roi: float = Query(default=0, ge=0, description="月ROI最小值"),
    min_all_roi: float = Query(default=0, ge=0, description="全部ROI最小值"),
    min_total_profit: Optional[float] = Query(default=None, ge=0, description="总盈利最小值"),
    join_after: str = Query(default="", description="加入时间下限，如 2026-01-01"),
    views_max: Optional[int] = Query(default=None, ge=0, description="浏览量上限"),
):
    """获取跟单账号列表"""
    try:
        data = stats_service.get_leaderboard_trackers(
            data_date=data_date,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
            pred_min=pred_min,
            pred_max=pred_max,
            pos_min=pos_min,
            pos_max=pos_max,
            min_day_roi=min_day_roi,
            min_week_roi=min_week_roi,
            min_month_roi=min_month_roi,
            min_all_roi=min_all_roi,
            min_total_profit=min_total_profit,
            join_after=join_after,
            views_max=views_max,
        )
        return {"code": 0, "data": data}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/leaderboard-tracker/dates", tags=["leaderboard_tracker"])
async def leaderboard_tracker_dates():
    """获取所有有数据的采集日期"""
    try:
        dates = stats_service.get_leaderboard_tracker_dates()
        return {"code": 0, "data": dates}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/leaderboard-tracker/refresh", tags=["leaderboard_tracker"])
async def leaderboard_tracker_refresh(
    top_n_day: int = Query(default=40, ge=1, le=500, description="日排名查询前多少个用户"),
    top_n_week: int = Query(default=100, ge=1, le=500, description="星期排名查询前多少个用户"),
    top_n_month: int = Query(default=150, ge=1, le=500, description="月排名查询前多少个用户"),
):
    """提交后台刷新任务（异步，立即返回）"""
    global _refresh_task

    # 检查是否已有任务在运行
    if _refresh_task is not None and _refresh_task.get("status") == "running":
        return JSONResponse(status_code=409, content={
            "code": 1,
            "msg": "任务正在进行中，请稍后再试",
        })

    # 初始化任务状态
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _refresh_task = {
        "status": "running",
        "result": None,
        "error_msg": None,
        "started_at": now_str,
        "finished_at": None,
    }

    # 启动后台线程
    t = threading.Thread(
        target=_run_refresh_task,
        args=(top_n_day, top_n_week, top_n_month),
        daemon=True,
    )
    t.start()

    return {"code": 0, "msg": "任务已提交，正在后台执行", "data": {"started_at": now_str}}


@router.get("/api/leaderboard-tracker/refresh-status", tags=["leaderboard_tracker"])
async def leaderboard_tracker_refresh_status():
    """查询后台刷新任务状态"""
    global _refresh_task
    if _refresh_task is None:
        return {"code": 0, "data": {"status": "idle", "result": None}}

    # 任务已完成，返回结果后清除状态
    status = _refresh_task.get("status")
    if status == "done":
        result = _refresh_task
        _refresh_task = None
        return {"code": 0, "data": result}
    elif status == "error":
        result = _refresh_task
        _refresh_task = None
        return {"code": 0, "data": result}

    return {"code": 0, "data": _refresh_task}


def _run_refresh_task(top_n_day: int, top_n_week: int, top_n_month: int):
    """后台执行刷新任务"""
    global _refresh_task
    try:
        from scripts.collect_leaderboard import run_collect
        from src.utils.database import Database

        db = Database()
        result = run_collect(
            db=db,
            top_n_day=top_n_day,
            top_n_week=top_n_week,
            top_n_month=top_n_month,
        )
        _refresh_task["status"] = "done"
        _refresh_task["result"] = result
        _refresh_task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:
        traceback.print_exc()
        _refresh_task["status"] = "error"
        _refresh_task["error_msg"] = str(e)
        _refresh_task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")