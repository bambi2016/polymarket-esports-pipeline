"""任意 Polymarket 钱包的异步用户诊断接口。"""

from __future__ import annotations

import re
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse
from typing import Any, Dict

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.utils.database import Database
from webapp.services.account_activity_roi import (
    calculate_wallet_activity_roi_range,
    sync_and_calculate_wallet_activity_rois,
)
from webapp.services.account_pnl import get_or_fetch_account_pnl

router = APIRouter()
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="user-diagnostic")
_TASK_LOCK = threading.Lock()
_TASKS: Dict[str, Dict[str, Any]] = {}
_TASK_LIMIT = 200


class DiagnosticWalletRequest(BaseModel):
    """用户诊断输入；支持钱包地址或 Polymarket profile URL。"""
    wallet: str = Field(..., min_length=1, description="钱包地址或 Polymarket profile URL")


class RoiDiagnosticRequest(DiagnosticWalletRequest):
    """ROI 诊断请求，时间为北京时间的分钟级输入。"""
    start_date: str = Field(..., min_length=10, description="开始时间 YYYY-MM-DDTHH:mm")
    end_date: str = Field(..., min_length=10, description="结束时间 YYYY-MM-DDTHH:mm")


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


@router.post("/api/user-diagnostic/overview", tags=["user_diagnostic"])
async def start_user_diagnostic(payload: DiagnosticWalletRequest):
    """异步加载指定钱包的盈亏曲线和生效持仓。"""
    try:
        wallet = normalize_diagnostic_wallet(payload.wallet)
        run_id = _create_task("overview", wallet, lambda: _overview(wallet))
        return {"code": 0, "run_id": run_id, "wallet": wallet}
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(exc)})


@router.post("/api/user-diagnostic/roi", tags=["user_diagnostic"])
async def start_roi_diagnostic(payload: RoiDiagnosticRequest):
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
async def user_diagnostic_status(run_id: str):
    """查询用户诊断后台任务状态。"""
    task = _get_task(run_id)
    if not task:
        return JSONResponse(status_code=404, content={"code": 1, "msg": "诊断任务不存在或已过期"})
    return {"code": 0, "data": task}
