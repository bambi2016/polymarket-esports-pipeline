"""任意 Polymarket 钱包的异步用户诊断接口。"""

from __future__ import annotations

import asyncio
import re
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse
from typing import Any, Dict, List

import requests
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.utils.database import Database
from src.utils.external_apis import DATA_POSITIONS_API
from webapp.services.account_activity_roi import (
    calculate_wallet_activity_roi_range,
    sync_and_calculate_wallet_activity_rois,
)
from webapp.services.account_pnl import get_or_fetch_account_pnl

router = APIRouter()
templates = None


def init(_templates):
    """注入 Jinja2 模板对象（由 webapp.main 启动时调用）。"""
    global templates
    templates = _templates


_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="user-diagnostic")
_TASK_LOCK = threading.Lock()
_TASKS: Dict[str, Dict[str, Any]] = {}
_TASK_LIMIT = 200

# Polymarket data-api /positions 分页规则：
# - limit 最大 500（默认 100），offset 从 0 开始递增翻页；
# - 响应为纯数组，没有 total/next 字段，翻页终止条件 = 返回长度 < limit 或空数组；
# - offset 上限约 10000，超过会返回空或报错，做上限保护避免死循环；
# - user 参数只支持单用户，批量查询需按钱包循环请求。
_POSITIONS_LIMIT_MAX = 500
_POSITIONS_OFFSET_MAX = 10000
_POSITIONS_REQUEST_TIMEOUT = (5.0, 10.0)  # (连接, 读取) 秒，代理挂起时快速失败


class DiagnosticWalletRequest(BaseModel):
    """用户诊断输入；支持钱包地址或 Polymarket profile URL。"""
    wallet: str = Field(..., min_length=1, description="钱包地址或 Polymarket profile URL")


class RoiDiagnosticRequest(DiagnosticWalletRequest):
    """ROI 诊断请求，时间为北京时间的分钟级输入。"""
    start_date: str = Field(..., min_length=10, description="开始时间 YYYY-MM-DDTHH:mm")
    end_date: str = Field(..., min_length=10, description="结束时间 YYYY-MM-DDTHH:mm")


class BatchPositionsRequest(BaseModel):
    """批量生效持仓查询请求；wallets 支持逗号/中文逗号/空白/换行分隔。"""
    wallets: str = Field(..., min_length=1, description="逗号或换行分隔的钱包地址列表")


def normalize_diagnostic_wallet(value: str) -> str:
    """把钱包地址或 Polymarket 用户主页 URL 统一为合法钱包地址。"""
    text = str(value or "").strip()
    candidate = text
    if "://" in text:
        parsed = urlparse(text)
        if parsed.netloc.lower() not in {"polymarket.com", "www.polymarket.com"}:
            raise ValueError("仅支持 polymarket.com 用户主页链接")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2 or parts[0].lower() != "profile":
            raise ValueError("Polymarket 链接必须是 /profile/<钱包地址>")
        candidate = parts[1]
    candidate = candidate.strip().rstrip("/").lower()
    if not _WALLET_RE.fullmatch(candidate):
        raise ValueError("钱包地址格式无效，应为 0x 开头的 40 位十六进制地址")
    return candidate


def _parse_date_range(start_date: str, end_date: str) -> tuple[int, int]:
    """把北京时间的分钟级输入转换为 Unix 秒区间，兼容旧日期输入。"""
    from zoneinfo import ZoneInfo

    start_text = str(start_date or "").strip()
    end_text = str(end_date or "").strip()
    formats = ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d")
    try:
        def parse(value: str, is_end: bool = False) -> tuple[datetime, bool]:
            for date_format in formats:
                try:
                    parsed = datetime.strptime(value, date_format)
                    date_only = date_format == "%Y-%m-%d"
                    if date_only:
                        parsed = parsed.replace(hour=23 if is_end else 0, minute=59 if is_end else 0, second=59 if is_end else 0)
                    return parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai")), date_only
                except ValueError:
                    continue
            raise ValueError

        start, _ = parse(start_text)
        end, end_date_only = parse(end_text, is_end=True)
    except ValueError as exc:
        raise ValueError("开始时间和结束时间必须是 YYYY-MM-DDTHH:mm") from exc
    if end < start:
        raise ValueError("结束时间不能早于开始时间")
    # 结束时间精确到用户选择的分钟末尾；旧的纯日期输入已经是当天末秒。
    end_timestamp = int(end.timestamp()) if end_date_only else int(end.timestamp()) + 59
    return int(start.timestamp()), end_timestamp


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat()


