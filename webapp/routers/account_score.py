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
from src.utils.external_apis import DATA_CLOSED_POSITIONS_API
from webapp.services.account_pnl import get_cached_account_pnl
from webapp.services.account_activity_roi import apply_roi_snapshot_to_metrics

router = APIRouter(tags=["account_score"])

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


def _active_positions_score(count: int) -> float:
    """生效持仓数量控制评分：1-5 个最高，超过 20 个快速降分。"""
    count = max(0, int(count or 0))
    if count <= 0:
        return 0.0
    if count <= 5:
        return 100.0
    if count <= 10:
        return 100.0 - (count - 5) * 5.0
    if count <= 15:
        return 75.0 - (count - 10) * 7.0
    if count <= 20:
        return 40.0 - (count - 15) * 4.0
    return _clamp(20.0 - (count - 20) * 8.0)


def _lifetime_roi_score(
    all_roi: float,
    month_roi: Optional[float] = None,
    week_roi: Optional[float] = None,
    stability_score: Optional[float] = None,
    trend_score: Optional[float] = None,
) -> float:
    """生命周期 ROI 评分：亏损接近 0，3 倍以上拉满。

    生命周期 ROI 为负时，只有近期 ROI、趋势和稳定性同时足够好，
    才保留少量恢复分，避免短期反弹掩盖长期亏损。
    """
    all_roi = _to_float(all_roi)
    if all_roi < 0:
        month_roi = _to_float(month_roi, default=-1.0)
        week_roi = _to_float(week_roi, default=-1.0)
        stability = _to_float(stability_score, default=0.0)
        trend = _to_float(trend_score, default=0.0)
        if month_roi >= 0.5 and week_roi >= 0.3 and stability >= 70 and trend >= 70:
            recent_strength = min(1.0, max(0.0, (month_roi - 0.5) / 1.0))
            return _clamp(10.0 + recent_strength * 8.0 + (stability - 70.0) * 0.15 + (trend - 70.0) * 0.15, 0.0, 25.0)
        return 0.0
    if all_roi == 0:
        return 0.0
    if all_roi <= 0.5:
        return _clamp((all_roi / 0.5) * 20.0)
    if all_roi <= 1.0:
        return 20.0 + (all_roi - 0.5) / 0.5 * 35.0
    if all_roi <= 3.0:
        return 55.0 + (all_roi - 1.0) / 2.0 * 45.0
    return 100.0


def _follower_count_score(count: int) -> float:
    """被关注量评分：越少越好，2000 以上快速降分。"""
    count = max(0, int(count or 0))
    if count <= 100:
        return 100.0
    if count <= 500:
        return 100.0 - (count - 100) * 0.025
    if count <= 1000:
        return 90.0 - (count - 500) * 0.04
    if count <= 2000:
        return 70.0 - (count - 1000) * 0.055
    return _clamp(15.0 - (count - 2000) * 0.03)


def _position_buy_value(position: Dict[str, Any]) -> float:
    return _to_float(position.get("totalBought")) * _to_float(position.get("avgPrice"))


def _sum_current_position_value(positions: List[Dict[str, Any]]) -> float:
    return sum(_to_float(p.get("currentValue")) for p in positions)


