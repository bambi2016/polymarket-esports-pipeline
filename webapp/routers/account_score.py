"""账号实时评分接口。"""

import math
from datetime import datetime, timezone
from statistics import pstdev
from typing import Any, Dict, List, Optional

import requests
from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse

from scripts.collect_leaderboard import (
    _compute_core_median_amount,
    _compute_max_trade_amount,
    _fetch_active_positions,
    _fetch_activity_data,
    _fetch_position_value,
    _fetch_user_by_wallet,
    _fetch_user_stats,
)
from src.utils.database import Database
from webapp.services.account_pnl import get_cached_account_pnl

router = APIRouter(tags=["account_score"])

_CLOSED_POSITIONS_API = "https://data-api.polymarket.com/closed-positions"
_HTTP_TIMEOUT = 8


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _linear_score(value: float, bad: float, good: float) -> float:
    if good == bad:
        return 0.0
    return _clamp((value - bad) / (good - bad) * 100.0)


def _log_score(value: float, good: float) -> float:
    value = max(0.0, value)
    good = max(1.0, good)
    return _clamp(math.log1p(value) / math.log1p(good) * 100.0)


def _inverse_score(value: float, good: float, bad: float) -> float:
    if value <= good:
        return 100.0
    if value >= bad:
        return 0.0
    return _clamp((bad - value) / (bad - good) * 100.0)


def _position_buy_value(position: Dict[str, Any]) -> float:
    return _to_float(position.get("totalBought")) * _to_float(position.get("avgPrice"))


def _sum_current_position_value(positions: List[Dict[str, Any]]) -> float:
    return sum(_to_float(p.get("currentValue")) for p in positions)


