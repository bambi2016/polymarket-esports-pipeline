"""定时任务页面与 API。"""

import traceback
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter(tags=["scheduled_tasks"])

_manager = None
_templates = None


def init(manager, templates):
    global _manager, _templates
    _manager = manager
    _templates = templates


class ScheduledTaskConfigRequest(BaseModel):
    """修改任务调度配置的请求。"""
    task_id: str  # 任务标识
    cron_expr: str  # cron 表达式
    enabled: bool  # 启用开关


class ScheduledTaskGlobalRequest(BaseModel):
    enabled: bool


CRON_EXAMPLES = [
    {"label": "每 5 分钟执行一次", "cron": "*/5 * * * *"},
    {"label": "每小时执行一次", "cron": "0 * * * *"},
    {"label": "每天 09:30 执行一次", "cron": "30 9 * * *"},
    {"label": "每 30 分钟执行一次", "cron": "*/30 * * * *"},
]


@router.get("/scheduled-tasks")
async def scheduled_tasks_page(request: Request):
    return _templates.TemplateResponse(
        request=request,
        name="scheduled_tasks.html",
        context={"active_page": "scheduled_tasks"},
    )


@router.get("/api/scheduled-tasks/list")
async def list_scheduled_tasks():
    if not _manager:
        return JSONResponse({"code": 1, "msg": "定时任务管理器未初始化"}, status_code=500)
    try:
        return {
            "code": 0,
            "data": {
                "items": _manager.list_tasks(),
                "global_enabled": _manager.global_enabled,
                "cron_examples": CRON_EXAMPLES,
            },
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=500)


@router.post("/api/scheduled-tasks/run")
async def run_scheduled_task(task_id: str = Query(...)):
    if not _manager:
        return JSONResponse({"code": 1, "msg": "定时任务管理器未初始化"}, status_code=500)
    try:
        run_id = _manager.run_task_async(task_id=task_id, trigger_type="manual")
        return {"code": 0, "data": {"run_id": run_id, "status": "running"}}
    except ValueError as exc:
        status_code = 404 if "不存在" in str(exc) else 400
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=status_code)
    except RuntimeError as exc:
        return JSONResponse({"code": 1, "msg": str(exc), "status": "busy"}, status_code=409)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=500)


@router.post("/api/scheduled-tasks/config")
async def update_scheduled_task_config(req: ScheduledTaskConfigRequest):
    if not _manager:
        return JSONResponse({"code": 1, "msg": "定时任务管理器未初始化"}, status_code=500)
    try:
        config = _manager.update_task_config(
            task_id=req.task_id,
            cron_expr=req.cron_expr,
            enabled=req.enabled,
        )
        return {"code": 0, "data": config}
    except ValueError as exc:
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=400)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=500)


@router.post("/api/scheduled-tasks/global-enabled")
async def update_scheduled_tasks_global_enabled(req: ScheduledTaskGlobalRequest):
    if not _manager:
        return JSONResponse({"code": 1, "msg": "定时任务管理器未初始化"}, status_code=500)
    try:
        enabled = _manager.set_global_enabled(req.enabled)
        return {"code": 0, "data": {"enabled": enabled}}
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=500)


@router.get("/api/scheduled-tasks/history")
async def scheduled_task_history(task_id: str = Query(default=""),
                                 page: int = Query(default=1, ge=1),
                                 per_page: int = Query(default=20, ge=1, le=300),
                                 result_keyword: str = Query(default="", description="结果模糊匹配关键字")):
    if not _manager:
        return JSONResponse({"code": 1, "msg": "定时任务管理器未初始化"}, status_code=500)
    try:
        offset = (page - 1) * per_page
        items = _manager.store.list_scheduled_task_runs(
            task_id=task_id,
            limit=per_page,
            offset=offset,
            result_keyword=result_keyword.strip(),
        )
        total = _manager.store.total_scheduled_task_runs(
            task_id=task_id,
            result_keyword=result_keyword.strip(),
        )
        return {
            "code": 0,
            "data": {
                "items": items,
                "total": total,
                "page": page,
                "per_page": per_page,
            },
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse({"code": 1, "msg": str(exc)}, status_code=500)


@router.get("/api/scheduled-tasks/runs/{run_id}")
async def scheduled_task_run_detail(run_id: str):
    if not _manager:
        return JSONResponse({"code": 1, "msg": "定时任务管理器未初始化"}, status_code=500)
    row = _manager.store.get_scheduled_task_run(run_id)
    if not row:
        return JSONResponse({"code": 1, "msg": "运行记录不存在"}, status_code=404)
    return {"code": 0, "data": row}