def _fetch_closed_positions_count(wallet: str) -> Optional[int]:
    try:
        resp = requests.get(
            DATA_CLOSED_POSITIONS_API,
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


def _fetch_followed_position_history(
    wallet: str,
    limit: int = 30,
    db: Optional[Database] = None,
) -> List[Dict[str, Any]]:
    database = db or Database()
    conn = database._get_conn()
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


def _fetch_tracker_roi_history(
    wallet: str,
    limit: int = 30,
    db: Optional[Database] = None,
) -> List[Dict[str, Any]]:
    try:
        return (db or Database()).list_leaderboard_user_roi_snapshots(wallet, limit=limit)
    except Exception as exc:
        print(f"Fetch ROI snapshot history failed: {wallet} {exc}")
        return []


def _volatility(values: List[float]) -> Optional[float]:
    clean = [v for v in values if v is not None]
    if len(clean) < 3:
        return None
    avg_abs = sum(abs(v) for v in clean) / len(clean)
    if avg_abs <= 0:
        return 0.0
    return pstdev(clean) / avg_abs


def _extract_roi_history_values(history: List[Dict[str, Any]]) -> List[float]:
    """按时间正序提取历史全部 ROI，忽略缺失值。"""
    rows = [row for row in (history or []) if isinstance(row, dict)]
    rows.sort(key=lambda row: str(row.get("data_date") or row.get("created_at") or ""))
    values = []
    for row in rows:
        if (
            ("all_complete" in row or "all_calculable" in row)
            and not (row.get("all_complete") and row.get("all_calculable"))
        ):
            continue
        raw = row.get("all_roi")
        if raw is None or raw == "":
            continue
        try:
            values.append(float(raw))
        except (TypeError, ValueError):
            continue
    return values


def _single_roi_trend_score(values: List[float]) -> Optional[float]:
    """评估一段 ROI 是否持续、平滑上升。"""
    if len(values) < 3:
        return None
    deltas = [values[idx] - values[idx - 1] for idx in range(1, len(values))]
    if not deltas:
        return None
    positive_ratio = sum(delta > 1e-9 for delta in deltas) / len(deltas)
    negative_ratio = sum(delta < -1e-9 for delta in deltas) / len(deltas)
    net_change = values[-1] - values[0]
    scale = max(0.25, max(abs(value) for value in values))
    normalized_change = net_change / scale

    if net_change > 0 and positive_ratio >= 0.75:
        return _clamp(88.0 + min(12.0, normalized_change * 30.0))
    if net_change > 0 and positive_ratio >= 0.55:
        return _clamp(60.0 + positive_ratio * 25.0 + max(0.0, normalized_change) * 20.0)
    if net_change < 0 and negative_ratio >= 0.75:
        return _clamp(15.0 - min(15.0, abs(normalized_change) * 20.0))
    if net_change < 0:
        return _clamp(42.0 - negative_ratio * 25.0 - min(15.0, abs(normalized_change) * 15.0))
    return _clamp(45.0 + (positive_ratio - negative_ratio) * 20.0)


def _roi_trend_analysis(history: List[Dict[str, Any]]) -> Dict[str, Any]:
    """返回最近 30/60 条 ROI 的趋势评分和可解释统计。"""
    values = _extract_roi_history_values(history)
    recent_30 = values[-30:]
    recent_60 = values[-60:]
    score_30 = _single_roi_trend_score(recent_30)
    score_60 = _single_roi_trend_score(recent_60)
    scores = [score for score in (score_30, score_60) if score is not None]
    score = None if not scores else (score_30 * 0.65 + score_60 * 0.35 if score_30 is not None and score_60 is not None else scores[0])
    recent = recent_30 if len(recent_30) >= 3 else recent_60
    direction = "数据不足"
    if len(recent) >= 3:
        delta = recent[-1] - recent[0]
        if delta > 1e-9 and score is not None and score >= 65:
            direction = "稳定上升"
        elif delta < -1e-9 and score is not None and score < 45:
            direction = "回落"
        else:
            direction = "震荡"
    deltas = [recent[idx] - recent[idx - 1] for idx in range(1, len(recent))]
    return {
        "score": None if score is None else round(_clamp(score), 2),
        "recent_30_score": None if score_30 is None else round(score_30, 2),
        "recent_60_score": None if score_60 is None else round(score_60, 2),
        "sample_count": len(values),
        "recent_count": len(recent),
        "positive_steps": sum(delta > 1e-9 for delta in deltas),
        "negative_steps": sum(delta < -1e-9 for delta in deltas),
        "direction": direction,
        "net_change": round(recent[-1] - recent[0], 6) if len(recent) >= 2 else None,
    }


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
        merged[fields[0]] = vol
        merged[fields[1]] = pnl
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
                   fetch_missing: bool = True,
                   db: Optional[Database] = None) -> Dict[str, Any]:
    database = db or Database()
    cached = database.get_leaderboard_tracker(wallet) or {}
    metrics = dict(cached)
    if base_metrics:
        metrics.update({k: v for k, v in base_metrics.items() if v is not None})
    metrics = _merge_period_metrics(metrics, wallet, fetch_missing=fetch_missing)
    metrics = apply_roi_snapshot_to_metrics(
        metrics,
        database.get_leaderboard_user_roi_snapshot(wallet),
    )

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

    metrics["position_value_history"] = _fetch_followed_position_history(wallet, db=database)
    metrics["roi_history"] = _fetch_tracker_roi_history(wallet, db=database)
    _attach_local_pnl_metrics(metrics, wallet, database)
    metrics["created_events"] = None
    return metrics


