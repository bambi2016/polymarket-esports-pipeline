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
        return JSONResponse({"code": 1, "msg": "stats service not initialized"}, status_code=500)
    data = _stats_service.overview()
    # 附上采集任务状态与最近记录
    data["collect_running"] = _collector.status() if _collector else None
    data["recent_collect_jobs"] = _admin_store.list_jobs(limit=8) if _admin_store else []
    data["source_distribution"] = _stats_service.source_distribution()
    data["game_match_dist"] = _stats_service.game_distribution("match_data")
    data["recent_predictions"] = _stats_service.recent_predictions(5)
    return _overview_response(data)


def _normalize_distribution(dist):
    """把 {key, value} 分布转为同时含 key/value 与 game/count 的列表，兼容前端两种读取方式"""
    out = []
    for item in dist or []:
        if isinstance(item, dict):
            key = item.get("key") or item.get("game") or item.get("status")
            out.append({
                "key": key,
                "value": item.get("value") or item.get("count") or 0,
                "game": key,
                "count": item.get("value") or item.get("count") or 0,
                "status": key,
            })
    return out


def _overview_response(data):
    """统一打包为 {code, data} 结构，并补全前端需要的派生字段"""
    counts = data.get("counts") or {}
    total = int(sum(counts.values()))
    table_counts = [{"table": k, "count": v} for k, v in counts.items()]
    game_count = len([g for g in (data.get("game_distribution") or []) if g.get("value")])
    source_count = len([s for s in (data.get("source_distribution") or []) if s.get("value")])
    payload = dict(data)
    payload["table_counts"] = table_counts
    payload["total_records"] = total
    payload["game_count"] = game_count
    payload["source_count"] = source_count
    # 统一分布的字段名，前端 .game/.count 与 .key/.value 都能读
    payload["game_distribution"] = _normalize_distribution(data.get("game_distribution"))
    payload["status_distribution"] = _normalize_distribution(data.get("status_distribution"))
    payload["source_distribution"] = _normalize_distribution(data.get("source_distribution"))
    payload["game_match_dist"] = _normalize_distribution(data.get("game_match_dist"))
    return {"code": 0, "data": payload}