def _trim_tasks() -> None:
    if len(_TASKS) <= _TASK_LIMIT:
        return
    finished = [
        (key, value) for key, value in _TASKS.items()
        if value.get("status") in {"done", "error"}
    ]
    finished.sort(key=lambda item: item[1].get("finished_at") or "")
    for key, _ in finished[: max(0, len(_TASKS) - _TASK_LIMIT)]:
        _TASKS.pop(key, None)


def _create_task(kind: str, wallet: str, callback: Any) -> str:
    run_id = uuid.uuid4().hex
    task = {
        "run_id": run_id,
        "kind": kind,
        "wallet": wallet,
        "status": "running",
        "result": None,
        "error_msg": None,
        "started_at": _now_text(),
        "finished_at": None,
    }
    with _TASK_LOCK:
        _TASKS[run_id] = task
        _trim_tasks()
    _EXECUTOR.submit(_run_task, run_id, callback)
    return run_id


def _run_task(run_id: str, callback) -> None:
    try:
        result = callback()
        task = _get_task(run_id)
        if task and task.get("kind") == "roi":
            Database().save_user_diagnostic_roi_run(
                run_id,
                task["wallet"],
                int(result.get("start_timestamp") or 0),
                int(result.get("end_timestamp") or 0),
                result,
            )
        with _TASK_LOCK:
            task = _TASKS.get(run_id)
            if task:
                task["status"] = "done"
                task["result"] = result
                task["finished_at"] = _now_text()
    except Exception as exc:
        traceback.print_exc()
        with _TASK_LOCK:
            task = _TASKS.get(run_id)
            if task:
                task["status"] = "error"
                task["error_msg"] = str(exc)
                task["finished_at"] = _now_text()


def _get_task(run_id: str) -> Dict[str, Any] | None:
    with _TASK_LOCK:
        task = _TASKS.get(str(run_id or ""))
        return dict(task) if task else None


def _overview(wallet: str) -> Dict[str, Any]:
    """后台读取曲线和当前持仓，供诊断弹窗首次展示。"""
    from scripts.collect_leaderboard import _fetch_active_positions

    database = Database()
    pnl = get_or_fetch_account_pnl(wallet, interval="all", fidelity="1d", prefer_cached=True, db=database)
    positions = _fetch_active_positions(wallet)
    return {
        "proxy_wallet": wallet,
        "pnl": pnl.get("points") or [],
        "pnl_source": pnl.get("source", "api"),
        "positions": positions or [],
        "loaded_at": _now_text(),
    }


