"""统一计算 Polymarket 账号的本地 Activity 小时现金流 ROI。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional


ROI_DATA_SOURCE = "activity_hourly_cashflow"
SNAPSHOT_TIMEZONE = ZoneInfo("Asia/Shanghai")
RECENT_TRADES_ROI_SETTING_KEY = "account_lists.recent_trades_roi_n"
DEFAULT_RECENT_TRADES_ROI_N = 30
MIN_RECENT_TRADES_ROI_N = 1
MAX_RECENT_TRADES_ROI_N = 700
_PERIOD_HOURS = {
    "day": 24,
    "week": 168,
    "month": 720,
}


def normalize_recent_trades_roi_n(value: Any) -> int:
    """校验最近 N 单配置，统一限制为 1-700 的整数。"""
    try:
        text = str(value).strip()
        if not text or not text.isdigit():
            raise ValueError
        number = int(text)
    except (TypeError, ValueError):
        raise ValueError("最近交易 ROI 单数必须是 1-700 的整数")
    if number < MIN_RECENT_TRADES_ROI_N or number > MAX_RECENT_TRADES_ROI_N:
        raise ValueError("最近交易 ROI 单数必须是 1-700 的整数")
    return number


def get_recent_trades_roi_n(admin_store=None) -> int:
    """读取共享配置；配置库不可用或配置缺失时使用默认值。"""
    try:
        if admin_store is None:
            from webapp.services.admin_store import AdminStore
            from webapp.settings import ADMIN_DB_PATH

            admin_store = AdminStore(db_path=ADMIN_DB_PATH)
        raw = admin_store.get_app_setting(
            RECENT_TRADES_ROI_SETTING_KEY,
            str(DEFAULT_RECENT_TRADES_ROI_N),
        )
        return normalize_recent_trades_roi_n(raw)
    except Exception:
        return DEFAULT_RECENT_TRADES_ROI_N


def _cashflow_micros(totals: Dict[str, int]) -> int:
    buy = int(totals.get("buy_usdc_micros") or 0)
    inflow = sum(
        int(totals.get(field) or 0)
        for field in (
            "sell_usdc_micros",
            "redeem_usdc_micros",
            "maker_rebate_usdc_micros",
            "taker_rebate_usdc_micros",
            "reward_usdc_micros",
            "referral_reward_usdc_micros",
        )
    )
    return inflow - buy


def _cashflow_roi(totals: Dict[str, int]) -> Optional[float]:
    buy = int(totals.get("buy_usdc_micros") or 0)
    return None if buy <= 0 else _cashflow_micros(totals) / buy


def _window_complete(
    state: Dict[str, Any],
    *,
    start_hour: Optional[int],
    as_of_timestamp: int,
) -> bool:
    if int(state.get("checked_through_timestamp") or 0) < as_of_timestamp:
        return False
    backfill_complete = bool(state.get("backfill_complete"))
    if start_hour is None:
        return backfill_complete and not bool(state.get("history_truncated"))
    oldest = int(state.get("oldest_covered_timestamp") or 0)
    return backfill_complete or (oldest > 0 and oldest <= start_hour)


def calculate_wallet_activity_rois(
    db,
    proxy_wallet: str,
    *,
    as_of_timestamp: Optional[int] = None,
    save_snapshot: bool = False,
    recent_trades_roi_n: Optional[int] = None,
) -> Dict[str, Any]:
    """只读本地聚合，计算日、周、月、全部和最近 N 单现金流 ROI。"""
    wallet = str(proxy_wallet or "").strip().lower()
    if not wallet:
        raise ValueError("钱包地址不能为空")
    as_of = int(time.time()) if as_of_timestamp is None else int(as_of_timestamp)
    recent_n = (
        get_recent_trades_roi_n()
        if recent_trades_roi_n is None
        else normalize_recent_trades_roi_n(recent_trades_roi_n)
    )
    end_hour = (max(0, as_of) // 3600) * 3600
    state = db.get_leaderboard_user_activity_hourly_sync_state(wallet)

    result: Dict[str, Any] = {
        "proxy_wallet": wallet,
        "roi_data_source": ROI_DATA_SOURCE,
        "roi_as_of": datetime.fromtimestamp(as_of, tz=timezone.utc).isoformat(),
        "as_of_timestamp": as_of,
        "ignored_activity_count": 0,
        "periods": {},
        "recent_trades_roi_n": recent_n,
    }
    for period, hours in _PERIOD_HOURS.items():
        start_hour = end_hour - (hours - 1) * 3600
        totals = db.get_leaderboard_user_activity_hourly_totals(
            wallet,
            start_hour=start_hour,
            end_hour=end_hour,
        )
        roi = _cashflow_roi(totals)
        complete = _window_complete(
            state,
            start_hour=start_hour,
            as_of_timestamp=as_of,
        )
        result[f"{period}_roi"] = roi
        result[f"{period}_complete"] = complete
        result[f"{period}_calculable"] = roi is not None
        result["ignored_activity_count"] += int(totals.get("ignored_count") or 0)
        result["periods"][period] = {
            "hours": hours,
            "start_hour": start_hour,
            "end_hour": end_hour,
            "roi": roi,
            "complete": complete,
            "calculable": roi is not None,
            "buy_usdc_micros": int(totals.get("buy_usdc_micros") or 0),
            "cashflow_usdc_micros": _cashflow_micros(totals),
            "ignored_count": int(totals.get("ignored_count") or 0),
        }

    all_totals = db.get_leaderboard_user_activity_hourly_totals(
        wallet,
        end_hour=end_hour,
    )
    all_roi = _cashflow_roi(all_totals)
    all_complete = _window_complete(
        state,
        start_hour=None,
        as_of_timestamp=as_of,
    )
    result.update({
        "all_roi": all_roi,
        "all_complete": all_complete,
        "all_calculable": all_roi is not None,
        "history_complete": all_complete,
    })
    result["periods"]["all"] = {
        "hours": None,
        "start_hour": None,
        "end_hour": end_hour,
        "roi": all_roi,
        "complete": all_complete,
        "calculable": all_roi is not None,
        "buy_usdc_micros": int(all_totals.get("buy_usdc_micros") or 0),
        "cashflow_usdc_micros": _cashflow_micros(all_totals),
        "ignored_count": int(all_totals.get("ignored_count") or 0),
    }
    result["ignored_activity_count"] = int(all_totals.get("ignored_count") or 0)

    recent_trades = db.calculate_recent_trades_roi(wallet, recent_n)
    result.update(recent_trades)

    if save_snapshot:
        save_wallet_roi_snapshot(db, result)
    return result


def save_wallet_roi_snapshot(db, roi_result: Dict[str, Any]) -> Dict[str, Any]:
    as_of = int(roi_result.get("as_of_timestamp") or 0)
    snapshot = {
        "proxy_wallet": str(roi_result.get("proxy_wallet") or "").lower(),
        # leaderboard_trackers.data_date uses Beijing dates, so snapshots must
        # use the same date boundary even though the ROI buckets themselves are UTC.
        "data_date": datetime.fromtimestamp(as_of, tz=SNAPSHOT_TIMEZONE).date().isoformat(),
        "as_of_timestamp": as_of,
        "roi_data_source": ROI_DATA_SOURCE,
        "recent_trades_roi_n": int(
            roi_result.get("recent_trades_roi_n") or DEFAULT_RECENT_TRADES_ROI_N
        ),
        "recent_trades_roi": roi_result.get("recent_trades_roi"),
        "recent_trades_count": int(roi_result.get("recent_trades_count") or 0),
        "recent_trades_invested": int(roi_result.get("recent_trades_invested") or 0),
        "recent_trades_returned": int(roi_result.get("recent_trades_returned") or 0),
        "recent_trades_profit": int(roi_result.get("recent_trades_profit") or 0),
    }
    for period in ("day", "week", "month", "all"):
        snapshot[f"{period}_roi"] = roi_result.get(f"{period}_roi")
        snapshot[f"{period}_complete"] = bool(roi_result.get(f"{period}_complete"))
        snapshot[f"{period}_calculable"] = bool(roi_result.get(f"{period}_calculable"))
    db.upsert_leaderboard_user_roi_snapshot(snapshot)
    return snapshot


def sync_and_calculate_wallet_activity_rois(
    db,
    proxy_wallet: str,
    *,
    api=None,
    as_of_timestamp: Optional[int] = None,
    activity_limit: int = 100000,
    closed_position_limit: int = 20000,
) -> Dict[str, Any]:
    """同步一个钱包后计算并保存 ROI；同钱包锁由同步任务统一管理。"""
    from webapp.jobs.leaderboard_user_history_sync import PolymarketHistoryApi, _sync_wallet

    as_of = int(time.time()) if as_of_timestamp is None else int(as_of_timestamp)
    sync_result = _sync_wallet(
        db,
        api or PolymarketHistoryApi(),
        str(proxy_wallet or "").strip().lower(),
        activity_limit=activity_limit,
        closed_position_limit=closed_position_limit,
        now_timestamp=as_of,
    )
    if sync_result.get("errors"):
        raise RuntimeError("历史数据增量同步失败：" + "；".join(sync_result["errors"]))
    roi_result = sync_result.get("roi")
    if roi_result is None:
        roi_result = calculate_wallet_activity_rois(
            db,
            proxy_wallet,
            as_of_timestamp=as_of,
            save_snapshot=True,
        )
    return {"sync": sync_result, "roi": roi_result}


def apply_activity_rois_to_recent_stats(
    recent_stats: Dict[str, Any],
    roi_result: Dict[str, Any],
) -> Dict[str, Any]:
    """只替换 ROI；窗口投资、收益和结算持仓量继续沿用旧口径。"""
    merged = dict(recent_stats or {})
    merged["recent_24h_roi"] = roi_result.get("day_roi")
    merged["recent_week_roi"] = roi_result.get("week_roi")
    merged["recent_month_roi"] = roi_result.get("month_roi")
    return merged


def apply_roi_snapshot_to_metrics(
    metrics: Dict[str, Any],
    snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    merged = dict(metrics or {})
    if not snapshot:
        for period in ("day", "week", "month", "all"):
            merged[f"{period}_roi"] = None
            merged[f"{period}_roi_complete"] = False
            merged[f"{period}_roi_calculable"] = False
        merged["recent_trades_roi_n"] = DEFAULT_RECENT_TRADES_ROI_N
        merged["recent_trades_roi"] = None
        merged["recent_trades_count"] = 0
        merged["recent_trades_invested"] = 0
        merged["recent_trades_returned"] = 0
        merged["recent_trades_profit"] = 0
        merged["roi_data_source"] = ROI_DATA_SOURCE
        merged["roi_as_of"] = None
        merged["roi_history_complete"] = False
        return merged
    for period in ("day", "week", "month", "all"):
        merged[f"{period}_roi"] = snapshot.get(f"{period}_roi")
        merged[f"{period}_roi_complete"] = bool(snapshot.get(f"{period}_complete"))
        merged[f"{period}_roi_calculable"] = bool(snapshot.get(f"{period}_calculable"))
    merged["recent_trades_roi_n"] = int(
        snapshot.get("recent_trades_roi_n") or DEFAULT_RECENT_TRADES_ROI_N
    )
    merged["recent_trades_roi"] = snapshot.get("recent_trades_roi")
    merged["recent_trades_count"] = int(snapshot.get("recent_trades_count") or 0)
    merged["recent_trades_invested"] = int(snapshot.get("recent_trades_invested") or 0)
    merged["recent_trades_returned"] = int(snapshot.get("recent_trades_returned") or 0)
    merged["recent_trades_profit"] = int(snapshot.get("recent_trades_profit") or 0)
    merged["roi_data_source"] = str(snapshot.get("roi_data_source") or ROI_DATA_SOURCE)
    merged["roi_as_of"] = int(snapshot.get("as_of_timestamp") or 0)
    merged["roi_history_complete"] = bool(snapshot.get("all_complete"))
    return merged
