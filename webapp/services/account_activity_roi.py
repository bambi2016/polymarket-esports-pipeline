"""统一计算 Polymarket 账号的本地 Activity 小时现金流 ROI。"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from src.domain import LegacyMapping, to_dict


@dataclass
class RoiPeriod(LegacyMapping):
    """单个 ROI 时间窗口的稳定结果。"""
    hours: int | None  # 窗口小时数，全部历史为空
    start_hour: int | None  # 起始小时
    end_hour: int  # 结束小时
    roi: float | None  # 投资回报率
    complete: bool  # 历史是否完整
    calculable: bool  # 是否有可计算成本
    buy_usdc_micros: int  # 买入金额，微 USDC
    cashflow_usdc_micros: int  # 现金流，微 USDC
    ignored_count: int  # 忽略的活动数


@dataclass
class RoiResult(LegacyMapping):
    """钱包 ROI 请求的完整响应模型。"""
    proxy_wallet: str  # 钱包地址
    roi_data_source: str  # ROI 数据来源
    roi_as_of: str  # 计算时刻 ISO 字符串
    as_of_timestamp: int  # 计算时刻时间戳
    ignored_activity_count: int  # 忽略活动总数
    periods: dict[str, RoiPeriod]  # 各时间窗口结果
    recent_trades_roi_n: int  # 最近订单数量
    day_roi: float | None = None  # 日 ROI
    week_roi: float | None = None  # 周 ROI
    month_roi: float | None = None  # 月 ROI
    all_roi: float | None = None  # 全历史 ROI
    all_complete: bool = False  # 全历史是否完整
    all_calculable: bool = False  # 全历史是否可计算
    history_complete: bool = False  # 历史是否完整
    extra: dict[str, Any] = field(default_factory=dict)  # 最近交易扩展指标

    def __getitem__(self, key: str) -> Any:
        try:
            return super().__getitem__(key)
        except KeyError:
            if key in self.extra:
                return self.extra[key]
            raise

    def __iter__(self):
        return iter({**to_dict(self), **self.extra})

    def __len__(self) -> int:
        return len({**to_dict(self), **self.extra})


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

# 区间 ROI 向前匹配窗口：最多向前 10 天消耗窗口前买入批次；
# 仍匹配不到时按每股 0.5 USDC 兜底成本（二元市场中间价，趋近真实成本）。
MATCH_LOOKBACK_SECONDS = 10 * 86400
FALLBACK_BUY_PRICE_USDC = 0.5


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


def _settlement_roi(
    settlements: list[Dict[str, Any]],
    start_timestamp: int,
    end_timestamp: int,
) -> Optional[float]:
    selected = [
        item for item in settlements
        if start_timestamp <= int(item.get("timestamp") or 0) <= end_timestamp
    ]
    cost = sum(int(item.get("cost") or 0) for item in selected)
    profit = sum(
        int(item.get("returned") or 0) - int(item.get("cost") or 0)
        for item in selected
    )
    return None if cost <= 0 else profit / cost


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
    """基于本地交易聚合重算各时间窗口 ROI，供排行榜评分、账号详情和跟单筛选使用。"""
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

    # 先按全量原始 activity 重放 FIFO，确保所有 ROI 使用同一套
    # BUY 成本和 SELL/REDEEM 结算收益口径。
    recent_trades = db.calculate_recent_trades_roi(wallet, recent_n)

    result: Dict[str, Any] = {
        "proxy_wallet": wallet,
        "roi_data_source": ROI_DATA_SOURCE,
        "roi_as_of": datetime.fromtimestamp(as_of, tz=timezone.utc).isoformat(),
        "as_of_timestamp": as_of,
        "ignored_activity_count": 0,
        "periods": {},
        "recent_trades_roi_n": recent_n,
    }
    use_full_activity_roi = "all_buy_cost" in recent_trades
    settlements = recent_trades.get("settlements") or []
    for period, hours in _PERIOD_HOURS.items():
        start_hour = end_hour - (hours - 1) * 3600
        totals = db.get_leaderboard_user_activity_hourly_totals(
            wallet,
            start_hour=start_hour,
            end_hour=end_hour,
        )
        roi = (
            _settlement_roi(settlements, start_hour, as_of)
            if use_full_activity_roi
            else _cashflow_roi(totals)
        )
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
    all_roi = (
        (
            (int(recent_trades.get("total_profit") or 0) / int(recent_trades.get("all_buy_cost") or 0))
            if int(recent_trades.get("all_buy_cost") or 0) > 0
            else None
        )
        if use_full_activity_roi
        else _cashflow_roi(all_totals)
    )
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


def _activity_micros(value: Any) -> int:
    try:
        return int(round(float(value or 0) * 1_000_000))
    except (TypeError, ValueError):
        return 0


def calculate_wallet_activity_roi_range(
    db,
    proxy_wallet: str,
    *,
    start_timestamp: int,
    end_timestamp: int,
    as_of_timestamp: Optional[int] = None,
    save_snapshot: bool = True,
) -> Dict[str, Any]:
    """按统一 FIFO 口径计算自定义时间区间，并返回区间仓位统计。

    向前匹配口径：只允许消耗区间起点前 10 天（MATCH_LOOKBACK_SECONDS）内
    的买入批次；仍匹配不到的结算部分按每股 0.5 USDC 兜底成本计入，
    使缺少历史时的 ROI 更趋近真实价格。
    """
    wallet = str(proxy_wallet or "").strip().lower()
    start = int(start_timestamp)
    end = int(end_timestamp)
    as_of = int(time.time()) if as_of_timestamp is None else int(as_of_timestamp)
    if not wallet:
        raise ValueError("钱包地址不能为空")
    if start <= 0 or end <= 0 or end < start:
        raise ValueError("开始时间和结束时间无效")

    rows = db.list_leaderboard_user_activity_history(
        wallet,
        min_timestamp=max(1, start - MATCH_LOOKBACK_SECONDS),
    )
    lots: dict[tuple[str, str], list[list[int]]] = {}
    interval_buy = 0
    interval_returned = 0
    interval_profit = 0
    interval_settlements = 0
    position_samples: list[int] = []
    position_keys_at_end: set[tuple[str, str]] = set()
    ignored_count = 0
    warnings: list[str] = []

    for activity in rows:
        activity_type = str(activity.get("activity_type") or "").upper()
        side = str(activity.get("side") or "").upper()
        timestamp = int(activity.get("timestamp") or 0)
        if timestamp > end:
            break
        outcome_index = activity.get("outcome_index")
        key = (str(activity.get("condition_id") or ""), "" if outcome_index is None else str(outcome_index))
        shares = _activity_micros(activity.get("size"))
        proceeds = _activity_micros(activity.get("usdc_size"))

        if activity_type == "TRADE" and side == "BUY":
            if shares > 0 and proceeds >= 0:
                lots.setdefault(key, []).append([shares, proceeds])
                if start <= timestamp <= end:
                    interval_buy += proceeds
                    position_samples.append(sum(lot[1] for wallet_lots in lots.values() for lot in wallet_lots))
            if timestamp <= end and lots.get(key):
                position_keys_at_end.add(key)
            continue
        if activity_type == "REWARD":
            if start <= timestamp <= end:
                interval_returned += proceeds
            continue
        if not (activity_type == "REDEEM" or (activity_type == "TRADE" and side == "SELL")):
            if start <= timestamp <= end:
                ignored_count += 1
            continue
        if shares <= 0:
            continue

        remaining = shares
        matched_cost = 0
        position_lots = lots.setdefault(key, [])
        while remaining > 0 and position_lots:
            lot_shares, lot_cost = position_lots[0]
            matched = min(remaining, lot_shares)
            cost_part = lot_cost * matched // lot_shares if lot_shares else 0
            matched_cost += cost_part
            lot_shares -= matched
            lot_cost -= cost_part
            remaining -= matched
            if lot_shares <= 0:
                position_lots.pop(0)
            else:
                position_lots[0] = [lot_shares, lot_cost]
        if remaining > 0:
            # 向前 10 天内仍匹配不到买入批次：按每股 0.5 USDC 兜底成本，
            # 避免把未匹配结算的成本按 0 计算导致 ROI 虚高。
            fallback_cost = remaining * FALLBACK_BUY_PRICE_USDC
            matched_cost += fallback_cost
            warnings.append(
                f"{activity_type} {key[0]}:{key[1]} unmatched_size={remaining / 1_000_000:g} "
                f"fallback_cost={fallback_cost / 1_000_000:g} USDC @0.5/share"
            )
        if start <= timestamp <= end:
            interval_returned += proceeds
            interval_profit += proceeds - matched_cost
            interval_settlements += 1

        # 区间内每个结算点记录剩余 BUY 成本，作为时间序列仓位样本。
        if start <= timestamp <= end:
            position_samples.append(sum(lot[1] for wallet_lots in lots.values() for lot in wallet_lots))
        if timestamp <= end and lots.get(key):
            position_keys_at_end.add(key)
        elif timestamp <= end:
            position_keys_at_end.discard(key)

    total_position = sum(position_samples)
    average_position = total_position / len(position_samples) if position_samples else 0
    max_position = max(position_samples) if position_samples else 0
    complete = bool(db.get_leaderboard_user_activity_hourly_sync_state(wallet).get("backfill_complete"))
    result = {
        "proxy_wallet": wallet,
        "start_timestamp": start,
        "end_timestamp": end,
        "as_of_timestamp": as_of,
        "roi_data_source": ROI_DATA_SOURCE,
        "roi": interval_profit / interval_buy if interval_buy > 0 else None,
        "roi_percent": interval_profit / interval_buy * 100 if interval_buy > 0 else None,
        "invested_usdc_micros": interval_buy,
        "returned_usdc_micros": interval_returned,
        "profit_usdc_micros": interval_profit,
        "total_position_usdc_micros": total_position,
        "average_position_usdc_micros": int(round(average_position)),
        "max_position_usdc_micros": max_position,
        "position_count": len(position_keys_at_end),
        "position_sample_count": len(position_samples),
        "settlement_count": interval_settlements,
        "ignored_activity_count": ignored_count,
        "warnings": warnings[-100:],
        "complete": complete,
        "calculable": interval_buy > 0,
        "position_definition": "总汇总仓位为区间内每次 Activity 后未平仓 BUY 成本样本之和，平均仓位按 Activity 样本计算；持仓数量为结束时间截面的未平仓市场/结果组合数；成本匹配最多向前消耗 10 天内买入批次，仍匹配不到时按每股 0.5 USDC 兜底",
    }
    if save_snapshot:
        save_wallet_roi_snapshot(db, {
            "proxy_wallet": wallet,
            "as_of_timestamp": as_of,
            "recent_trades_roi_n": get_recent_trades_roi_n(),
            "roi_data_source": ROI_DATA_SOURCE,
            "all_roi": result["roi"],
            "all_complete": complete,
            "all_calculable": result["calculable"],
        })
    return result


def sync_and_calculate_wallet_activity_rois(
    db,
    proxy_wallet: str,
    *,
    api=None,
    as_of_timestamp: Optional[int] = None,
    activity_limit: int = 100000,
    closed_position_limit: int = 20000,
    activity_start_timestamp: Optional[int] = None,
    activity_end_timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """同步一个钱包后计算并保存 ROI；同钱包锁由同步任务统一管理。

    activity_start_timestamp / activity_end_timestamp 非空时，
    增量同步按该闭区间向 Polymarket 拉取 Activity（诊断回拉历史用，
    起点会按本地最新数据向前补 1 天，避免边界数据丢失）。
    """
    from webapp.jobs.leaderboard_user_history_sync import PolymarketHistoryApi, _sync_wallet

    as_of = int(time.time()) if as_of_timestamp is None else int(as_of_timestamp)
    sync_result = _sync_wallet(
        db,
        api or PolymarketHistoryApi(),
        str(proxy_wallet or "").strip().lower(),
        activity_limit=activity_limit,
        closed_position_limit=closed_position_limit,
        now_timestamp=as_of,
        activity_start_timestamp=int(activity_start_timestamp or 0),
        activity_end_timestamp=int(activity_end_timestamp or 0),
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


def _roi_from_amounts(invested: Any, profit: Any) -> Optional[float]:
    try:
        return None if not invested else float(profit / invested)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def apply_metric_rois_to_metrics(metrics: Dict[str, Any]) -> Dict[str, Any]:
    """按指标中已有的投资金额和收益金额重算各周期 ROI。"""
    merged = dict(metrics or {})
    for period in ("day", "week", "month", "all"):
        volume_key = f"{period}_vol"
        pnl_key = f"{period}_pnl"
        if volume_key in merged and pnl_key in merged:
            merged[f"{period}_roi"] = _roi_from_amounts(
                merged.get(volume_key),
                merged.get(pnl_key),
            )
    return merged


def _recent_trades_roi_from_values(
    invested: Any,
    profit: Any,
) -> Optional[float]:
    """按最近 N 笔已结算订单的总成本和总收益计算 ROI。"""
    return _roi_from_amounts(invested, profit)


def apply_metric_rois_to_snapshot(
    snapshot: Optional[Dict[str, Any]],
    metrics: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """按最终指标重算时间周期和最近 N 单 ROI，保留其他快照字段。"""
    if not snapshot:
        return snapshot
    updated = dict(snapshot)
    metric_values = apply_metric_rois_to_metrics(metrics)
    for period in ("day", "week", "month", "all"):
        if f"{period}_roi" in metric_values:
            updated[f"{period}_roi"] = metric_values.get(f"{period}_roi")

    recent_invested = metric_values.get("recent_trades_invested")
    recent_profit = metric_values.get("recent_trades_profit")
    if recent_invested is None:
        recent_invested = updated.get("recent_trades_invested")
    if recent_profit is None:
        recent_profit = updated.get("recent_trades_profit")
    updated["recent_trades_roi"] = _recent_trades_roi_from_values(
        recent_invested,
        recent_profit,
    )
    return updated


def apply_activity_rois_to_recent_stats(
    recent_stats: Dict[str, Any],
    roi_result: Dict[str, Any],
) -> Dict[str, Any]:
    """只修正 ROI 公式；窗口投资、收益和结算持仓量继续沿用旧口径。"""
    merged = dict(recent_stats or {})
    merged["recent_24h_roi"] = _roi_from_amounts(
        merged.get("recent_24h_invested"),
        merged.get("recent_24h_profit"),
    )
    merged["recent_week_roi"] = _roi_from_amounts(
        merged.get("recent_week_invested"),
        merged.get("recent_week_profit"),
    )
    merged["recent_month_roi"] = _roi_from_amounts(
        merged.get("recent_month_invested"),
        merged.get("recent_month_profit"),
    )
    return merged


def _micros_to_usdc(value: Any) -> float:
    try:
        return int(value or 0) / 1_000_000.0
    except (TypeError, ValueError):
        return 0.0


def apply_activity_volumes_to_metrics(
    db,
    metrics: Dict[str, Any],
    *,
    as_of_timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """用本地 activity 买入金额覆盖日/周/月/全部交易量。"""
    merged = dict(metrics or {})
    wallet = str(merged.get("proxy_wallet") or "").strip().lower()
    if not wallet:
        return merged

    as_of = int(as_of_timestamp or merged.get("roi_as_of") or time.time())
    end_hour = (max(0, as_of) // 3600) * 3600
    for period, hours in _PERIOD_HOURS.items():
        start_hour = end_hour - (hours - 1) * 3600
        totals = db.get_leaderboard_user_activity_hourly_totals(
            wallet,
            start_hour=start_hour,
            end_hour=end_hour,
        )
        merged[f"{period}_vol"] = _micros_to_usdc(totals.get("buy_usdc_micros"))

    all_totals = db.get_leaderboard_user_activity_hourly_totals(
        wallet,
        end_hour=end_hour,
    )
    merged["all_vol"] = _micros_to_usdc(all_totals.get("buy_usdc_micros"))
    return merged


def apply_roi_snapshot_to_metrics(
    metrics: Dict[str, Any],
    snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    merged = apply_metric_rois_to_metrics(metrics or {})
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
    # 列表金额字段可能来自 tracker 的本地指标；字段存在时按金额重算，否则沿用 snapshot ROI。
    merged = apply_metric_rois_to_metrics(merged)
    merged["recent_trades_roi_n"] = int(
        snapshot.get("recent_trades_roi_n") or DEFAULT_RECENT_TRADES_ROI_N
    )
    merged["recent_trades_roi"] = snapshot.get("recent_trades_roi")
    merged["recent_trades_count"] = int(snapshot.get("recent_trades_count") or 0)
    merged["recent_trades_invested"] = int(snapshot.get("recent_trades_invested") or 0)
    merged["recent_trades_returned"] = int(snapshot.get("recent_trades_returned") or 0)
    merged["recent_trades_profit"] = int(snapshot.get("recent_trades_profit") or 0)
    merged["recent_trades_roi"] = _recent_trades_roi_from_values(
        merged["recent_trades_invested"],
        merged["recent_trades_profit"],
    )
    merged["roi_data_source"] = str(snapshot.get("roi_data_source") or ROI_DATA_SOURCE)
    merged["roi_as_of"] = int(snapshot.get("as_of_timestamp") or 0)
    merged["roi_history_complete"] = bool(snapshot.get("all_complete"))
    return merged