def _fetch_positions_paginated(
    proxy_wallet: str,
    *,
    size_threshold: float = 0.1,
    redeemable: bool = False,
    sort_by: str = "CURRENT",
    sort_direction: str = "DESC",
    retries: int = 1,
) -> List[Dict]:
    """分页拉取用户在 Polymarket 的生效持仓（防止 limit 截断导致数据缺失）。

    /positions 接口分页规则：
    - limit 最大 500，offset 从 0 开始递增翻页；
    - 响应为纯数组、无 total/next 字段，翻页终止条件 = 返回长度 < limit 或空数组；
    - offset 上限约 10000，超出会返回空或报错，做上限保护避免死循环；
    - user 只支持单用户，批量查询由调用方按钱包循环。
    """
    seen: Dict[str, Dict] = {}
    limit = _POSITIONS_LIMIT_MAX
    for offset in range(0, _POSITIONS_OFFSET_MAX + 1, limit):
        params = {
            "user": proxy_wallet,
            "limit": limit,
            "offset": offset,
            "sortBy": sort_by,
            "sortDirection": sort_direction,
            "sizeThreshold": size_threshold,
            "redeemable": "true" if redeemable else "false",
        }
        data = None
        for attempt in range(1, retries + 1):
            try:
                resp = requests.get(
                    DATA_POSITIONS_API,
                    params=params,
                    timeout=_POSITIONS_REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                data = resp.json()
                break
            except Exception:
                if attempt < retries:
                    time.sleep(1.0 * attempt)
                    continue
                raise
        if not isinstance(data, list):
            break
        for position in data:
            asset = position.get("asset") or position.get("conditionId")
            if asset and asset not in seen:
                seen[asset] = position
        if len(data) < limit:
            break
    return list(seen.values())


def _query_batch_positions(wallet: str) -> Dict[str, Any]:
    """单个钱包的批量持仓查询；单个钱包失败不影响其他钱包。"""
    try:
        positions = _fetch_positions_paginated(wallet)
        total_value = 0.0
        for position in positions:
            try:
                total_value += float(
                    position.get("currentValue")
                    or position.get("current_value")
                    or position.get("value")
                    or 0
                )
            except (TypeError, ValueError):
                continue
        return {
            "wallet": wallet,
            "positions": positions,
            "count": len(positions),
            "total_value": round(total_value, 2),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - 单个钱包失败不阻断批量
        return {
            "wallet": wallet,
            "positions": [],
            "count": 0,
            "total_value": 0.0,
            "error": str(exc)[:300],
        }


@router.get("/positions-batch", tags=["user_diagnostic"])
def positions_batch_page(request: Request):
    """批量持仓查询独立页面（从顶栏“批量持仓查询”按钮新窗口打开）。"""
    return templates.TemplateResponse(
        request=request,
        name="positions_batch.html",
        context={"active_page": ""},
    )


@router.post("/api/user-diagnostic/positions-batch", tags=["user_diagnostic"])
async def batch_positions(payload: BatchPositionsRequest):
    """批量查询多个钱包的生效持仓（直接调 Polymarket /positions，按钱包循环 + 翻页）。"""
    raw = [part.strip() for part in re.split(r"[,，\s]+", payload.wallets) if part.strip()]
    wallets: List[str] = []
    seen: set[str] = set()
    for part in raw:
        try:
            wallet = normalize_diagnostic_wallet(part)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"code": 1, "msg": f"{part}: {exc}"})
        if wallet not in seen:
            seen.add(wallet)
            wallets.append(wallet)
    if not wallets:
        return JSONResponse(status_code=400, content={"code": 1, "msg": "未提供有效的钱包地址"})

    futures = [_EXECUTOR.submit(_query_batch_positions, wallet) for wallet in wallets]
    await asyncio.gather(*(asyncio.wrap_future(f) for f in futures))
    results = [f.result() for f in futures]
    return {"code": 0, "data": {"wallets": results}}


@router.post("/api/user-diagnostic/overview", tags=["user_diagnostic"])
def start_user_diagnostic(payload: DiagnosticWalletRequest):
    """异步加载指定钱包的盈亏曲线和生效持仓。"""
    try:
        wallet = normalize_diagnostic_wallet(payload.wallet)
        run_id = _create_task("overview", wallet, lambda: _overview(wallet))
        return {"code": 0, "run_id": run_id, "wallet": wallet}
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(exc)})


@router.post("/api/user-diagnostic/roi", tags=["user_diagnostic"])
def start_roi_diagnostic(payload: RoiDiagnosticRequest):
    """异步同步 Activity 并计算指定日期区间 ROI。"""
    try:
        wallet = normalize_diagnostic_wallet(payload.wallet)
        start, end = _parse_date_range(payload.start_date, payload.end_date)

        def calculate():
            database = Database()
            # 先走系统唯一的增量同步入口，再执行自定义区间 FIFO 计算。
            # 前端日期同时作为 Polymarket /activity 的拉取窗口（闭区间），
            # 确保区间 ROI 有对应的原始流水可算。
            sync_and_calculate_wallet_activity_rois(
                database,
                wallet,
                activity_start_timestamp=start,
                activity_end_timestamp=end,
            )
            return calculate_wallet_activity_roi_range(
                database,
                wallet,
                start_timestamp=start,
                end_timestamp=end,
                save_snapshot=False,
            )

        run_id = _create_task("roi", wallet, calculate)
        return {
            "code": 0,
            "run_id": run_id,
            "wallet": wallet,
            "start_date": payload.start_date,
            "end_date": payload.end_date,
        }
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(exc)})


@router.get("/api/user-diagnostic/status/{run_id}", tags=["user_diagnostic"])
def user_diagnostic_status(run_id: str):
    """查询用户诊断后台任务状态。"""
    task = _get_task(run_id)
    if not task:
        return JSONResponse(status_code=404, content={"code": 1, "msg": "诊断任务不存在或已过期"})
    return {"code": 0, "data": task}