def calculate_account_score(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """根据实时指标计算账号评分。"""
    day_roi = _to_float(metrics.get("day_roi"))
    week_roi = _to_float(metrics.get("week_roi"))
    month_roi = _to_float(metrics.get("month_roi"))
    all_roi = _to_float(metrics.get("all_roi"))
    roi_available = {
        period: (
            bool(
                metrics.get(f"{period}_roi_complete")
                and metrics.get(f"{period}_roi_calculable")
            )
            if f"{period}_roi_complete" in metrics
            else metrics.get(f"{period}_roi") not in (None, "")
        )
        for period in ("day", "week", "month", "all")
    }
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
        for period in ("day", "week", "month", "all"):
            raw_roi = row.get(f"{period}_roi")
            if raw_roi in (None, ""):
                continue
            if (
                (f"{period}_complete" in row or f"{period}_calculable" in row)
                and not (
                    row.get(f"{period}_complete")
                    and row.get(f"{period}_calculable")
                )
            ):
                continue
            roi_values.append(_to_float(raw_roi))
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
    volatility_stability_score = (
        _inverse_score(combined_volatility, 0.12, 0.85)
        if combined_volatility is not None
        else None
    )
    roi_trend = _roi_trend_analysis(roi_history)
    roi_trend_score = roi_trend.get("score")
    lifetime_score = _lifetime_roi_score(
        all_roi,
        month_roi=month_roi,
        week_roi=week_roi,
        stability_score=volatility_stability_score,
        trend_score=roi_trend_score,
    )

    metric_defs = [
        ("lifetime_roi", "生命周期ROI", lifetime_score, 18, roi_available["all"]),
        ("month_roi", "月ROI", _linear_score(month_roi, -0.15, 0.35), 12, roi_available["month"]),
        ("week_roi", "周ROI", _linear_score(week_roi, -0.12, 0.28), 10, roi_available["week"]),
        ("day_roi", "日ROI", _linear_score(day_roi, -0.10, 0.20), 5, roi_available["day"]),
        ("active_positions", "生效持仓控制", _active_positions_score(active_positions), 6, active_positions > 0),
        ("closed_positions", "已结束持仓", _linear_score(_to_float(closed_positions), 0, 40), 5, closed_positions is not None),
        ("position_value", "持仓价值", _log_score(position_value, 50000), 8, position_value > 0),
        ("max_profit", "最高盈利", _log_score(max_profit, 50000), 5, max_profit > 0),
        ("total_predictions", "总预测数", _linear_score(total_predictions, 0, 2500), 5, total_predictions > 0),
        ("total_profit", "总盈利", _log_score(total_profit, 150000), 8, total_profit != 0),
        ("max_trade_amount", "近100笔最大金额", _log_score(max_trade_amount, 50000), 4, max_trade_amount > 0),
        ("core_median_amount", "核心中位数金额", _log_score(core_median_amount, 8000), 4, core_median_amount > 0),
        ("follower_count", "被关注量", _follower_count_score(_to_int(follower_count)), 12, follower_count is not None),
        ("created_events", "用户创建事件", 50, 3, created_events is not None),
        ("roi_trend", "ROI趋势", roi_trend_score or 0, 7, roi_trend_score is not None),
        ("volatility", "波动率稳定性", volatility_stability_score or 0, 7, volatility_stability_score is not None),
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
    negative_lifetime_exception = (
        roi_available["all"]
        and roi_available["month"]
        and roi_available["week"]
        and all_roi < 0
        and month_roi >= 0.5
        and week_roi >= 0.3
        and volatility_stability_score is not None
        and volatility_stability_score >= 70
        and roi_trend_score is not None
        and roi_trend_score >= 70
    )
    if roi_available["all"] and all_roi < 0:
        # 长期亏损默认只保留很低的观察分；近期表现和稳定趋势同时成立时放宽，
        # 但仍限制上限，避免短期反弹掩盖生命周期亏损。
        expert_score = min(expert_score, 45.0 if negative_lifetime_exception else 15.0)
    hidden_degree_score = 50.0 if follower_count is None else _follower_count_score(_to_int(follower_count))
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
        "lifetime_roi_context": {
            "negative_lifetime_exception": negative_lifetime_exception,
            "message": (
                "生命周期ROI为负，但近期ROI、趋势和波动稳定性较好，保留有限观察分"
                if negative_lifetime_exception
                else "生命周期ROI为负，持续盈利能力不足，评分设置低上限"
                if roi_available["all"] and all_roi < 0
                else ""
            ),
        },
        "roi_trend": roi_trend,
        "volatility": {
            "roi": None if roi_volatility is None else round(roi_volatility, 4),
            "position_value": None if position_volatility is None else round(position_volatility, 4),
            "pnl_curve": None if pnl_volatility is None else round(pnl_volatility, 4),
            "combined": None if combined_volatility is None else round(combined_volatility, 4),
            "stability_score": (
                None
                if volatility_stability_score is None
                else round(volatility_stability_score, 2)
            ),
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
    db = Database()
    metrics = _build_metrics(wallet, fetch_missing=True, db=db)
    return score_wallet_from_metrics(wallet, metrics, db=db)


def score_wallet_from_metrics(
    wallet: str,
    metrics: Dict[str, Any],
    *,
    db: Optional[Database] = None,
) -> Dict[str, Any]:
    """使用本地已有指标计算并保存评分，不额外拉取排行榜/持仓/活动接口。"""
    wallet = (wallet or "").strip().lower()
    database = db or Database()
    metrics = _build_metrics(
        wallet,
        base_metrics=metrics,
        fetch_missing=False,
        db=database,
    )
    score = calculate_account_score(metrics)
    response_metrics = {
        "wallet": wallet,
        "user_name": metrics.get("user_name") or "",
        "day_roi": metrics.get("day_roi"),
        "week_roi": metrics.get("week_roi"),
        "month_roi": metrics.get("month_roi"),
        "all_roi": metrics.get("all_roi"),
        "day_roi_complete": bool(metrics.get("day_roi_complete")),
        "week_roi_complete": bool(metrics.get("week_roi_complete")),
        "month_roi_complete": bool(metrics.get("month_roi_complete")),
        "all_roi_complete": bool(metrics.get("all_roi_complete")),
        "day_roi_calculable": bool(metrics.get("day_roi_calculable")),
        "week_roi_calculable": bool(metrics.get("week_roi_calculable")),
        "month_roi_calculable": bool(metrics.get("month_roi_calculable")),
        "all_roi_calculable": bool(metrics.get("all_roi_calculable")),
        "roi_data_source": metrics.get("roi_data_source"),
        "roi_as_of": metrics.get("roi_as_of"),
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
    database.upsert_account_score({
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
    db = Database()
    record = db.get_account_score(wallet)
    if not record:
        return JSONResponse(status_code=404, content={"code": 1, "msg": "暂无评分，请先点击评分"})
    refreshed = score_wallet_from_metrics(wallet, record.get("metrics") or {}, db=db)
    return {
        "code": 0,
        "data": refreshed,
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

    db = Database()
    results = []
    errors = []
    for wallet in wallets:
        try:
            saved = db.get_account_score(wallet) or {}
            metrics = dict(saved.get("metrics") or {})
            tracker = db.get_leaderboard_tracker(wallet) or {}
            metrics.update({key: value for key, value in tracker.items() if value is not None})
            results.append(score_wallet_from_metrics(wallet, metrics, db=db))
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
