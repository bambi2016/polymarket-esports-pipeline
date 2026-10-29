"""热门跟单账号追踪路由

展示 Polymarket 排行榜中筛选出的高盈利率跟单账号。
支持异步后台刷新任务，避免长时间阻塞前端。
"""

import os
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo
from urllib.parse import quote
import json

import requests
from fastapi import APIRouter, Body, Request, Query
from pydantic import BaseModel, Field
from src.utils.database import Database
from fastapi.responses import JSONResponse

from src.utils.external_apis import (
    GAMMA_MARKETS_API,
    GAMMA_MARKETS_BY_SLUG_API,
)
from webapp.settings import ADMIN_DB_PATH, POLYMARKET_WALLET_ADDRESS
from webapp.services.account_pnl import get_or_fetch_account_pnl, normalize_interval
from webapp.services.account_activity_roi import (
    DEFAULT_RECENT_TRADES_ROI_N,
    RECENT_TRADES_ROI_SETTING_KEY,
    get_recent_trades_roi_n,
    normalize_recent_trades_roi_n,
)
from webapp.services.admin_store import AdminStore

try:
    from src.utils.slug_type import classify_slug
except Exception as exc:
    classify_slug = None
    print(f"Load slug classifier failed: {exc}")

router = APIRouter()

templates = None
stats_service = None
admin_store = None

# ── 后台任务状态管理 ──
_refresh_lock = threading.Lock()
_refresh_task: Optional[Dict[str, Any]] = None
_position_refresh_lock = threading.Lock()
_position_refresh_task: Optional[Dict[str, Any]] = None
_followed_account_refresh_lock = threading.Lock()
_condition_slug_cache: Dict[str, str] = {}
_CONDITION_SLUG_CACHE_MAX = 500
_followed_account_refresh_wallets = set()
_followed_account_refresh_tasks: Dict[str, Dict[str, Any]] = {}
_FOLLOWED_ACCOUNT_REFRESH_TASK_LIMIT = 200
_inspect_account_lock = threading.Lock()
_inspect_account_print_lock = threading.Lock()
_inspect_account_tasks: Dict[str, Dict[str, Any]] = {}
_INSPECT_ACCOUNT_TASK_LIMIT = 200
"""后台任务状态:
{
    "status": "running" | "done" | "error",
    "result": {...} | None,
    "error_msg": str | None,
    "started_at": "YYYY-MM-DD HH:MM:SS",
    "finished_at": "YYYY-MM-DD HH:MM:SS" | None,
}
"""


class TrackerDeleteRow(BaseModel):
    """待删除的跟单追踪行；钱包和日期共同构成业务唯一键。"""
    proxy_wallet: str = Field(..., description="钱包地址")
    data_date: str = Field(..., description="追踪数据日期 YYYY-MM-DD")


class TrackerDeleteRequest(BaseModel):
    """批量删除请求；仅删除指定追踪行，不修改关注账号关系。"""
    rows: list[TrackerDeleteRow] = Field(default_factory=list, description="选中的追踪行")


def init(_templates, _stats_service, _admin_store=None):
    global templates, stats_service, admin_store
    templates = _templates
    stats_service = _stats_service
    admin_store = _admin_store


def _get_admin_store():
    global admin_store
    if admin_store is None:
        admin_store = AdminStore(db_path=ADMIN_DB_PATH)
    return admin_store


def _recent_trades_roi_settings() -> Dict[str, Any]:
    store = _get_admin_store()
    return {
        "recent_trades_roi_n": get_recent_trades_roi_n(store),
        "min": 1,
        "max": 700,
        "key": RECENT_TRADES_ROI_SETTING_KEY,
    }
if __name__ == '__main__':
    arrayList =[1,2]
    if(arrayList == [1]):
        num=2
    print(num)

@router.get("/api/account-lists/recent-trades-roi/settings", tags=["account_lists"])
def recent_trades_roi_settings():
    return {"code": 0, "data": _recent_trades_roi_settings()}


@router.post("/api/account-lists/recent-trades-roi/settings", tags=["account_lists"])
def update_recent_trades_roi_settings(payload: Dict[str, Any] = Body(default={} )):
    try:
        value = payload.get("n") if isinstance(payload, dict) else None
        recent_n = normalize_recent_trades_roi_n(value)
        _get_admin_store().set_app_setting(RECENT_TRADES_ROI_SETTING_KEY, str(recent_n))
        return {"code": 0, "data": _recent_trades_roi_settings(), "msg": "最近交易 ROI 单数已保存"}
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(exc)})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})


@router.get("/api/current-wallet", tags=["config"])
def current_wallet():
    """返回当前系统配置的钱包地址，供前端做本地持仓匹配。"""
    wallet = (POLYMARKET_WALLET_ADDRESS or "").strip().lower()
    return {"code": 0, "data": {"wallet": wallet}}


def _convert_to_beijing_time(iso_str: str) -> str:
    """将 ISO 8601 UTC 时间转为带北京时间时区标记的 ISO 字符串。"""
    raw = str(iso_str or "").strip()
    if not raw:
        return ""
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        bj = dt.astimezone(ZoneInfo("Asia/Shanghai"))
        return bj.strftime("%Y-%m-%d %H:%M")
    except Exception as exc:
        print(f"Convert time failed: {iso_str} {exc}")
        return ""


def _extract_market_slug(position: Dict[str, Any]) -> str:
    return str(
        position.get("slug")
        or position.get("marketSlug")
        or position.get("market_slug")
        or position.get("eventSlug")
        or position.get("event_slug")
        or ""
    ).strip()


def _market_raw_text(raw_data: Any) -> str:
    if isinstance(raw_data, str):
        return raw_data
    try:
        return json.dumps(raw_data or {}, ensure_ascii=False)
    except Exception:
        return "{}"


def _classify_position_market_type(raw_data: Any) -> str:
    if classify_slug is None:
        return "其他"
    try:
        market_type = str(classify_slug(_market_raw_text(raw_data)) or "").strip()
        return market_type or "其他"
    except Exception as exc:
        print(f"Classify market type failed: {exc}")
        return "其他"


def _has_market_raw_data(meta: Dict[str, Any]) -> bool:
    raw_data = (meta or {}).get("raw_data")
    if isinstance(raw_data, str):
        return raw_data.strip() not in ("", "{}", "[]", "null")
    return bool(raw_data)


def _has_event_start_time(meta: Dict[str, Any]) -> bool:
    """仅接受 Gamma 市场接口原始响应中的开始时间字段。"""
    raw_data = (meta or {}).get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            return False
    return isinstance(raw_data, dict) and bool(str(
        raw_data.get("eventStartTime")
        or raw_data.get("gameStartTime")
        or raw_data.get("startTime")
        or raw_data.get("startDate")
        or ""
    ).strip())


def _fetch_market_static_meta(slug: str) -> Optional[Dict[str, Any]]:
    """按市场 slug 获取静态信息，避免用事件级信息覆盖子市场。"""
    slug = str(slug or "").strip()
    if not slug:
        return None
    try:
        resp = requests.get(
            f"{GAMMA_MARKETS_BY_SLUG_API}/{quote(slug, safe='')}",
            timeout=(5.0, 8.0),
        )
        if resp.status_code == 404:
            print(f"Fetch market meta skipped: {slug} 404 Not Found")
            return None
        resp.raise_for_status()
        raw_text = resp.text
        data = resp.json()
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            return None
        start_time = str(
            data.get("eventStartTime")
            or data.get("gameStartTime")
            or data.get("startTime")
            or data.get("startDate")
            or ""
        ).strip()
        event_start_time = _convert_to_beijing_time(start_time)
        return {
            "market_slug": slug,
            "market_id": str(data.get("id") or data.get("eventId") or "").strip(),
            "title": str(data.get("question") or data.get("title") or "").strip(),
            "event_start_time": event_start_time,
            "market_type": _classify_position_market_type(raw_text),
            "raw_data": data,
        }
    except Exception as exc:
        print(f"Fetch market meta failed: {slug} {exc}")
        return None


def _attach_market_meta_to_positions(db, positions: list) -> list:
    if not positions:
        return positions or []

    slugs = []
    for pos in positions:
        slug = _extract_market_slug(pos)
        if slug and slug not in slugs:
            slugs.append(slug)

    meta_map = db.get_position_market_meta_map(slugs) if slugs else {}
    missing_slugs = []
    for slug in slugs:
        meta = meta_map.get(slug) or {}
        if not meta.get("event_start_time") or not _has_event_start_time(meta):
            missing_slugs.append(slug)

    for slug in missing_slugs:
        meta = _fetch_market_static_meta(slug)
        if meta:
            db.upsert_position_market_meta(meta)
            meta_map[slug] = meta

    enriched = []
    for pos in positions:
        item = dict(pos)
        slug = _extract_market_slug(item)
        meta = meta_map.get(slug)
        if meta:
            if not item.get("title") and meta.get("title"):
                item["title"] = meta.get("title")
            start_time = meta.get("event_start_time") or ""
            if start_time:
                item["eventStartTime"] = start_time
            item["marketType"] = str(meta.get("market_type") or "").strip() or _classify_position_market_type(meta.get("raw_data"))
            raw_data = meta.get("raw_data")
            if raw_data:
                try:
                    raw_obj = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
                except Exception:
                    raw_obj = {}
                if isinstance(raw_obj, dict):
                    icon = str(raw_obj.get("icon") or "").strip()
                    if icon and not item.get("icon"):
                        item["icon"] = icon
            item["marketSlug"] = slug
        enriched.append(item)
    return enriched