def _fetch_closed_positions_count(wallet: str) -> Optional[int]:
    try:
        resp = requests.get(
            _CLOSED_POSITIONS_API,
            params={
                "user": wallet,
                "limit": 100,
                "offset": 0,
                "sortBy": "TIMESTAMP",
                "sortDirection": "DESC",
            },
            timeout=_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return len(data)
    except Exception as exc:
        print(f"Fetch closed positions count failed: {wallet} {exc}")
    return None


def _fetch_followed_position_history(wallet: str, limit: int = 30) -> List[Dict[str, Any]]:
    db = Database()
    conn = db._get_conn()
    try:
        rows = conn.execute(
            """
            SELECT position_value, created_at
            FROM followed_position_value_history
            WHERE proxy_wallet = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (wallet.lower(), limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        print(f"Fetch followed position history failed: {wallet} {exc}")
        return []
    finally:
        conn.close()


def _fetch_tracker_roi_history(wallet: str, limit: int = 30) -> List[Dict[str, Any]]:
    db = Database()
    conn = db._get_conn()
    try:
        rows = conn.execute(
            """
            SELECT day_roi, week_roi, month_roi, all_roi, data_date
            FROM leaderboard_trackers
            WHERE proxy_wallet = ?
            ORDER BY data_date DESC, id DESC
            LIMIT ?
            """,
            (wallet.lower(), limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        print(f"Fetch tracker ROI history failed: {wallet} {exc}")
        return []
    finally:
        conn.close()


def _volatility(values: List[float]) -> Optional[float]:
    clean = [v for v in values if v is not None]
    if len(clean) < 3:
        return None
    avg_abs = sum(abs(v) for v in clean) / len(clean)
    if avg_abs <= 0:
        return 0.0
    return pstdev(clean) / avg_abs


def _max_profit_dependency_penalty(max_profit: float, total_profit: float) -> Dict[str, Any]:
    if total_profit <= 0 or max_profit <= 0:
        return {
            "ratio": None,
            "deduction": 0,
            "message": "",
        }
    ratio = max_profit / total_profit
    if ratio <= 0.30:
        deduction = 0
    elif ratio <= 0.50:
        deduction = 3
    elif ratio <= 0.70:
        deduction = 7
    elif ratio <= 0.90:
        deduction = 12
    else:
        deduction = 18
    return {
        "ratio": ratio,
        "deduction": deduction,
        "message": "总盈利过度依赖单笔盈利，持续性评分已下调" if deduction else "",
    }


def _merge_period_metrics(base: Dict[str, Any], wallet: str, fetch_missing: bool = True) -> Dict[str, Any]:
    merged = dict(base or {})
    period_map = {
        "day": ("day_vol", "day_pnl", "day_roi"),
        "week": ("week_vol", "week_pnl", "week_roi"),
        "month": ("month_vol", "month_pnl", "month_roi"),
        "all": ("all_vol", "all_pnl", "all_roi"),
    }
    for period, fields in period_map.items():
        has_local = any(_to_float(merged.get(field)) != 0 for field in fields)
        if has_local or not fetch_missing:
            continue
        try:
            item = _fetch_user_by_wallet(period, wallet) or {}
        except Exception as exc:
            print(f"Fetch leaderboard period failed: {period} {wallet} {exc}")
            item = {}
        if not item:
            continue
        vol = _to_float(item.get("vol"))
        pnl = _to_float(item.get("pnl"))
        roi = pnl / vol if vol else 0.0
        merged[fields[0]] = vol
        merged[fields[1]] = pnl
        merged[fields[2]] = roi
        merged["user_name"] = item.get("userName") or merged.get("user_name", "")
        merged["profile_image"] = item.get("profileImage") or merged.get("profile_image", "")
    return merged


def _attach_local_pnl_metrics(metrics: Dict[str, Any], wallet: str, db: Optional[Database] = None) -> None:
    database = db or Database()
    cached = get_cached_account_pnl(wallet, "all", "1d", database)
    points = (cached or {}).get("points") or []
    metrics["pnl_history"] = points
    metrics["pnl_points_count"] = len(points)
    if points:
        metrics["latest_curve_pnl"] = _to_float(points[-1].get("p"))


def _build_metrics(wallet: str,
                   base_metrics: Optional[Dict[str, Any]] = None,
                   fetch_missing: bool = True) -> Dict[str, Any]:
    db = Database()
    cached = db.get_leaderboard_tracker(wallet) or {}
    metrics = dict(cached)
    if base_metrics:
        metrics.update({k: v for k, v in base_metrics.items() if v is not None})
    metrics = _merge_period_metrics(metrics, wallet, fetch_missing=fetch_missing)

    if fetch_missing and (
        _to_int(metrics.get("total_predictions")) <= 0
        or _to_float(metrics.get("max_profit")) <= 0
        or not metrics.get("join_time")
    ):
        try:
            user_stats = _fetch_user_stats(wallet) or {}
        except Exception as exc:
            print(f"Fetch user stats failed: {wallet} {exc}")
            user_stats = {}
        if user_stats:
            metrics["total_predictions"] = user_stats.get("trades", metrics.get("total_predictions", 0))
            metrics["max_profit"] = user_stats.get("largest_win", metrics.get("max_profit", 0))
            metrics["profile_views"] = user_stats.get("profile_views", metrics.get("profile_views", 0))
            metrics["join_time"] = user_stats.get("join_time", metrics.get("join_time", ""))

    active_positions = []
    if fetch_missing and _to_int(metrics.get("active_positions")) <= 0:
        try:
            active_positions = _fetch_active_positions(wallet)
        except Exception as exc:
            print(f"Fetch active positions failed: {wallet} {exc}")
            active_positions = []
        metrics["active_positions"] = len(active_positions) if active_positions else _to_int(metrics.get("active_positions"))

    fallback_position_value = _sum_current_position_value(active_positions)
    if fetch_missing and metrics.get("user_name") and _to_float(metrics.get("position_value")) <= 0:
        scraped_position_value = _fetch_position_value(metrics.get("user_name", ""))
    else:
        scraped_position_value = 0.0
    metrics["position_value"] = scraped_position_value or fallback_position_value or _to_float(metrics.get("position_value"))
    metrics["active_position_buy_value"] = sum(_position_buy_value(p) for p in active_positions)

    if fetch_missing and (
        _to_float(metrics.get("max_trade_amount")) <= 0
        or _to_float(metrics.get("core_median_amount")) <= 0
    ):
        try:
            activities = _fetch_activity_data(wallet)
        except Exception as exc:
            print(f"Fetch activity failed: {wallet} {exc}")
            activities = []
        metrics["max_trade_amount"] = _compute_max_trade_amount(activities) or _to_float(metrics.get("max_trade_amount"))
        metrics["core_median_amount"] = _compute_core_median_amount(activities) or _to_float(metrics.get("core_median_amount"))

    if fetch_missing and metrics.get("closed_positions") is None:
        closed_count = _fetch_closed_positions_count(wallet)
        if closed_count is not None:
            metrics["closed_positions"] = closed_count

    metrics["position_value_history"] = _fetch_followed_position_history(wallet)
    metrics["roi_history"] = _fetch_tracker_roi_history(wallet)
    _attach_local_pnl_metrics(metrics, wallet, db)
    metrics["follower_count"] = None
    metrics["created_events"] = None
    return metrics


def calculate_account_score(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """根据实时指标计算账号评分。"""
    day_roi = _to_float(metrics.get("day_roi"))
    week_roi = _to_float(metrics.get("week_roi"))
    month_roi = _to_float(metrics.get("month_roi"))
    all_roi = _to_float(metrics.get("all_roi"))
    total_profit = _to_float(metrics.get("total_profit") or metrics.get("all_pnl"))
    max_profit = _to_float(metrics.get("max_profit"))
    total_predictions = _to_int(metrics.get("total_predictions"))
    active_positions = _to_int(metrics.get("active_positions"))
    closed_positions = metrics.get("closed_positions")
    position_value = _to_float(metrics.get("position_value"))
    max_trade_amount = _to_float(metrics.get("max_trade_amount"))
    core_median_amount = _to_float(metrics.get("core_median_amount"))
    follower_count = metrics.get("follower_count")
    created_events = metrics.get("created_events")

    roi_history = metrics.get("roi_history") or []
    roi_values = []
    for row in roi_history:
        roi_values.extend([
            _to_float(row.get("day_roi")),
            _to_float(row.get("week_roi")),
            _to_float(row.get("month_roi")),
            _to_float(row.get("all_roi")),
        ])
    roi_volatility = _volatility(roi_values)

    position_history = metrics.get("position_value_history") or []
    position_values = [_to_float(row.get("position_value")) for row in position_history]
    position_volatility = _volatility(position_values)
    pnl_history = metrics.get("pnl_history") or []
    pnl_values = [_to_float(row.get("p")) for row in pnl_history if isinstance(row, dict)]
    pnl_changes = [
        pnl_values[idx] - pnl_values[idx - 1]
        for idx in range(1, len(pnl_values))
    ]
    pnl_volatility = _volatility(pnl_changes)
    volatility_candidates = [v for v in (roi_volatility, position_volatility, pnl_volatility) if v is not None]
    combined_volatility = sum(volatility_candidates) / len(volatility_candidates) if volatility_candidates else None

    metric_defs = [
        ("lifetime_roi", "生命周期ROI", _linear_score(all_roi, -0.20, 0.45), 18, all_roi != 0),
        ("month_roi", "月ROI", _linear_score(month_roi, -0.15, 0.35), 12, month_roi != 0),
        ("week_roi", "周ROI", _linear_score(week_roi, -0.12, 0.28), 10, week_roi != 0),
        ("day_roi", "日ROI", _linear_score(day_roi, -0.10, 0.20), 5, day_roi != 0),
        ("active_positions", "生效中持仓", _linear_score(active_positions, 0, 20), 6, active_positions > 0),
        ("closed_positions", "已结束持仓", _linear_score(_to_float(closed_positions), 0, 40), 5, closed_positions is not None),
        ("position_value", "持仓价值", _log_score(position_value, 50000), 8, position_value > 0),
        ("max_profit", "最高盈利", _log_score(max_profit, 50000), 5, max_profit > 0),
        ("total_predictions", "总预测数", _linear_score(total_predictions, 0, 2500), 5, total_predictions > 0),
        ("total_profit", "总盈利", _log_score(total_profit, 150000), 8, total_profit != 0),
        ("max_trade_amount", "近100笔最大金额", _log_score(max_trade_amount, 50000), 4, max_trade_amount > 0),
        ("core_median_amount", "核心中位数金额", _log_score(core_median_amount, 8000), 4, core_median_amount > 0),
        ("follower_count", "被关注量", 50, 4, follower_count is not None),
        ("created_events", "用户创建事件", 50, 3, created_events is not None),
        ("volatility", "波动率稳定性", _inverse_score(combined_volatility or 0, 0.12, 0.85), 3, combined_volatility is not None),
    ]

    weighted = 0.0
    available_weight = 0.0
    total_weight = sum(item[3] for item in metric_defs)
    dimension_scores: Dict[str, Dict[str, Any]] = {}
    missing_fields: List[str] = []
    for key, label, score, weight, available in metric_defs:
        detail = {
            "label": label,
            "score": round(float(score), 2),
            "weight": weight,
            "available": bool(available),
        }
        dimension_scores[key] = detail
        if available:
            weighted += float(score) * weight
            available_weight += weight
        else:
            missing_fields.append(label)

    base_score = weighted / available_weight if available_weight else 0.0
    penalty = _max_profit_dependency_penalty(max_profit, total_profit)
    expert_score = _clamp(base_score - _to_float(penalty.get("deduction")))
    hidden_degree_score = 50.0 if follower_count is None else _inverse_score(_to_float(follower_count), 30, 3000)
    hidden_master_score = _clamp(expert_score * 0.7 + hidden_degree_score * 0.3)
    confidence = _clamp(available_weight / total_weight * 100.0 if total_weight else 0.0)

    return {
        "expert_score": round(expert_score, 1),
        "hidden_master_score": round(hidden_master_score, 1),
        "confidence": round(confidence, 1),
        "base_score": round(base_score, 1),
        "hidden_degree_score": round(hidden_degree_score, 1),
        "dimension_scores": dimension_scores,
        "penalties": {"max_profit_dependency": penalty},
        "missing_fields": missing_fields,
        "volatility": {
            "roi": None if roi_volatility is None else round(roi_volatility, 4),
            "position_value": None if position_volatility is None else round(position_volatility, 4),
            "pnl_curve": None if pnl_volatility is None else round(pnl_volatility, 4),
            "combined": None if combined_volatility is None else round(combined_volatility, 4),
        },
    }


@router.get("/api/account-score/realtime")
def account_score_realtime(wallet: str = Query(..., min_length=4)):
    wallet = (wallet or "").strip().lower()
    if not wallet.startswith("0x"):
        return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址不正确"})
    try:
        return {"code": 0, "data": score_wallet(wallet)}
    except Exception as exc:
        return JSONResponse(status_code=500, content={"code": 1, "msg": f"评分失败: {exc}"})


def score_wallet(wallet: str) -> Dict[str, Any]:
    """实时计算并保存单个钱包评分。"""
    wallet = (wallet or "").strip().lower()
    metrics = _build_metrics(wallet, fetch_missing=True)
    return score_wallet_from_metrics(wallet, metrics)


def score_wallet_from_metrics(wallet: str, metrics: Dict[str, Any]) -> Dict[str, Any]:
    """使用本地已有指标计算并保存评分，不额外拉取排行榜/持仓/活动接口。"""
    wallet = (wallet or "").strip().lower()
    metrics = _build_metrics(wallet, base_metrics=metrics, fetch_missing=False)
    score = calculate_account_score(metrics)
    response_metrics = {
        "wallet": wallet,
        "user_name": metrics.get("user_name") or "",
        "day_roi": _to_float(metrics.get("day_roi")),
        "week_roi": _to_float(metrics.get("week_roi")),
        "month_roi": _to_float(metrics.get("month_roi")),
        "all_roi": _to_float(metrics.get("all_roi")),
        "active_positions": _to_int(metrics.get("active_positions")),
        "closed_positions": metrics.get("closed_positions"),
        "position_value": _to_float(metrics.get("position_value")),
        "max_profit": _to_float(metrics.get("max_profit")),
        "total_profit": _to_float(metrics.get("total_profit") or metrics.get("all_pnl")),
        "total_predictions": _to_int(metrics.get("total_predictions")),
        "join_time": metrics.get("join_time") or "",
        "max_trade_amount": _to_float(metrics.get("max_trade_amount")),
        "core_median_amount": _to_float(metrics.get("core_median_amount")),
        "follower_count": metrics.get("follower_count"),
        "created_events": metrics.get("created_events"),
        "latest_curve_pnl": _to_float(metrics.get("latest_curve_pnl")),
        "pnl_points_count": _to_int(metrics.get("pnl_points_count")),
    }
    result = {
        "wallet": wallet,
        "metrics": response_metrics,
        "score": score,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    Database().upsert_account_score({
        "proxy_wallet": wallet,
        "metrics": response_metrics,
        "score": score,
        "generated_at": result["generated_at"],
    })
    return result


@router.get("/api/account-score/detail")
def account_score_detail(wallet: str = Query(..., min_length=4)):
    wallet = (wallet or "").strip().lower()
    if not wallet.startswith("0x"):
        return JSONResponse(status_code=400, content={"code": 1, "msg": "钱包地址不正确"})
    record = Database().get_account_score(wallet)
    if not record:
        return JSONResponse(status_code=404, content={"code": 1, "msg": "暂无评分，请先点击评分"})
    return {
        "code": 0,
        "data": {
            "wallet": wallet,
            "metrics": record.get("metrics") or {},
            "score": record.get("score") or {},
            "generated_at": record.get("generated_at") or "",
        },
    }


@router.post("/api/account-score/batch")
def account_score_batch(payload: Dict[str, Any] = Body(...)):
    raw_wallets = payload.get("wallets") or []
    wallets = []
    seen = set()
    for raw in raw_wallets:
        wallet = str(raw or "").strip().lower()
        if not wallet.startswith("0x") or wallet in seen:
            continue
        seen.add(wallet)
        wallets.append(wallet)
    if not wallets:
        return JSONResponse(status_code=400, content={"code": 1, "msg": "没有可评分的钱包"})
    if len(wallets) > 500:
        return JSONResponse(status_code=400, content={"code": 1, "msg": "单次最多批量评分 500 个账号"})

    results = []
    errors = []
    for wallet in wallets:
        try:
            results.append(score_wallet(wallet))
        except Exception as exc:
            print(f"Batch score failed: {wallet} {exc}")
            errors.append({"wallet": wallet, "msg": str(exc)})
    return {
        "code": 0,
        "data": {
            "total": len(wallets),
            "success": len(results),
            "failed": len(errors),
            "items": results,
            "errors": errors,
        },
    }
