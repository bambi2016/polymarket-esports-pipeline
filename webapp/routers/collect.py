"""采集管理路由

页面 /collect + JSON API：
- POST /api/collect/start   触发采集
- GET  /api/collect/status  当前任务状态
- POST /api/collect/stop    中断采集
- GET  /api/collect/history 分页历史
"""
import traceback
from fastapi import APIRouter, Request, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import List, Optional

from ..jobs.collector import CollectorBusyError, VALID_GAMES

router = APIRouter(tags=["collect"])

_collector = None
_admin_store = None
_templates = None


def init(collector, store, templates):
    global _collector, _admin_store, _templates
    _collector = collector
    _admin_store = store
    _templates = templates


class CollectRequest(BaseModel):
    sources: List[str]
    games: List[str] = list(VALID_GAMES)
    dry_run: bool = False


@router.get("/collect")
async def collect_page(request: Request):
    run = _collector.status() if _collector else None
    history = _admin_store.list_jobs(limit=20) if _admin_store else []
    return _templates.TemplateResponse(
        request=request, name="collect.html",
        context={
            "running": run,
            "history": history,
            "valid_games": sorted(VALID_GAMES),
            "valid_sources": ["tachio", "pandascore", "gamma", "clob"],
            "active_page": "collect",
        },
    )


@router.post("/api/collect/start")
async def start_collect(req: CollectRequest):
    if not _collector:
        return JSONResponse({"code": 1, "msg": "collector 未初始化"}, status_code=500)
    try:
        job_id = _collector.start_job(req.sources, req.games, req.dry_run)
        return {"code": 0, "data": {"job_id": job_id, "status": "started"}}
    except CollectorBusyError as e:
        return JSONResponse({"code": 1, "msg": str(e), "status": "busy"}, status_code=409)
    except ValueError as e:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": str(e), "status": "invalid"}, status_code=400)
    except Exception:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": "内部错误", "status": "error"}, status_code=500)


@router.get("/api/collect/status")
async def collect_status():
    if not _collector:
        return JSONResponse({"code": 1, "msg": "collector 未初始化"}, status_code=500)
    run = _collector.status()
    return {"code": 0, "data": {"running": run is not None, "job": run}}


@router.post("/api/collect/stop")
async def stop_collect():
    if not _collector:
        return JSONResponse({"code": 1, "msg": "collector 未初始化"}, status_code=500)
    run = _collector.status()
    if not run:
        return {"code": 0, "data": {"stopped": False, "message": "当前无运行中的采集任务"}}
    job_id = run["job_id"]
    ok = _collector.stop_job(job_id)
    return {"code": 0, "data": {"stopped": bool(ok), "job_id": job_id}}


@router.get("/api/collect/history")
async def collect_history(page: int = Query(1, ge=1), per_page: int = Query(20, le=100)):
    if not _admin_store:
        return JSONResponse({"code": 1, "msg": "store 未初始化"}, status_code=500)
    offset = (page - 1) * per_page
    jobs = _admin_store.list_jobs(limit=per_page, offset=offset)
    total = _admin_store.total_jobs()
    status_counts = _admin_store.count_by_status()
    return {
        "code": 0,
        "data": {
            "items": jobs,
            "total": total,
            "page": page,
            "per_page": per_page,
            "status_counts": status_counts,
        },
    }