def _format_position_market_meta(slug: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    """转换为前端可直接合并到持仓行里的市场静态信息。"""
    raw_data = meta.get("raw_data") or {}
    market_type = str(meta.get("market_type") or "").strip() or _classify_position_market_type(raw_data)
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    if not isinstance(raw_data, dict):
        raw_data = {}
    event_start_time = str(meta.get("event_start_time") or "").strip()
    icon = str(raw_data.get("icon") or "").strip()
    return {
        "marketSlug": slug,
        "market_slug": slug,
        "marketId": str(meta.get("market_id") or "").strip(),
        "title": str(meta.get("title") or "").strip(),
        "eventStartTime": event_start_time,
        "icon": icon,
        "marketType": market_type,
        "market_type": market_type,
    }


def _load_position_market_meta_batch(db, slugs: list) -> Dict[str, Dict[str, Any]]:
    """按 slug 批量加载市场静态信息；缺失时再请求 Gamma 并缓存。"""
    deduped_slugs = []
    for slug in slugs or []:
        slug = str(slug or "").strip()
        if slug and slug not in deduped_slugs:
            deduped_slugs.append(slug)

    if not deduped_slugs:
        return {}

    meta_map = db.get_position_market_meta_map(deduped_slugs)
    for slug in deduped_slugs:
        meta = meta_map.get(slug) or {}
        if meta.get("event_start_time") and _has_event_start_time(meta):
            continue
        fetched = _fetch_market_static_meta(slug)
        if fetched:
            db.upsert_position_market_meta(fetched)
            meta_map[slug] = fetched

    return {
        slug: _format_position_market_meta(slug, meta)
        for slug, meta in meta_map.items()
        if meta
    }


@router.get("/leaderboard-tracker", tags=["leaderboard_tracker"])
def leaderboard_tracker_page(request: Request):
    """跟单账号追踪页面"""
    return templates.TemplateResponse(
        request=request,
        name="leaderboard_tracker.html",
        context={"active_page": "leaderboard_tracker"},
    )


@router.get("/followed-accounts", tags=["followed_accounts"])
def followed_accounts_page(request: Request):
    """关注账号页面"""
    return templates.TemplateResponse(
        request=request,
        name="followed_accounts.html",
        context={"active_page": "followed_accounts"},
    )


@router.get("/api/leaderboard-tracker/list", tags=["leaderboard_tracker"])
def leaderboard_tracker_list(
    data_date: str = Query(default="", description="采集日期 YYYY-MM-DD，为空则返回最新日期"),
    user_name: str = Query(default="", description="用户名关键词"),
    sort_by: str = Query(default="day_roi", description="排序字段: day_roi/week_roi/month_roi/all_roi"),
    sort_dir: str = Query(default="desc", description="排序方向: asc/desc"),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    pred_min: Optional[int] = Query(default=None, ge=0, description="总预测数最小值"),
    pred_max: Optional[int] = Query(default=None, ge=0, description="总预测数最大值"),
    pos_min: Optional[int] = Query(default=None, ge=0, description="生效持仓最小值"),
    pos_max: Optional[int] = Query(default=None, ge=0, description="生效持仓最大值"),
    min_day_roi: float = Query(default=0, ge=0, description="日ROI最小值，小数如 0.03"),
    max_day_roi: Optional[float] = Query(default=None, ge=0, description="日ROI最大值"),
    min_week_roi: float = Query(default=0, ge=0, description="周ROI最小值"),
    max_week_roi: Optional[float] = Query(default=None, ge=0, description="周ROI最大值"),
    min_month_roi: float = Query(default=0, ge=0, description="月ROI最小值"),
    max_month_roi: Optional[float] = Query(default=None, ge=0, description="月ROI最大值"),
    min_all_roi: float = Query(default=0, ge=0, description="全部ROI最小值"),
    max_all_roi: Optional[float] = Query(default=None, ge=0, description="全部ROI最大值"),
    min_total_profit: Optional[float] = Query(default=None, ge=0, description="总盈利最小值"),
    max_total_profit: Optional[float] = Query(default=None, ge=0, description="总盈利最大值"),
    min_max_profit: Optional[float] = Query(default=None, ge=0, description="最高盈利最小值"),
    max_max_profit: Optional[float] = Query(default=None, ge=0, description="最高盈利最大值"),
    join_after: str = Query(default="", description="加入时间下限，如 2026-01-01"),
    join_before: str = Query(default="", description="加入时间上限，如 2026-12-31"),
    views_min: Optional[int] = Query(default=None, ge=0, description="浏览量下限"),
    views_max: Optional[int] = Query(default=None, ge=0, description="浏览量上限"),
    min_position_value: Optional[float] = Query(default=None, ge=0, description="持仓价值最小值"),
    max_position_value: Optional[float] = Query(default=None, ge=0, description="持仓价值最大值"),
    min_max_trade_amount: Optional[float] = Query(default=None, ge=0, description="近100笔最大额最小值"),
    max_max_trade_amount: Optional[float] = Query(default=None, ge=0, description="近100笔最大额最大值"),
    min_core_median_amount: Optional[float] = Query(default=None, ge=0, description="核心中位金额最小值"),
    max_core_median_amount: Optional[float] = Query(default=None, ge=0, description="核心中位金额最大值"),
    tracker_tag: str = Query(default="", description="标签筛选：日排行/周排行/月排行/最新插入，支持模糊匹配"),
):
    """获取跟单账号列表"""
    try:
        user_name = (user_name or "").strip().lstrip("@")
        data = stats_service.get_leaderboard_trackers(
            data_date=data_date,
            user_name=user_name,
            sort_by=sort_by,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
            pred_min=pred_min,
            pred_max=pred_max,
            pos_min=pos_min,
            pos_max=pos_max,
            min_day_roi=min_day_roi,
            max_day_roi=max_day_roi,
            min_week_roi=min_week_roi,
            max_week_roi=max_week_roi,
            min_month_roi=min_month_roi,
            max_month_roi=max_month_roi,
            min_all_roi=min_all_roi,
            max_all_roi=max_all_roi,
            min_total_profit=min_total_profit,
            max_total_profit=max_total_profit,
            min_max_profit=min_max_profit,
            max_max_profit=max_max_profit,
            join_after=join_after,
            join_before=join_before,
            views_min=views_min,
            views_max=views_max,
            min_position_value=min_position_value,
            max_position_value=max_position_value,
            min_max_trade_amount=min_max_trade_amount,
            max_max_trade_amount=max_max_trade_amount,
            min_core_median_amount=min_core_median_amount,
            max_core_median_amount=max_core_median_amount,
            tracker_tag=tracker_tag,
        )
        from src.domain import to_dict
        data = to_dict(data)
        data["recent_trades_roi_n"] = get_recent_trades_roi_n(_get_admin_store())
        return {"code": 0, "data": data}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.delete("/api/leaderboard-tracker/rows", tags=["leaderboard_tracker"])
def delete_leaderboard_tracker_rows(payload: TrackerDeleteRequest):
    """事务内按钱包+日期精确删除选中追踪行。"""
    rows = [(row.proxy_wallet, row.data_date) for row in payload.rows]
    if not rows:
        return JSONResponse(status_code=400, content={"code": 1, "msg": "未选择任何追踪行"})
    try:
        deleted = Database().delete_leaderboard_trackers_by_keys(rows)
        return {"code": 0, "data": {"deleted": deleted}, "msg": f"已删除 {deleted} 行"}
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": f"删除失败: {exc}"})


@router.get("/api/leaderboard-tracker/dates", tags=["leaderboard_tracker"])
def leaderboard_tracker_dates():
    """获取所有有数据的采集日期"""
    try:
        dates = stats_service.get_leaderboard_tracker_dates()
        return {"code": 0, "data": dates}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/leaderboard-tracker/refresh-position-values", tags=["leaderboard_tracker"])
def leaderboard_tracker_refresh_position_values(payload: Dict[str, Any] = Body(...)):
    """提交批量刷新当前列表账号持仓价值和生效持仓数的后台任务。"""
    global _position_refresh_task
    try:
        todo = _normalize_position_refresh_accounts(payload)
        if not todo:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "没有有效账号"})

        with _position_refresh_lock:
            if _position_refresh_task is not None and _position_refresh_task.get("status") == "running":
                return JSONResponse(status_code=409, content={
                    "code": 1,
                    "msg": "持仓价值和生效持仓刷新任务正在进行中，请稍后再试",
                    "data": _position_refresh_task,
                })

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _position_refresh_task = {
                "status": "running",
                "result": None,
                "error_msg": None,
                "started_at": now_str,
                "finished_at": None,
                "total": len(todo),
                "current": 0,
                "updated": 0,
                "failed": 0,
                "current_user": "",
            }

        t = threading.Thread(
            target=_run_position_refresh_task,
            args=(todo,),
            daemon=True,
        )
        t.start()

        return {
            "code": 0,
            "msg": "持仓价值和生效持仓刷新任务已提交，正在后台执行",
            "data": {"started_at": now_str, "total": len(todo)},
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/leaderboard-tracker/refresh-position-values-status", tags=["leaderboard_tracker"])
def leaderboard_tracker_refresh_position_values_status():
    """查询持仓价值后台刷新任务状态。"""
    global _position_refresh_task
    if _position_refresh_task is None:
        return {"code": 0, "data": {"status": "idle", "result": None}}

    status = _position_refresh_task.get("status")
    if status in ("done", "error"):
        result = _position_refresh_task
        _position_refresh_task = None
        return {"code": 0, "data": result}
    return {"code": 0, "data": _position_refresh_task}


@router.post("/api/leaderboard-tracker/clear-latest-insert-tags", tags=["leaderboard_tracker"])
def leaderboard_tracker_clear_latest_insert_tags(payload: Dict[str, Any] = Body(...)):
    """清除指定账号中的“最新插入”标签。"""
    try:
        from src.utils.database import Database

        raw_wallets = payload.get("wallets") if isinstance(payload, dict) else []
        if isinstance(raw_wallets, str):
            raw_wallets = [raw_wallets]
        wallets = [
            str(wallet or "").strip().lower()
            for wallet in raw_wallets or []
            if str(wallet or "").strip().lower().startswith("0x")
        ]
        data_date = str(payload.get("data_date") or "").strip() if isinstance(payload, dict) else ""
        updated = Database().clear_latest_insert_tags_for_wallets(wallets, data_date=data_date)
        return {
            "code": 0,
            "msg": f"已清除 {updated} 条最新插入标签",
            "data": {"updated": updated, "requested": len(wallets)},
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


def _normalize_position_refresh_accounts(payload: Dict[str, Any]) -> list:
    accounts = payload.get("accounts") if isinstance(payload, dict) else []
    if not isinstance(accounts, list):
        return []

    seen = set()
    todo = []
    for account in accounts[:500]:
        if not isinstance(account, dict):
            continue
        wallet = str(account.get("proxy_wallet", "") or "").strip().lower()
        if not wallet or not wallet.startswith("0x") or wallet in seen:
            continue
        seen.add(wallet)
        todo.append({
            "proxy_wallet": wallet,
            "user_name": str(account.get("user_name", "") or "").strip().lstrip("@"),
        })
    return todo


def _run_position_refresh_task(accounts: list):
    """后台刷新当前列表账号的持仓价值和生效持仓数。"""
    global _position_refresh_task
    results = []
    updated = 0
    failed = 0
    try:
        from scripts.collect_leaderboard import _fetch_position_stats
        from src.utils.database import Database

        db = Database()
        for idx, account in enumerate(accounts, start=1):
            wallet = account["proxy_wallet"]
            record = db.get_leaderboard_tracker(wallet) or {}
            followed = db.get_followed_account(wallet) or {}
            user_name = (
                account.get("user_name")
                or record.get("user_name", "")
                or followed.get("user_name", "")
            )

            if _position_refresh_task is not None:
                _position_refresh_task.update({
                    "current": idx,
                    "updated": updated,
                    "failed": failed,
                    "current_user": user_name or wallet[:10],
                })

            position_stats = _fetch_position_stats(wallet)
            value = position_stats.get("position_value", 0.0)
            active_positions = position_stats.get("active_positions", 0)
            ok = db.update_leaderboard_tracker_position_stats(
                wallet,
                value,
                active_positions,
            )
            if ok:
                updated += 1
            else:
                failed += 1
            results.append({
                "proxy_wallet": wallet,
                "user_name": user_name,
                "position_value": value,
                "active_positions": active_positions,
                "ok": ok,
            })

        if _position_refresh_task is not None:
            _position_refresh_task["status"] = "done"
            _position_refresh_task["updated"] = updated
            _position_refresh_task["failed"] = failed
            _position_refresh_task["current"] = len(accounts)
            _position_refresh_task["current_user"] = ""
            _position_refresh_task["result"] = {
                "updated": updated,
                "failed": failed,
                "total": len(accounts),
                "items": results,
            }
            _position_refresh_task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:
        traceback.print_exc()
        if _position_refresh_task is not None:
            _position_refresh_task["status"] = "error"
            _position_refresh_task["error_msg"] = str(e)
            _position_refresh_task["updated"] = updated
            _position_refresh_task["failed"] = failed
            _position_refresh_task["result"] = {
                "updated": updated,
                "failed": failed,
                "total": len(accounts),
                "items": results,
            }
            _position_refresh_task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@router.post("/api/leaderboard-tracker/refresh", tags=["leaderboard_tracker"])
def leaderboard_tracker_refresh(
    top_n_day: int = Query(default=40, ge=0, le=600, description="日排名查询前多少个用户，0 表示不查询"),
    top_n_week: int = Query(default=100, ge=0, le=600, description="星期排名查询前多少个用户，0 表示不查询"),
    top_n_month: int = Query(default=150, ge=0, le=600, description="月排名查询前多少个用户，0 表示不查询"),
    top_n_all: int = Query(default=0, ge=0, le=5000, description="全部排名查询前多少个用户，0 表示不查询"),
):
    """提交后台刷新任务（异步，立即返回）"""
    global _refresh_task

    # 检查是否已有任务在运行
    if (_refresh_task is not None and _refresh_task.get("status") == "running") or _refresh_lock.locked():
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
        args=(top_n_day, top_n_week, top_n_month, top_n_all),
        daemon=True,
    )
    t.start()

    return {"code": 0, "msg": "任务已提交，正在后台执行", "data": {"started_at": now_str}}


@router.get("/api/leaderboard-tracker/refresh-status", tags=["leaderboard_tracker"])
def leaderboard_tracker_refresh_status():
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


def _run_refresh_task(top_n_day: int, top_n_week: int, top_n_month: int, top_n_all: int = 0):
    """后台执行刷新任务"""
    global _refresh_task
    try:
        result = run_leaderboard_tracker_refresh_once(
            top_n_day=top_n_day,
            top_n_week=top_n_week,
            top_n_month=top_n_month,
            top_n_all=top_n_all,
        )
        _refresh_task["status"] = "done"
        _refresh_task["result"] = result
        _refresh_task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:
        traceback.print_exc()
        _refresh_task["status"] = "error"
        _refresh_task["error_msg"] = str(e)
        _refresh_task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_leaderboard_tracker_refresh_once(
    top_n_day: int = 150,
    top_n_week: int = 20,
    top_n_month: int = 20,
    top_n_all: int = 0,
) -> Dict[str, Any]:
    """同步执行一次跟单追踪刷新，供接口后台线程和定时任务共用。"""
    from scripts.collect_leaderboard import run_collect
    from src.utils.database import Database

    if not _refresh_lock.acquire(blocking=False):
        return {
            "status": "busy",
            "success": False,
            "msg": "任务正在进行中，请稍后再试",
        }
    try:
        db = Database()
        return run_collect(
            db=db,
            top_n_day=top_n_day,
            top_n_week=top_n_week,
            top_n_month=top_n_month,
            top_n_all=top_n_all,
        )
    finally:
        _refresh_lock.release()


def _leaderboard_api_reachable(timeout: float = 10.0) -> bool:
    """探测 Polymarket 排行榜 API 是否可达。

    每日刷新是「先删后写」：若 API 不可达（网络/VPN/限流）仍先删除当天数据，
    会把列表清空，随后 18:00 关注账号刷新写入的关注账号就会占满列表。
    因此在删除前先做一次轻量探测，探测失败则跳过本次刷新并保留已有数据。
    """
    from src.utils.external_apis import LEADERBOARD_API

    try:
        resp = requests.get(
            LEADERBOARD_API,
            params={
                "timePeriod": "day",
                "orderBy": "VOL",
                "limit": 1,
                "offset": 0,
                "category": "overall",
            },
            timeout=timeout,
        )
        return resp.status_code == 200
    except Exception:
        return False


def run_leaderboard_tracker_daily_refresh() -> Dict[str, Any]:
    """每天 08:00 北京时间执行的每日跟单追踪数据采集（先删后写）。

    流程：先探测排行榜 API 可达性 → 可达才删除当天数据并重新拉取排行榜写入（幂等）；
    不可达则保留当天已有数据并返回 warning，避免列表被清空后只剩关注账号。
    """
    from scripts.collect_leaderboard import beijing_today, run_collect
    from src.utils.database import Database

    if not _refresh_lock.acquire(blocking=False):
        return {
            "status": "busy",
            "success": False,
            "msg": "任务正在进行中，请稍后再试",
        }
    try:
        db = Database()
        today = beijing_today()
        # 1. 先探测 API：不可达时不删除当天数据，直接返回 warning（任务列表可见）
        if not _leaderboard_api_reachable():
            print(f"  [WARN] {today} Polymarket 排行榜 API 不可达，跳过删除与采集，保留已有数据")
            return {
                "status": "warning",
                "success": False,
                "msg": "Polymarket 排行榜 API 不可达，已跳过采集，保留已有数据",
                "total_candidates": 0,
                "inserted": 0,
                "updated": 0,
                "data_date": today,
            }
        # 2. 先删除当天数据，再写入新数据（delete-then-insert 确保幂等）
        db.delete_leaderboard_trackers_by_date(today)
        print(f"  → 已删除 {today} 的旧数据，准备重新采集")
        return run_collect(
            db=db,
            top_n_day=40,
            top_n_week=100,
            top_n_month=150,
        )
    finally:
        _refresh_lock.release()


def _fmt_leaderboard_record(record: Dict) -> Dict:
    """格式化单条排行榜追踪记录，确保数值类型正确"""
    def to_float(v):
        if v is None:
            return 0.0
        try:
            return float(v)
        except (ValueError, TypeError):
            return 0.0
    def to_optional_float(v):
        if v is None or v == "":
            return None
        try:
            return float(v)
        except (ValueError, TypeError):
            return None
    def to_int(v):
        if v is None:
            return 0
        try:
            return int(v)
        except (ValueError, TypeError):
            return 0
    return {
        "id": to_int(record.get("id")),
        "proxy_wallet": record.get("proxy_wallet", ""),
        "user_name": record.get("user_name", ""),
        "x_username": record.get("x_username", ""),
        "verified_badge": to_int(record.get("verified_badge", 0)),
        "profile_image": record.get("profile_image", ""),
        "day_vol": to_float(record.get("day_vol")),
        "day_pnl": to_float(record.get("day_pnl")),
        "day_roi": to_optional_float(record.get("day_roi")),
        "week_vol": to_float(record.get("week_vol")),
        "week_pnl": to_float(record.get("week_pnl")),
        "week_roi": to_optional_float(record.get("week_roi")),
        "month_vol": to_float(record.get("month_vol")),
        "month_pnl": to_float(record.get("month_pnl")),
        "month_roi": to_optional_float(record.get("month_roi")),
        "all_vol": to_float(record.get("all_vol")),
        "all_pnl": to_float(record.get("all_pnl")),
        "all_roi": to_optional_float(record.get("all_roi")),
        "day_roi_complete": bool(record.get("day_roi_complete")),
        "week_roi_complete": bool(record.get("week_roi_complete")),
        "month_roi_complete": bool(record.get("month_roi_complete")),
        "all_roi_complete": bool(record.get("all_roi_complete")),
        "day_roi_calculable": bool(record.get("day_roi_calculable")),
        "week_roi_calculable": bool(record.get("week_roi_calculable")),
        "month_roi_calculable": bool(record.get("month_roi_calculable")),
        "all_roi_calculable": bool(record.get("all_roi_calculable")),
        "roi_data_source": record.get("roi_data_source") or "activity_hourly_cashflow",
        "roi_as_of": record.get("roi_as_of"),
        "total_predictions": to_int(record.get("total_predictions")),
        "active_positions": to_int(record.get("active_positions")),
        "position_value": to_float(record.get("position_value")),
        "max_profit": to_float(record.get("max_profit")),
        "total_profit": to_float(record.get("total_profit")),
        "join_time": record.get("join_time", ""),
        "profile_views": to_int(record.get("profile_views")),
        "max_trade_amount": to_float(record.get("max_trade_amount")),
        "core_median_amount": to_float(record.get("core_median_amount")),
        "tracker_tags": record.get("tracker_tags", ""),
        "data_date": record.get("data_date", ""),
        "created_at": record.get("created_at", ""),
    }


def _update_local_pnl_and_score(db, wallet: str, metrics: Dict[str, Any]) -> Dict[str, Any]:
    """更新本地 PnL 曲线并基于本地指标保存评分；失败不影响主流程。"""
    result = {"pnl_updated": False, "score_updated": False, "errors": []}
    wallet = str(wallet or "").strip().lower()
    if not wallet:
        return result
    try:
        get_or_fetch_account_pnl(
            wallet,
            interval="all",
            fidelity="1d",
            prefer_cached=False,
            db=db,
        )
        result["pnl_updated"] = True
    except Exception as exc:
        msg = f"更新盈亏曲线失败: {exc}"
        print(f"  [WARN] {wallet} {msg}")
        result["errors"].append(msg)
    try:
        from webapp.routers.account_score import score_wallet_from_metrics
        from webapp.services.account_activity_roi import apply_roi_snapshot_to_metrics

        local_metrics = apply_roi_snapshot_to_metrics(
            metrics or {},
            db.get_leaderboard_user_roi_snapshot(wallet),
        )
        score_wallet_from_metrics(wallet, local_metrics)
        result["score_updated"] = True
    except Exception as exc:
        msg = f"自动评分失败: {exc}"
        print(f"  [WARN] {wallet} {msg}")
        result["errors"].append(msg)
    return result


@router.get("/api/followed-accounts/curve-setting", tags=["followed_accounts"])
def followed_curve_setting():
    """关注账号页「显示盈亏曲线」开关：读取数据库配置（默认开启）。"""
    from src.utils.database import Database
    db = Database()
    val = db.get_app_setting("followed_show_curve", "1")
    return {"code": 0, "data": {"show_curve": str(val) == "1"}}


@router.post("/api/followed-accounts/curve-setting", tags=["followed_accounts"])
def set_followed_curve_setting(
    show_curve: bool = Query(..., description="是否展示盈亏曲线（持久化到数据库）"),
):
    """关注账号页「显示盈亏曲线」开关：保存配置到数据库。"""
    from src.utils.database import Database
    db = Database()
    ok = db.set_app_setting("followed_show_curve", "1" if show_curve else "0")
    return {"code": 0, "data": {"show_curve": show_curve, "saved": ok}}


@router.get("/api/leaderboard-tracker/curve-setting", tags=["leaderboard_tracker"])
def leaderboard_curve_setting():
    """热门跟单账号追踪页「显示盈亏曲线」开关：读取数据库配置（默认开启）。"""
    from src.utils.database import Database
    db = Database()
    val = db.get_app_setting("leaderboard_show_curve", "1")
    return {"code": 0, "data": {"show_curve": str(val) == "1"}}


@router.post("/api/leaderboard-tracker/curve-setting", tags=["leaderboard_tracker"])
def set_leaderboard_curve_setting(
    show_curve: bool = Query(..., description="是否展示盈亏曲线（持久化到数据库）"),
):
    """热门跟单账号追踪页「显示盈亏曲线」开关：保存配置到数据库。"""
    from src.utils.database import Database
    db = Database()
    ok = db.set_app_setting("leaderboard_show_curve", "1" if show_curve else "0")
    return {"code": 0, "data": {"show_curve": show_curve, "saved": ok}}


@router.get("/api/followed-accounts/list", tags=["followed_accounts"])
def followed_accounts_list(limit: int = Query(default=200, ge=1, le=500),
                                 offset: int = Query(default=0, ge=0),
                                 sort_by: str = Query(default="position_value", description="排序字段"),
                                 sort_dir: str = Query(default="desc", description="排序方向 asc/desc"),
                                 user_name: str = Query(default="", description="用户名关键词"),
                                 status: str = Query(default="", description="状态 enabled/disabled/copying"),
                                 source: str = Query(default="", description="关注来源"),
                                 note: str = Query(default="", description="备注关键词"),
                                 followed_after: str = Query(default="", description="关注时间下限"),
                                 followed_before: str = Query(default="", description="关注时间上限"),
                                 refresh_after: str = Query(default="", description="刷新时间下限"),
                                 refresh_before: str = Query(default="", description="刷新时间上限"),
                                 pred_min: Optional[int] = Query(default=None, ge=0),
                                 pred_max: Optional[int] = Query(default=None, ge=0),
                                 views_min: Optional[int] = Query(default=None, ge=0),
                                 views_max: Optional[int] = Query(default=None, ge=0),
                                 pos_min: Optional[int] = Query(default=None, ge=0),
                                 pos_max: Optional[int] = Query(default=None, ge=0),
                                 min_position_value: Optional[float] = Query(default=None, ge=0),
                                 max_position_value: Optional[float] = Query(default=None, ge=0),
                                 min_max_profit: Optional[float] = Query(default=None, ge=0),
                                 max_max_profit: Optional[float] = Query(default=None, ge=0),
                                 min_total_profit: Optional[float] = Query(default=None, ge=0),
                                 max_total_profit: Optional[float] = Query(default=None, ge=0),
                                 min_alert_threshold: Optional[float] = Query(default=None, ge=0),
                                 max_alert_threshold: Optional[float] = Query(default=None, ge=0),
                                 min_day_roi: Optional[float] = Query(default=None, ge=0),
                                 max_day_roi: Optional[float] = Query(default=None, ge=0),
                                 min_week_roi: Optional[float] = Query(default=None, ge=0),
                                 max_week_roi: Optional[float] = Query(default=None, ge=0),
                                 min_month_roi: Optional[float] = Query(default=None, ge=0),
                                 max_month_roi: Optional[float] = Query(default=None, ge=0),
                                 min_all_roi: Optional[float] = Query(default=None, ge=0),
                                 max_all_roi: Optional[float] = Query(default=None, ge=0),
                                 join_after: str = Query(default=""),
                                 join_before: str = Query(default=""),
                                 min_max_trade_amount: Optional[float] = Query(default=None, ge=0),
                                 max_max_trade_amount: Optional[float] = Query(default=None, ge=0),
                                 min_core_median_amount: Optional[float] = Query(default=None, ge=0),
                                 max_core_median_amount: Optional[float] = Query(default=None, ge=0)):
    try:
        from src.utils.database import Database
        db = Database()
        user_name = (user_name or "").strip().lstrip("@")
        data = db.list_followed_accounts(
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_dir=sort_dir,
            user_name=user_name,
            status=status,
            source=source,
            note=note,
            followed_after=followed_after,
            followed_before=followed_before,
            refresh_after=refresh_after,
            refresh_before=refresh_before,
            pred_min=pred_min,
            pred_max=pred_max,
            views_min=views_min,
            views_max=views_max,
            pos_min=pos_min,
            pos_max=pos_max,
            min_position_value=min_position_value,
            max_position_value=max_position_value,
            min_max_profit=min_max_profit,
            max_max_profit=max_max_profit,
            min_total_profit=min_total_profit,
            max_total_profit=max_total_profit,
            min_alert_threshold=min_alert_threshold,
            max_alert_threshold=max_alert_threshold,
            min_day_roi=min_day_roi,
            max_day_roi=max_day_roi,
            min_week_roi=min_week_roi,
            max_week_roi=max_week_roi,
            min_month_roi=min_month_roi,
            max_month_roi=max_month_roi,
            min_all_roi=min_all_roi,
            max_all_roi=max_all_roi,
            join_after=join_after,
            join_before=join_before,
            min_max_trade_amount=min_max_trade_amount,
            max_max_trade_amount=max_max_trade_amount,
            min_core_median_amount=min_core_median_amount,
            max_core_median_amount=max_core_median_amount,
        )
        data["recent_trades_roi_n"] = get_recent_trades_roi_n(_get_admin_store())
        return {"code": 0, "data": data}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/manual-add", tags=["followed_accounts"])
def followed_accounts_manual_add(payload: Dict[str, Any] = Body(...)):
    try:
        from scripts.collect_leaderboard import collect_single_account, resolve_wallet_from_identifier
        from src.utils.database import Database

        identifier = str(payload.get("identifier", "")).strip()
        note = str(payload.get("note", "")).strip()
        if not identifier:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "请输入用户名或钱包地址"})

        wallet = resolve_wallet_from_identifier(identifier)
        if not wallet:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "未找到该账号"})

        db = Database()
        existing = db.get_followed_account(wallet)
        if existing:
            return {"code": 0, "msg": "账号已存在，无需新增", "data": {"existed": True, "wallet": wallet}}

        record = db.get_leaderboard_tracker(wallet)
        if not record:
            entry = collect_single_account(wallet)
            if entry is None:
                return JSONResponse(status_code=500, content={"code": 1, "msg": "同步账号数据失败"})
            db.insert_leaderboard_trackers([entry])
            record = db.get_leaderboard_tracker(wallet) or entry

        roi_sync_error = ""
        try:
            from webapp.services.account_activity_roi import sync_and_calculate_wallet_activity_rois

            sync_and_calculate_wallet_activity_rois(db, wallet)
        except Exception as exc:
            roi_sync_error = str(exc)

        ok = db.add_followed_account({
            "proxy_wallet": wallet,
            "user_name": record.get("user_name", ""),
            "x_username": record.get("x_username", ""),
            "profile_image": record.get("profile_image", ""),
            "source": "manual",
            "status": "enabled",
            "note": note,
        })
        if not ok:
            return JSONResponse(status_code=500, content={"code": 1, "msg": "新增关注账号失败"})
        _update_local_pnl_and_score(db, wallet, record)
        return {
            "code": 0,
            "msg": "已新增关注账号" if not roi_sync_error else "已新增关注账号，ROI 同步暂未完成",
            "data": {
                "existed": False,
                "wallet": wallet,
                "roi_sync_error": roi_sync_error,
            },
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/inspect-account", tags=["followed_accounts"])
def followed_accounts_inspect_account(payload: Dict[str, Any] = Body(...)):
    """提交单个钱包统计任务；相同钱包运行中复用原任务。"""
    try:
        identifier = str(payload.get("identifier") or "").strip()
        enabled = _parse_bool(payload.get("enabled"))
        if not identifier:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "请输入钱包地址"})

        wallet = _normalize_inspect_account_wallet(identifier)
        if not wallet:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})

        with _inspect_account_lock:
            existing = _inspect_account_tasks.get(wallet)
            if existing and existing.get("status") == "running":
                data = _public_inspect_account_task(existing)
                data["already_running"] = True
                return {
                    "code": 0,
                    "msg": "该账号查询任务正在处理中",
                    "data": data,
                }

            task = {
                "task_id": uuid.uuid4().hex,
                "wallet": wallet,
                "enabled": enabled,
                "status": "running",
                "result": None,
                "error_msg": None,
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": None,
            }
            _inspect_account_tasks[wallet] = task
            _trim_inspect_account_tasks()
            data = _public_inspect_account_task(task)
            data["already_running"] = False

        thread = threading.Thread(
            target=_run_inspect_account_task,
            args=(wallet, task["task_id"]),
            daemon=True,
        )
        try:
            thread.start()
        except Exception as exc:
            with _inspect_account_lock:
                current = _inspect_account_tasks.get(wallet)
                if current and current.get("task_id") == task["task_id"]:
                    current["status"] = "error"
                    current["error_msg"] = str(exc)
                    current["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            raise

        return {
            "code": 0,
            "msg": "账号查询任务已提交，正在后台处理",
            "data": data,
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/followed-accounts/inspect-account/status", tags=["followed_accounts"])
def followed_accounts_inspect_account_status(
    wallet: str = Query(..., description="钱包地址 0x..."),
    task_id: str = Query(default="", description="提交任务时返回的任务 ID"),
):
    """查询单个钱包统计任务的执行状态。"""
    normalized_wallet = _normalize_inspect_account_wallet(wallet)
    if not normalized_wallet:
        return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})

    with _inspect_account_lock:
        task = _inspect_account_tasks.get(normalized_wallet)
        if not task:
            return {
                "code": 0,
                "data": {"wallet": normalized_wallet, "status": "idle", "result": None},
            }
        if task_id and task.get("task_id") != task_id:
            return {
                "code": 0,
                "data": {"wallet": normalized_wallet, "task_id": task_id, "status": "superseded", "result": None},
            }
        return {"code": 0, "data": _public_inspect_account_task(task)}


