"""统计仪表盘路由

页面 /dashboard + JSON API /api/stats/*
"""
from pathlib import Path
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

# 全局依赖注入（main.py 中通过 init() 注入）
_stats_service = None
_admin_store = None
_collector = None
_templates = None


def init(stats, store, collector, templates):
    global _stats_service, _admin_store, _collector, _templates
    _stats_service = stats
    _admin_store = store
    _collector = collector
    _templates = templates


@router.get("")
async def dashboard_page(request: Request):
    data = _stats_service.overview() if _stats_service else {}
    return _templates.TemplateResponse(
        request=request, name="dashboard.html", context={"overview": data, "active_page": "dashboard"}
    )


@router.get("/overview")
async def stats_overview():
    """JSON 概览数据，前端 5s 轮询"""
    if not _stats_service:
        return JSONResponse({"error": "stats service not initialized"}, status_code=500)
    data = _stats_service.overview()
    # 附上采集任务状态与最近记录
    data["collect_running"] = _collector.status() if _collector else None
    data["recent_collect_jobs"] = _admin_store.list_jobs(limit=8) if _admin_store else []
    data["source_distribution"] = _stats_service.source_distribution()
    data["game_match_dist"] = _stats_service.game_distribution("match_data")
    data["recent_predictions"] = _stats_service.recent_predictions(5)
    return data