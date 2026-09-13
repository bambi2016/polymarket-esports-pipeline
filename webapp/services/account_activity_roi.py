"""统一计算 Polymarket 账号的本地 Activity 小时现金流 ROI。"""

from __future__ import annotations

import json
import math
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

from typing import List, Any


class RoiResults:
    def __init__(self, total_income: float, total_cost: float, roi: float,orderCount:int):
        self.total_income = total_income
        self.total_cost = total_cost
        self.roi = roi
        self.orderCount=orderCount

    def __repr__(self):
        return f"RoiResult(收入={self.total_income}, 支出={self.total_cost}, roi={self.roi}),订单数={self.orderCount}"


class IncomeDto:
    def __init__(self):
        self.size = 0.0
        self.income = 0.0


def get_key(item: dict[str, Any]) -> str:
    return f"{item['condition_id']}_{item['outcome_index']}"


def calc_roi_by_time_range(item_list: List[Dict[str, Any]], start_ts: int, end_ts: int) -> RoiResults:
    # 预扫描构建 (condition, outcome文本) -> outcome_index，供缺方向的 REDEEM
    # 映射（倒序主循环中 BUY 在 REDEEM 之后出现，映射须先建好）。
    outcome_text_to_index: dict[tuple[str, str], str] = {}
    for item in item_list:
        condition_id = str(item.get("condition_id") or "")
        outcome_index = item.get("outcome_index")
        if outcome_index is None:
            outcome_index = item.get("outcomeIndex")
        outcome_text = str(item.get("outcome") or "").strip()
        if condition_id and outcome_text and outcome_index is not None:
            outcome_text_to_index.setdefault((condition_id, outcome_text), str(outcome_index))

    # 按时间戳倒序排序
    sorted_list = sorted(item_list, key=lambda x: -int(x.get("timestamp") or 0))

    total_income = 0.0
    total_cost = 0.0
    income_map: dict[str, IncomeDto] = {}

    for item in sorted_list:
        activity_type = str(item.get("activity_type") or "").upper()
        side = str(item.get("side") or "").upper()
        timestamp = int(item.get("timestamp") or 0)
        key = get_key(item)
        size = float(item.get("size") or 0.0)
        usdc = float(item.get("usdc_size") or 0.0)

        # REDEEM 缺 outcome_index 时，用 outcome 文本映射到买入方向，
        # 避免 key 对不上导致买入成本全部漏计。
        if item.get("outcome_index") is None and activity_type == "REDEEM":
            outcome_text = str(item.get("outcome") or "").strip()
            mapped = outcome_text_to_index.get((str(item.get("condition_id") or ""), outcome_text)) if outcome_text else None
            if mapped is not None:
                key = f"{str(item.get('condition_id') or '')}_{mapped}"

        is_income = (activity_type == "REDEEM" or side == "SELL") and (start_ts <= timestamp <= end_ts)
        if is_income:
            # size 与 usdc 均为空的结算不产生条目，避免倒扣无关买入。
            if size <= 0 and usdc <= 0:
                continue
            dto = income_map.get(key)
            if dto is None:
                dto = IncomeDto()
                income_map[key] = dto
            dto.income += usdc
            dto.size += size
            total_income += usdc
            continue

        if side == "BUY":
            if key not in income_map:
                # 该方向尚无窗口内结算：持仓未结算，本次区间不计其成本。
                continue
            dto = income_map[key]
            dto.size -= size
            total_cost += usdc
            # 注：超买（dto.size 为负）属正常持仓场景，成本仍按该方向买入
            # 全额计入（口径不变），不做"数据异常"误报。

    # 结算份额未被买入覆盖的部分，按每股 0.5 USDC 兜底成本，
    # 避免缺历史买入时成本为 0 导致 ROI 虚高。
    for dto in income_map.values():
        if dto.size > 1e-9:
            total_cost += dto.size * FALLBACK_BUY_PRICE_USDC

    if abs(total_cost) < 1e-12:
        roi = float("nan")
    else:
        roi = (total_income - total_cost) / total_cost
    return RoiResults(total_income, total_cost, roi, len(income_map))