def _normalize_inspect_account_wallet(value: Any) -> str:
    wallet = str(value or "").strip().lower()
    if (
        len(wallet) != 42
        or not wallet.startswith("0x")
        or any(char not in "0123456789abcdef" for char in wallet[2:])
    ):
        return ""
    return wallet


def _public_inspect_account_task(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "wallet": task.get("wallet"),
        "enabled": task.get("enabled"),
        "status": task.get("status"),
        "result": task.get("result"),
        "error_msg": task.get("error_msg"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
    }


def _trim_inspect_account_tasks():
    """调用方持有任务锁时，移除最早完成的历史任务。"""
    if len(_inspect_account_tasks) <= _INSPECT_ACCOUNT_TASK_LIMIT:
        return
    finished = [
        task for task in _inspect_account_tasks.values()
        if task.get("status") != "running"
    ]
    finished.sort(key=lambda task: str(task.get("finished_at") or task.get("started_at") or ""))
    remove_count = len(_inspect_account_tasks) - _INSPECT_ACCOUNT_TASK_LIMIT
    for task in finished[:remove_count]:
        task_wallet = str(task.get("wallet") or "")
        if task_wallet:
            _inspect_account_tasks.pop(task_wallet, None)


def _run_inspect_account_task(wallet: str, task_id: str):
    started_at = time.perf_counter()
    try:
        from webapp.routers import polymarket_stats
        from src.utils.database import Database
        from webapp.jobs.leaderboard_user_history_sync import (
            ACTIVITY_RECORD_LIMIT,
            CLOSED_POSITION_RECORD_LIMIT,
            PolymarketHistoryApi,
            _sync_wallet,
        )
        from webapp.services.account_activity_roi import (
            apply_activity_rois_to_recent_stats,
            calculate_wallet_activity_rois,
        )

        with _inspect_account_lock:
            task = _inspect_account_tasks.get(wallet)
            enabled = bool(task.get("enabled")) if task and task.get("task_id") == task_id else False

        now_timestamp = int(datetime.now(timezone.utc).timestamp())
        history_db = Database()
        history_sync = _sync_wallet(
            history_db,
            PolymarketHistoryApi(),
            wallet,
            activity_limit=ACTIVITY_RECORD_LIMIT,
            closed_position_limit=CLOSED_POSITION_RECORD_LIMIT,
            now_timestamp=now_timestamp,
        )
        if history_sync.get("errors"):
            raise RuntimeError("历史数据增量同步失败：" + "；".join(history_sync["errors"]))

        activity_bundle = history_db.get_leaderboard_user_activity_aggregate_bundle(wallet)
        closed_positions = history_db.list_leaderboard_user_closed_positions(
            wallet,
            limit=CLOSED_POSITION_RECORD_LIMIT,
            offset=0,
            sort_by="timestamp",
            sort_dir="asc",
        )
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        stats_api = polymarket_stats.DataApi(polymarket_stats.DEFAULT_BASE_URL, proxy)
        positions = polymarket_stats.fetch_positions(stats_api, wallet)
        bets, stats, recent_rois = polymarket_stats.analyze_wallet_from_aggregates(
            wallet,
            activity_bundle,
            positions,
            closed_positions,
            now_timestamp=now_timestamp,
            started_at=started_at,
        )
        roi_result = history_sync.get("roi")
        if roi_result is None and hasattr(history_db, "get_leaderboard_user_activity_hourly_sync_state"):
            roi_result = calculate_wallet_activity_rois(
                history_db,
                wallet,
                as_of_timestamp=now_timestamp,
                save_snapshot=True,
            )
        if roi_result:
            recent_rois = apply_activity_rois_to_recent_stats(recent_rois, roi_result)
            stats["activity_total_roi"] = roi_result.get("all_roi")
            stats["activity_total_roi_calculable"] = bool(roi_result.get("all_calculable"))
            stats["roi_data_source"] = roi_result.get("roi_data_source")
            stats["roi_as_of"] = roi_result.get("roi_as_of")
            stats["roi_status"] = {
                period: {
                    "complete": bool(roi_result.get(f"{period}_complete")),
                    "calculable": bool(roi_result.get(f"{period}_calculable")),
                }
                for period in ("day", "week", "month", "all")
            }
        tracker = history_db.get_leaderboard_tracker(wallet) or {}
        if not stats.get("user_name"):
            stats["user_name"] = str(tracker.get("user_name") or "")
        summary = polymarket_stats.build_summary(bets, stats, recent_rois)
        summary.update({"wallet": wallet, "enabled": enabled})
        with _inspect_account_print_lock:
            polymarket_stats.print_stats(stats, recent_rois)

        result = {
            "wallet": wallet,
            "enabled": enabled,
            "summary": summary,
            "history_sync": {
                "activity_inserted": int((history_sync.get("activity") or {}).get("inserted") or 0),
                "closed_positions_inserted": int((history_sync.get("closed_positions") or {}).get("inserted") or 0),
                "activity_stored": int((history_sync.get("activity") or {}).get("stored") or 0),
                "activity_aggregate_positions": int(
                    (history_sync.get("activity") or {}).get("aggregate_positions") or 0
                ),
                "activity_history_complete": bool(history_sync.get("activity_history_complete")),
                "roi_history_complete": bool(history_sync.get("roi_history_complete")),
                "closed_positions_stored": int((history_sync.get("closed_positions") or {}).get("stored") or 0),
            },
        }
        with _inspect_account_lock:
            task = _inspect_account_tasks.get(wallet)
            if task and task.get("task_id") == task_id:
                task["status"] = "done"
                task["result"] = result
                task["error_msg"] = None
                task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception as exc:
        traceback.print_exc()
        with _inspect_account_lock:
            task = _inspect_account_tasks.get(wallet)
            if task and task.get("task_id") == task_id:
                task["status"] = "error"
                task["error_msg"] = str(exc)
                task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@router.post("/api/followed-accounts/add", tags=["followed_accounts"])
def followed_accounts_add(
    wallet: str = Query(..., description="钱包地址 0x..."),
    data_date: str = Query(default="", description="采集日期 YYYY-MM-DD，可选"),
):
    try:
        from src.utils.database import Database
        db = Database()
        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        if db.get_followed_account(wallet):
            return {"code": 0, "msg": "账号已存在，无需新增"}
        record = db.get_leaderboard_tracker(wallet, data_date)
        if not record:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "未找到该账号的追踪数据"})
        ok = db.add_followed_account({
            "proxy_wallet": wallet,
            "user_name": record.get("user_name", ""),
            "x_username": record.get("x_username", ""),
            "profile_image": record.get("profile_image", ""),
            "source": "leaderboard_tracker",
            "status": "enabled",
            "note": "",
        })
        if not ok:
            return JSONResponse(status_code=500, content={"code": 1, "msg": "加入关注账号失败"})
        _update_local_pnl_and_score(db, wallet, record)
        return {"code": 0, "msg": "已加入关注账号"}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/delete", tags=["followed_accounts"])