if __name__ == "__main__":
    import json
    s = '''[
    {
      "activity_type": "TRADE",
      "side": "BUY",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 0,
      "outcome": "1WIN",
      "asset": "78771353982452093089246431285113321281964362083167246052882685874439601879317",
      "size": 1.190475,
      "usdc_size": 1.007989,
      "timestamp": 1788975729,
      "id": 27225687
    },
    {
      "activity_type": "TRADE",
      "side": "BUY",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 0,
      "outcome": "1WIN",
      "asset": "78771353982452093089246431285113321281964362083167246052882685874439601879317",
      "size": 1.190475,
      "usdc_size": 1.007989,
      "timestamp": 1788975733,
      "id": 27225686
    },
    {
      "activity_type": "TRADE",
      "side": "BUY",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 1,
      "outcome": "Infinite",
      "asset": "97458152114765342913741798260025467633299594831059987493602477192440856706344",
      "size": 5.555556,
      "usdc_size": 1.041,
      "timestamp": 1788975768,
      "id": 27225685
    },
    {
      "activity_type": "TRADE",
      "side": "BUY",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 1,
      "outcome": "Infinite",
      "asset": "97458152114765342913741798260025467633299594831059987493602477192440856706344",
      "size": 5.0,
      "usdc_size": 1.04,
      "timestamp": 1788975793,
      "id": 27225684
    },
    {
      "activity_type": "TRADE",
      "side": "SELL",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 0,
      "outcome": "1WIN",
      "asset": "78771353982452093089246431285113321281964362083167246052882685874439601879317",
      "size": 1.19,
      "usdc_size": 0.94248,
      "timestamp": 1788975810,
      "id": 27225683
    },
    {
      "activity_type": "REDEEM",
      "side": "",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 1,
      "outcome": "Infinite",
      "asset": "97458152114765342913741798260025467633299594831059987493602477192440856706344",
      "size": 10.555556,
      "usdc_size": 0.0,
      "timestamp": 1789001259,
      "id": 27225681
    },
    {
      "activity_type": "REDEEM",
      "side": "",
      "condition_id": "0xe45731a441284ea0aab82381ee1af2ebea0fb6994389c00a1c01fc2eb23394e1",
      "outcome_index": 0,
      "outcome": "1WIN",
      "asset": "78771353982452093089246431285113321281964362083167246052882685874439601879317",
      "size": 1.19095,
      "usdc_size": 1.19095,
      "timestamp": 1789001259,
      "id": 27225682
    }
    ]'''
    # json转 List[Dict[str,Any]]
    data_list: List[dict[str, Any]] = json.loads(s)
    roi_result = calc_roi_by_time_range(data_list, 1788975810, 1789001269)
    print(roi_result)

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


def _parse_position_key(key: str) -> tuple[str, Any]:
    """'cond|outcome:0' → ('cond', 0)；'cond|outcome:' → ('cond', None)。"""
    if "|outcome:" not in key:
        return key, None
    cid, _, rest = key.partition("|outcome:")
    if rest == "":
        return cid, None
    try:
        return cid, int(rest)
    except ValueError:
        return cid, None


def _synthesize_aggregated_rows(
    positions: Dict[str, Dict[str, Any]],
    start: int,
    end: int,
) -> List[Dict[str, Any]]:
    """聚合方向级汇总 → 合成伪明细，喂 calc_roi_by_time_range。

    每个方向：1 条结算行（窗口内 SELL+REDEEM 的份额/收入汇总，ts=end-1）
    + 1 条买入行（[start-10天, end] 该方向 BUY 全额，ts=start-100，
    保证倒序结算时买入最后被倒扣）。空结算（份额与收入均为 0）跳过，
    与明细版逐笔行为一致。
    """
    pseudo: List[Dict[str, Any]] = []
    for key, entry in positions.items():
        settle_size = float(entry.get("settle_size_micros") or 0) / 1_000_000
        settle_usdc = float(entry.get("settle_usdc_micros") or 0) / 1_000_000
        buy_size = float(entry.get("buy_size_micros") or 0) / 1_000_000
        buy_usdc = float(entry.get("buy_usdc_micros") or 0) / 1_000_000
        if settle_size <= 0 and settle_usdc <= 0:
            continue  # 空结算跳过
        cid = str(entry.get("condition_id") or "")
        oidx = entry.get("outcome_index")
        parsed_cid, parsed_oidx = _parse_position_key(key)
        if not cid:
            cid = parsed_cid
        if oidx is None:
            oidx = parsed_oidx
        pseudo.append({
            "activity_type": "REDEEM", "side": "", "condition_id": cid,
            "outcome_index": oidx, "outcome": str(entry.get("outcome") or ""),
            "asset": "", "size": settle_size, "usdc_size": settle_usdc,
            "price": None, "timestamp": end - 1, "id": -1,
        })
        if buy_size > 0:
            pseudo.append({
                "activity_type": "TRADE", "side": "BUY", "condition_id": cid,
                "outcome_index": oidx, "outcome": str(entry.get("outcome") or ""),
                "asset": "", "size": buy_size, "usdc_size": buy_usdc,
                "price": None, "timestamp": start - 100, "id": -2,
            })
    return pseudo