def followed_accounts_delete(wallet: str = Query(..., description="钱包地址 0x...")):
    try:
        from src.utils.database import Database
        db = Database()
        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        ok = db.delete_followed_account(wallet)
        if not ok:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "未找到该关注账号"})
        return {"code": 0, "msg": "已删除"}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/status", tags=["followed_accounts"])
def followed_accounts_status(
    wallet: str = Query(..., description="钱包地址 0x..."),
    status: str = Query(..., description="enabled/disabled/copying"),
):
    try:
        from src.utils.database import Database
        db = Database()
        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        if status not in ("enabled", "disabled", "copying"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "状态无效"})
        ok = db.update_followed_account_status(wallet, status)
        if not ok:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "未找到该关注账号"})
        return {"code": 0, "msg": "状态已更新"}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/note", tags=["followed_accounts"])
def followed_accounts_note(payload: Dict[str, Any] = Body(...)):
    try:
        from src.utils.database import Database

        wallet = str(payload.get("wallet", "")).strip().lower()
        note = str(payload.get("note", "")).strip()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})

        db = Database()
        ok = db.update_followed_account_note(wallet, note)
        if not ok:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "未找到该关注账号"})
        return {"code": 0, "msg": "备注已更新", "data": {"wallet": wallet, "note": note}}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/alert-threshold", tags=["followed_accounts"])
def followed_accounts_alert_threshold(payload: Dict[str, Any] = Body(...)):
    try:
        from src.utils.database import Database

        wallet = str(payload.get("wallet", "")).strip().lower()
        raw_threshold = payload.get("alert_threshold", None)
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})

        threshold = None
        if raw_threshold is not None and str(raw_threshold).strip() != "":
            try:
                threshold = float(raw_threshold)
            except Exception:
                return JSONResponse(status_code=400, content={"code": 1, "msg": "告警阈值必须是数字"})
            if threshold < 0:
                return JSONResponse(status_code=400, content={"code": 1, "msg": "告警阈值不能小于 0"})

        db = Database()
        ok = db.update_followed_account_alert_threshold(wallet, threshold)
        if not ok:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "未找到该关注账号"})
        return {"code": 0, "msg": "告警阈值已更新", "data": {"wallet": wallet, "alert_threshold": threshold}}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/refresh", tags=["followed_accounts"])
def followed_accounts_refresh(wallet: str = Query(..., description="钱包地址 0x...")):
    """提交单个关注账号刷新任务，立即返回，避免阻塞页面其它操作。"""
    try:
        normalized_wallet = (wallet or "").strip().lower()
        if not normalized_wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})

        with _followed_account_refresh_lock:
            existing = _followed_account_refresh_tasks.get(normalized_wallet)
            if existing and existing.get("status") == "running":
                return {
                    "code": 0,
                    "msg": "该账号正在后台刷新，已复用当前任务",
                    "data": _public_followed_account_refresh_task(existing),
                }

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            task = {
                "wallet": normalized_wallet,
                "status": "running",
                "result": None,
                "error_msg": None,
                "started_at": now_str,
                "finished_at": None,
            }
            _followed_account_refresh_tasks[normalized_wallet] = task
            _trim_followed_account_refresh_tasks()

        threading.Thread(
            target=_run_followed_account_refresh_task,
            args=(normalized_wallet,),
            daemon=True,
        ).start()

        return {
            "code": 0,
            "msg": "账号刷新任务已提交，正在后台执行",
            "data": _public_followed_account_refresh_task(task),
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/followed-accounts/refresh-status", tags=["followed_accounts"])
def followed_accounts_refresh_status(wallet: str = Query(..., description="钱包地址 0x...")):
    """查询单个关注账号后台刷新任务状态。"""
    normalized_wallet = (wallet or "").strip().lower()
    if not normalized_wallet.startswith("0x"):
        return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
    with _followed_account_refresh_lock:
        task = _followed_account_refresh_tasks.get(normalized_wallet)
        if not task:
            return {"code": 0, "data": {"wallet": normalized_wallet, "status": "idle", "result": None}}
        return {"code": 0, "data": _public_followed_account_refresh_task(task)}


def _public_followed_account_refresh_task(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "wallet": task.get("wallet"),
        "status": task.get("status"),
        "result": task.get("result"),
        "error_msg": task.get("error_msg"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
    }


def _trim_followed_account_refresh_tasks():
    """只保留最近的刷新任务，避免长期运行时进程内状态无限增长。"""
    if len(_followed_account_refresh_tasks) <= _FOLLOWED_ACCOUNT_REFRESH_TASK_LIMIT:
        return
    finished = [
        task for task in _followed_account_refresh_tasks.values()
        if task.get("status") != "running"
    ]
    finished.sort(key=lambda task: str(task.get("finished_at") or task.get("started_at") or ""))
    remove_count = len(_followed_account_refresh_tasks) - _FOLLOWED_ACCOUNT_REFRESH_TASK_LIMIT
    for task in finished[:remove_count]:
        task_wallet = str(task.get("wallet") or "")
        if task_wallet:
            _followed_account_refresh_tasks.pop(task_wallet, None)


def _run_followed_account_refresh_task(wallet: str):
    try:
        result = refresh_followed_account_once(wallet)
        with _followed_account_refresh_lock:
            task = _followed_account_refresh_tasks.get(wallet)
            if task is not None:
                task["status"] = "done" if result.get("code") == 0 else "error"
                task["result"] = result
                task["error_msg"] = None if result.get("code") == 0 else result.get("msg")
                task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception as exc:
        traceback.print_exc()
        with _followed_account_refresh_lock:
            task = _followed_account_refresh_tasks.get(wallet)
            if task is not None:
                task["status"] = "error"
                task["error_msg"] = str(exc)
                task["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@router.get("/api/followed-accounts/positions", tags=["followed_accounts"])
def followed_accounts_positions(wallet: str = Query(..., description="钱包地址 0x...")):
    """查询指定关注账号的生效持仓列表；只返回原始持仓，市场静态信息由单独接口补齐。"""
    try:
        from scripts.collect_leaderboard import _fetch_active_positions

        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})

        positions = _fetch_active_positions(wallet)
        return {"code": 0, "data": positions or []}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    return text in {"1", "true", "yes", "y", "on", "enable", "enabled"}


@router.get("/api/followed-accounts/closed-positions", tags=["followed_accounts"])
def followed_accounts_closed_positions(
    wallet: str = Query(..., description="钱包地址 0x..."),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    sort_by: str = Query(default="end_time", description="排序字段 end_time/profit"),
    sort_dir: str = Query(default="desc", description="排序方向 asc/desc"),
):
    """从本地数据库查询指定账号的结束持仓。"""
    try:
        from src.utils.database import Database

        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        sort_field = {"end_time": "timestamp", "profit": "realized_pnl"}.get(
            str(sort_by or "").strip().lower(),
            "timestamp",
        )
        data = Database().list_leaderboard_user_closed_positions(
            wallet,
            limit=limit,
            offset=offset,
            sort_by=sort_field,
            sort_dir=sort_dir,
        )
        return {"code": 0, "data": data}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/followed-accounts/activity", tags=["followed_accounts"])
def followed_accounts_activity(
    wallet: str = Query(..., description="钱包地址 0x..."),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """从本地聚合表查询指定账号的交易仓位汇总。"""
    try:
        from src.utils.database import Database

        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        db = Database()
        data = db.list_leaderboard_user_activity_aggregates(
            wallet,
            limit=limit,
            offset=offset,
        )
        bundle = db.get_leaderboard_user_activity_aggregate_bundle(
            wallet,
            include_positions=False,
        )
        return {
            "code": 0,
            "data": data,
            "mode": "aggregated",
            "data_source": "activity_aggregate",
            "history_complete": bool(bundle.get("history_complete")),
            "total": int(bundle.get("aggregate_count") or 0),
            "summary": bundle.get("totals") or {},
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/followed-accounts/raw-activity", tags=["followed_accounts"])
def followed_accounts_raw_activity(
    wallet: str = Query(..., description="钱包地址 0x..."),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """直接查询 Polymarket /activity 原始交易流水（TRADE/REDEEM），支持分页。"""
    try:
        from webapp.jobs.leaderboard_user_history_sync import PolymarketHistoryApi

        wallet = (wallet or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        api = PolymarketHistoryApi()
        rows = api.get_activity(
            wallet,
            {
                "sortBy": "TIMESTAMP",
                "sortDirection": "DESC",
                "limit": limit,
                "offset": offset,
            },
        )
        return {
            "code": 0,
            "data": rows or [],
            "mode": "raw",
            "data_source": "polymarket_activity",
            "limit": limit,
            "offset": offset,
        }
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/followed-accounts/market-slug", tags=["followed_accounts"])
def followed_accounts_market_slug(
    condition_id: str = Query(..., description="Polymarket condition id（activity 记录中的 condition_id）"),
):
    """按 condition_id 查 gamma-api 拿市场 slug，用于跳转 Polymarket 盘口页。

    带进程内内存缓存（最多 500 条），避免重复请求外部接口。
    """
    condition_id = (condition_id or "").strip()
    if not condition_id:
        return {"code": 0, "data": {"condition_id": "", "slug": ""}}
    if condition_id in _condition_slug_cache:
        return {"code": 0, "data": {"condition_id": condition_id, "slug": _condition_slug_cache[condition_id]}}
    try:
        resp = requests.get(
            GAMMA_MARKETS_API,
            params={"condition_ids": condition_id},
            timeout=(5.0, 8.0),
        )
        resp.raise_for_status()
        payload = resp.json()
        markets = payload if isinstance(payload, list) else []
        slug = str(markets[0].get("slug") or "") if markets else ""
        if len(_condition_slug_cache) >= _CONDITION_SLUG_CACHE_MAX:
            _condition_slug_cache.clear()
        _condition_slug_cache[condition_id] = slug
        return {"code": 0, "data": {"condition_id": condition_id, "slug": slug}}
    except Exception as e:
        print(f"  [market-slug] 查询失败 {condition_id}: {e}")
        return {"code": 0, "data": {"condition_id": condition_id, "slug": ""}, "error": str(e)}


@router.get("/api/followed-accounts/pnl", tags=["followed_accounts"])
def followed_accounts_pnl(
    wallet: str = Query(..., description="钱包地址 0x..."),
    interval: str = Query(default="all", description="1d/1w/1m/1y/ytd/all"),
    fidelity: str = Query(default="1d", description="1h/1d 等"),
):
    """查询指定账号的 Polymarket 累计盈亏曲线，优先使用本地缓存。"""
    try:
        wallet = (wallet or "").strip().lower()
        if not wallet.lower().startswith("0x"):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址格式无效"})
        interval, fidelity = normalize_interval(interval, fidelity)
        record = get_or_fetch_account_pnl(
            wallet,
            interval=interval,
            fidelity=fidelity,
            prefer_cached=True,
        )
        return {"code": 0, "data": record.get("points") or [], "source": record.get("source", "cache")}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.get("/api/followed-accounts/profile-stats", tags=["followed_accounts"])
def followed_accounts_profile_stats(
    wallet: str = Query(default="", description="钱包地址 0x..."),
    user_name: str = Query(default="", description="用户名，如 penisya"),
):
    """实时拉取 Polymarket 中文用户页五个统计指标（持仓价值/总盈亏/交易量/最高赢利/总预测）。

    优先使用 user_name；未提供时用 wallet 反查关注表中的 user_name。
    """
    try:
        from scripts.collect_leaderboard import fetch_profile_stats
        from src.utils.database import Database

        name = (user_name or "").strip().lstrip("@")
        target_wallet = (wallet or "").strip().lower()
        db = Database()
        # 1) 有钱包地址 → polynode-trader 接口
        if target_wallet:
            stats = fetch_profile_stats(target_wallet)
            return {"code": 0, "data": stats, "user_name": stats.get("user_name") or name}
        # 2) 只有用户名 → 反查关注表找钱包地址，找不到再走旧 HTML 解析
        if name:
            for acc in (db.list_followed_accounts(limit=1000) or {}).get("items", []):
                acc_name = (acc.get("user_name") or "").strip().lstrip("@")
                if acc_name and acc_name.lower() == name.lower():
                    target_wallet = (acc.get("proxy_wallet") or acc.get("wallet") or "").strip().lower()
                    break
            if target_wallet:
                stats = fetch_profile_stats(target_wallet)
                return {"code": 0, "data": stats, "user_name": stats.get("user_name") or name}
            # 关注表中无该用户名 → 无法解析地址，返回全 0 默认（不再走 HTML 解析）
            return {"code": 0, "data": fetch_profile_stats(""), "user_name": name}
        return JSONResponse(status_code=400, content={"code": 1, "msg": "缺少用户名 user_name 或钱包地址 wallet"})
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


@router.post("/api/followed-accounts/positions/meta", tags=["followed_accounts"])
def followed_accounts_positions_meta(payload: Dict[str, Any] = Body(...)): 
    """按市场 slug 批量补齐持仓市场静态信息，如事件开始时间、图标等。"""
    try:
        from src.utils.database import Database

        slugs = payload.get("slugs") or []
        if not isinstance(slugs, list):
            return JSONResponse(status_code=400, content={"code": 1, "msg": "slugs 必须是数组"})
        slugs = [str(x or "").strip() for x in slugs if str(x or "").strip()]
        if len(slugs) > 20:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "单次最多查询 20 个市场"})

        db = Database()
        meta_map = _load_position_market_meta_batch(db, slugs)
        return {"code": 0, "data": meta_map}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})


def _preserve_or_mark_tracker_tags(db, wallet: str, entry: Dict[str, Any], marker: str = "关注账号") -> Dict[str, Any]:
    """非排行榜采集路径写库前的标签保护。

    跟单账号追踪列表只展示带「排行」标签的行（stats.get_leaderboard_trackers 已按
    tracker_tags LIKE '%排行%' 过滤）。关注账号刷新 / 手动查询走 collect_single_account，
    采集结果不带 tracker_tags，直接写库会：
      1) 新增无标签行（关注账号占满列表）；
      2) ON CONFLICT 更新时把当天已有的排行榜行标签覆盖为空。
    这里在写库前处理：
      - 若当天已存在带排行标签的行（该账号同时是排行榜入选账号）→ 保留原标签；
      - 否则给无标签的新行打上来源标记（关注账号 / 手动查询），使其不进入排行榜列表。
    """
    from scripts.collect_leaderboard import beijing_today

    today = beijing_today()
    existing = db.get_leaderboard_tracker(wallet, today)
    existing_tags = str((existing or {}).get("tracker_tags") or "").strip()
    if existing_tags:
        entry["tracker_tags"] = existing_tags
    elif not str(entry.get("tracker_tags") or "").strip():
        entry["tracker_tags"] = marker
    return entry


def refresh_followed_account_once(wallet: str) -> Dict[str, Any]:
    """刷新单个关注账号，供接口与批量定时任务共用。"""
    lock_acquired = False
    wallet = (wallet or "").strip().lower()
    try:
        from scripts.collect_leaderboard import (
            _fetch_position_value,
            apply_local_activity_and_pnl_metrics,
            collect_single_account,
        )
        from src.utils.database import Database

        db = Database()
        if not wallet.startswith("0x"):
            return {"code": 1, "http_status": 400, "msg": "钱包地址格式无效"}

        with _followed_account_refresh_lock:
            if wallet in _followed_account_refresh_wallets:
                return {
                    "code": 0,
                    "msg": "该账号正在刷新，已忽略重复请求",
                    "data": {"wallet": wallet, "ignored": True},
                }
            _followed_account_refresh_wallets.add(wallet)
            lock_acquired = True

        followed = db.get_followed_account(wallet)
        if not followed:
            return {"code": 1, "http_status": 404, "msg": "未找到该关注账号"}

        entry = collect_single_account(wallet)
        if entry is None:
            return {"code": 1, "http_status": 500, "msg": "刷新账号数据失败"}

        from webapp.services.account_activity_roi import (
            apply_metric_rois_to_metrics,
            apply_metric_rois_to_snapshot,
            apply_roi_snapshot_to_metrics,
            sync_and_calculate_wallet_activity_rois,
        )

        roi_sync = sync_and_calculate_wallet_activity_rois(db, wallet)
        entry = apply_roi_snapshot_to_metrics(entry, roi_sync.get("roi"))
        entry = apply_local_activity_and_pnl_metrics(db, entry)
        # 本地指标覆盖后，ROI 必须按最终保存的投资金额和收益金额重算。
        entry = apply_metric_rois_to_metrics(entry)
        snapshot = apply_metric_rois_to_snapshot(
            db.get_leaderboard_user_roi_snapshot(wallet),
            entry,
        )
        if snapshot:
            db.upsert_leaderboard_user_roi_snapshot(snapshot)

        if not entry.get("user_name") and followed.get("user_name"):
            entry["user_name"] = followed.get("user_name", "")
        if (not entry.get("position_value")) and wallet:
            entry["position_value"] = _fetch_position_value(wallet)

        # 保留当天已有排行榜标签（若该账号同时入选排行榜），否则标记为关注账号来源，
        # 避免 18:00 关注账号刷新把跟单账号追踪列表污染成关注账号列表。
        _preserve_or_mark_tracker_tags(db, wallet, entry, marker="关注账号")
        write_result = db.upsert_leaderboard_trackers([entry])
        if write_result.get("total", 0) <= 0:
            return {"code": 1, "http_status": 500, "msg": "保存刷新数据失败"}

        ok = db.update_followed_account_refresh_info(
            wallet,
            user_name=entry.get("user_name", ""),
            x_username=entry.get("x_username", ""),
            profile_image=entry.get("profile_image", ""),
        )
        if not ok:
            return {"code": 1, "http_status": 500, "msg": "更新关注账号刷新时间失败"}

        score_update = _update_local_pnl_and_score(db, wallet, entry)
        record = db.get_leaderboard_tracker(wallet) or entry
        record = apply_roi_snapshot_to_metrics(
            record,
            db.get_leaderboard_user_roi_snapshot(wallet),
        )
        return {
            "code": 0,
            "msg": "账号已刷新",
            "data": {
                "wallet": wallet,
                "record": _fmt_leaderboard_record(record),
                "score_update": score_update,
                "roi_sync": roi_sync.get("sync") or {},
            },
        }
    except Exception as e:
        traceback.print_exc()
        return {"code": 1, "http_status": 500, "msg": str(e)}
    finally:
        if lock_acquired:
            with _followed_account_refresh_lock:
                _followed_account_refresh_wallets.discard(wallet)


@router.post("/api/leaderboard-tracker/query-account", tags=["leaderboard_tracker"])
def leaderboard_tracker_query_account(
    wallet: str = Query(..., description="钱包地址 0x..."),
    data_date: str = Query(default="", description="采集日期 YYYY-MM-DD，为空则查最新"),
):
    """查询单个账号的最新数据

    数据库中不存在该账号时，自动调用采集接口获取数据并保存到数据库。
    """
    try:
        from scripts.collect_leaderboard import (
            apply_local_activity_and_pnl_metrics,
            beijing_today,
            collect_single_account,
        )
        from src.utils.database import Database

        db = Database()
        wallet = (wallet or "").strip().lower()

        if not wallet.startswith("0x"):
            return JSONResponse(status_code=400, content={
                "code": 1, "msg": "钱包地址格式无效，应以 0x 开头",
            })

        # 1. 先查数据库
        record = db.get_leaderboard_tracker(wallet, data_date)
        if record:
            from webapp.services.account_activity_roi import apply_roi_snapshot_to_metrics

            record = apply_roi_snapshot_to_metrics(
                record,
                db.get_leaderboard_user_roi_snapshot(wallet, data_date),
            )
            return {"code": 0, "data": _fmt_leaderboard_record(record), "source": "db"}

        # 2. 不存在则采集
        entry = collect_single_account(wallet)
        if entry is None:
            return JSONResponse(status_code=500, content={
                "code": 1, "msg": "采集数据失败，请检查网络连接",
            })

        from webapp.services.account_activity_roi import (
            apply_roi_snapshot_to_metrics,
            sync_and_calculate_wallet_activity_rois,
        )

        roi_sync = sync_and_calculate_wallet_activity_rois(db, wallet)
        entry = apply_roi_snapshot_to_metrics(entry, roi_sync.get("roi"))
        entry = apply_local_activity_and_pnl_metrics(db, entry)

        # 3. 写入数据库（保留当天已有排行标签，否则标记为手动查询来源）
        _preserve_or_mark_tracker_tags(db, wallet, entry, marker="手动查询")
        db.insert_leaderboard_trackers([entry])
        _update_local_pnl_and_score(db, wallet, entry)

        # 4. 从数据库重新查询（确保返回格式一致）
        today = beijing_today()
        record = db.get_leaderboard_tracker(wallet, today)
        if record:
            record = apply_roi_snapshot_to_metrics(
                record,
                db.get_leaderboard_user_roi_snapshot(wallet, today),
            )
            return {"code": 0, "data": _fmt_leaderboard_record(record), "source": "api"}
        # 兜底返回 entry
        entry["data_date"] = today
        return {"code": 0, "data": _fmt_leaderboard_record(entry), "source": "api"}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(e)})