def calculate_wallet_activity_roi_range(
    db,
    proxy_wallet: str,
    *,
    start_timestamp: int,
    end_timestamp: int,
    as_of_timestamp: Optional[int] = None,
    save_snapshot: bool = True,
) -> Dict[str, Any]:
    """按统一口径计算自定义时间区间，并返回区间仓位统计。

    主路径：以 leaderboard_user_activity_aggregates 为唯一主数据源（聚合表）。
    先惰性回填该钱包小时桶，再按"完整小时桶 SUM + 首尾边界小时明细"读聚合
    汇总、合成伪明细后复用 calc_roi_by_time_range（口径与逐笔明细完全一致）。
    聚合路径无数据或异常时回退明细表逐笔路径。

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

    agg = None
    try:
        db.ensure_aggregates_hourly_backfill(wallet)
        agg = db.list_aggregated_activity_for_range(
            wallet,
            settle_start=start,
            settle_end=end,
            buy_start=max(1, start - MATCH_LOOKBACK_SECONDS),
            buy_end=end,
        )
    except Exception as exc:  # 聚合路径异常回退明细，不阻断主流程
        agg = None

    roi_data_source = ROI_DATA_SOURCE
    window_buy = 0
    interval_settlements = 0
    if agg and agg.get("positions"):
        # 聚合主路径
        positions = agg["positions"]
        pseudo = _synthesize_aggregated_rows(positions, start, end)
        # [临时调试日志] 计算 ROI 前打印准备好的数据（聚合汇总 + 合成伪明细）。
        print(
            "[roi-debug] prepared_data=" + json.dumps(
                {
                    "wallet": wallet,
                    "start_timestamp": start,
                    "end_timestamp": end,
                    "match_lower_timestamp": max(1, start - MATCH_LOOKBACK_SECONDS),
                    "source": "aggregate",
                    "positions": positions,
                    "synthesized_rows": pseudo,
                },
                ensure_ascii=False,
                default=str,
                indent=2,
            )
        )
        item = calc_roi_by_time_range(pseudo, start, end)
        window_buy = sum(
            int(e.get("window_buy_usdc_micros") or 0)
            for e in positions.values()
        )
        interval_settlements = int(agg.get("settlement_count") or 0)
        roi_data_source = "activity_aggregate"
    else:
        # 回退明细路径（逐笔，聚合表无该钱包数据时）
        rows = db.list_leaderboard_user_activity_history(
            wallet,
            min_timestamp=max(1, start - MATCH_LOOKBACK_SECONDS),
        )
        # [临时调试日志] 计算 ROI 前打印准备数据，核对后可移除。
        print(
            "[roi-debug] prepared_data=" + json.dumps(
                {
                    "wallet": wallet,
                    "start_timestamp": start,
                    "end_timestamp": end,
                    "match_lower_timestamp": max(1, start - MATCH_LOOKBACK_SECONDS),
                    "source": "detail",
                    "row_count": len(rows),
                    "rows": rows,
                },
                ensure_ascii=False,
                default=str,
                indent=2,
            )
        )

        # 窗口内买入金额与结算数（参考字段，与 ROI 主口径一致）。
        for activity in rows:
            activity_type = str(activity.get("activity_type") or "").upper()
            side = str(activity.get("side") or "").upper()
            timestamp = int(activity.get("timestamp") or 0)
            if timestamp > end:
                break
            if activity_type == "TRADE" and side == "BUY" and start <= timestamp <= end:
                window_buy += _activity_micros(activity.get("usdc_size"))
            elif activity_type == "REDEEM" or (activity_type == "TRADE" and side == "SELL"):
                if start <= timestamp <= end:
                    interval_settlements += 1

        item = calc_roi_by_time_range(rows, start, end)

    roi_value = None if math.isnan(item.roi) else item.roi
    complete = bool(db.get_leaderboard_user_activity_hourly_sync_state(wallet).get("backfill_complete"))
    result = {
        "proxy_wallet": wallet,
        "start_timestamp": start,
        "end_timestamp": end,
        "as_of_timestamp": as_of,
        "roi_data_source": roi_data_source,
        "roi": roi_value,
        "roi_percent": roi_value * 100 if roi_value is not None else None,
        "invested_usdc_micros": int(round(item.total_cost * 1_000_000)),
        "window_buy_usdc_micros": window_buy,
        "returned_usdc_micros": int(round(item.total_income * 1_000_000)),
        "profit_usdc_micros": int(round((item.total_income - item.total_cost) * 1_000_000)),
        "total_position_usdc_micros": 0,
        "average_position_usdc_micros": 0,
        "max_position_usdc_micros": 0,
        "position_count": item.orderCount,
        "position_sample_count": 0,
        "settlement_count": interval_settlements,
        "ignored_activity_count": 0,
        "warnings": [],
        "complete": complete,
        "calculable": abs(item.total_cost) > 1e-12,
        "position_definition": "ROI 口径：按时间倒序，窗口内结算(SELL/REDEEM)收入取 usdc_size，BUY 倒扣对应方向买入金额作为成本（成本=该方向买入全额，超买部分按口径仍计入）；REDEEM 缺 outcome_index 时按 outcome 文本映射方向；结算份额未被买入覆盖部分按每股 0.5 USDC 兜底成本；ROI = (收入-成本)/成本；窗口内买入金额另见 window_buy_usdc_micros；position_count 为窗口内结算覆盖的市场/结果组合数；仓位样本统计本版本不输出（total/average/max_position 为 0）",
    }
    if save_snapshot:
        save_wallet_roi_snapshot(db, {
            "proxy_wallet": wallet,
            "as_of_timestamp": as_of,
            "recent_trades_roi_n": get_recent_trades_roi_n(),
            "roi_data_source": roi_data_source,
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
