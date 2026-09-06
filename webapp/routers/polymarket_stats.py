#!/usr/bin/env python3
"""Print per-bet and aggregate statistics for a public Polymarket wallet.

The public Data API exposes fills and positions, not the user's original CLOB
order IDs. This script therefore uses one (conditionId, outcome asset) pair as
one independent bet and aggregates all BUY/SELL fills for that bet.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib import error, parse, request


DEFAULT_BASE_URL = "https://data-api.polymarket.com"
ZERO = Decimal("0")
ACTIVITY_SLICE_SECONDS = 30 * 24 * 60 * 60


class RequestFailed(RuntimeError):
    pass


class PageLimitExceeded(RuntimeError):
    pass


def decimal(value: Any) -> Decimal:
    if value is None or value == "":
        return ZERO
    return Decimal(str(value))


def money(value: Decimal) -> str:
    return f"{value:,.2f}"


def stats_money(value: Decimal | int) -> str:
    amount = decimal(value)
    if abs(amount) > Decimal("10000"):
        return f"{amount / Decimal('10000'):,.2f} 万"
    return money(amount)


def format_elapsed_time(value: Any) -> str:
    try:
        elapsed_seconds = max(0.0, float(value))
        total_seconds = int(elapsed_seconds + 0.5)
    except (TypeError, ValueError, OverflowError):
        total_seconds = 0
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}分钟 {seconds}秒"


def shorten(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    return text[: width - 3] + "..."


class DataApi:
    def __init__(self, base_url: str, proxy: str | None, timeout: int = 30) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        handlers: list[Any] = []
        if proxy:
            handlers.append(request.ProxyHandler({"http": proxy, "https": proxy}))
        self.opener = request.build_opener(*handlers)

    def get(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        query = parse.urlencode(params, doseq=True)
        url = f"{self.base_url}{path}?{query}"
        req = request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "polymarket-stats/1.0"},
        )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with self.opener.open(req, timeout=self.timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, list):
                    raise RuntimeError(f"Unexpected response from {path}: {payload!r}")
                return payload
            except (error.URLError, error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        raise RequestFailed(f"Failed to request {url}: {last_error}")

    def paged(
        self,
        path: str,
        params: dict[str, Any],
        *,
        page_size: int,
        offset_cap: int,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            page_params = {**params, "limit": page_size, "offset": offset}
            page = self.get(path, page_params)
            rows.extend(page)
            if len(page) < page_size:
                return rows
            offset += page_size
            if offset > offset_cap:
                raise PageLimitExceeded(
                    f"{path} exceeded its offset limit ({offset_cap}). "
                    "Use a narrower activity time window for a high-volume wallet."
                )

    def paged_by_time(
        self,
        path: str,
        params: dict[str, Any],
        *,
        start: int,
        end: int,
        page_size: int,
        offset_cap: int,
        slice_seconds: int = ACTIVITY_SLICE_SECONDS,
    ) -> list[dict[str, Any]]:
        """Page a large activity history using non-overlapping time ranges."""
        first_page = self.get(
            path,
            {**params, "start": start, "end": end, "limit": 1, "offset": 0},
        )
        if not first_page:
            return []

        first_timestamp = first_page[0].get("timestamp")
        if first_timestamp is None:
            raise RuntimeError(f"{path} response does not contain a timestamp")
        cursor = max(start, int(first_timestamp))
        rows: list[dict[str, Any]] = []

        def fetch_range(range_start: int, range_end: int) -> list[dict[str, Any]]:
            try:
                return self.paged(
                    path,
                    {**params, "start": range_start, "end": range_end},
                    page_size=page_size,
                    offset_cap=offset_cap,
                )
            except PageLimitExceeded:
                if range_start >= range_end:
                    raise RuntimeError(
                        f"{path} has more than {offset_cap + page_size} records "
                        f"at timestamp {range_start}; they cannot be paged safely."
                    )
                midpoint = (range_start + range_end) // 2
                return fetch_range(range_start, midpoint) + fetch_range(midpoint + 1, range_end)

        while cursor <= end:
            range_end = min(cursor + slice_seconds - 1, end)
            rows.extend(fetch_range(cursor, range_end))
            cursor = range_end + 1
        return rows


@dataclass
class Bet:
    key: str
    condition_id: str
    asset: str
    title: str
    outcome: str
    buy_fills: int = 0
    sell_fills: int = 0
    buy_shares: Decimal = ZERO
    sell_shares: Decimal = ZERO
    invested: Decimal = ZERO
    sold_for: Decimal = ZERO
    redeemed_for: Decimal = ZERO
    current_value: Decimal = ZERO
    settled: bool = False
    settled_at: int = 0
    estimated_profit: Decimal = ZERO
    estimated: bool = False

    @property
    def returned(self) -> Decimal:
        return self.sold_for + self.redeemed_for

    @property
    def pnl(self) -> Decimal:
        return self.returned + self.current_value - self.invested + self.estimated_profit

    @property
    def result(self) -> str:
        if not self.settled:
            return "未结算"
        if self.pnl > ZERO:
            return "盈利"
        if self.pnl < ZERO:
            return "亏损"
        return "持平"


def bet_key(row: dict[str, Any]) -> str:
    condition_id = str(row.get("conditionId") or "")
    asset = str(row.get("asset") or "")
    if asset:
        return f"{condition_id}|{asset}"
    outcome = str(row.get("outcome") or row.get("outcomeIndex") or "")
    return f"{condition_id}|outcome:{outcome}"


def matching_bet(
    bets: dict[str, Bet],
    row: dict[str, Any],
) -> Bet | None:
    """Match rows even when old REDEEM records omit the asset token ID."""
    direct = bets.get(bet_key(row))
    if direct:
        return direct

    condition_id = str(row.get("conditionId") or "")
    outcome = str(row.get("outcome") or "")
    candidates = [
        bet
        for bet in bets.values()
        if not bet.estimated
        and bet.condition_id == condition_id
        and (not outcome or bet.outcome == outcome)
    ]
    return candidates[0] if len(candidates) == 1 else None


def row_timestamp(row: dict[str, Any]) -> int:
    raw = row.get("timestamp") or row.get("endDate") or row.get("end_date")
    try:
        value = float(raw)
        if value > 10_000_000_000:
            value /= 1000
        return max(0, int(value))
    except (TypeError, ValueError):
        pass

    text = str(raw or "").strip()
    if not text:
        return 0
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        value = datetime.fromisoformat(text)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return max(0, int(value.timestamp()))
    except ValueError:
        return 0


def aggregate(
    activity: Iterable[dict[str, Any]],
    positions: Iterable[dict[str, Any]],
    closed_positions: Iterable[dict[str, Any]],
) -> tuple[list[Bet], dict[str, Any]]:
    activity_rows = list(activity)
    bets: dict[str, Bet] = {}
    trade_rows = [row for row in activity_rows if row.get("type") == "TRADE"]

    for row in trade_rows:
        if row.get("side") != "BUY":
            continue
        key = bet_key(row)
        bet = bets.setdefault(
            key,
            Bet(
                key=key,
                condition_id=str(row.get("conditionId") or ""),
                asset=str(row.get("asset") or ""),
                title=str(row.get("title") or ""),
                outcome=str(row.get("outcome") or ""),
            ),
        )
        bet.buy_fills += 1
        bet.buy_shares += decimal(row.get("size"))
        bet.invested += decimal(row.get("usdcSize"))

    for row in trade_rows:
        if row.get("side") != "SELL":
            continue
        bet = matching_bet(bets, row)
        if bet:
            bet.sell_fills += 1
            bet.sell_shares += decimal(row.get("size"))
            bet.sold_for += decimal(row.get("usdcSize"))

    unmatched_redeems = 0
    estimated_redeem_profit = ZERO
    for row_index, row in enumerate(activity_rows):
        if row.get("type") != "REDEEM":
            continue
        bet = matching_bet(bets, row)
        if bet:
            bet.redeemed_for += decimal(row.get("usdcSize"))
            bet.settled = True
            bet.settled_at = max(bet.settled_at, row_timestamp(row))
        else:
            unmatched_redeems += 1
            estimated_profit = decimal(row.get("usdcSize")) / Decimal("2")
            estimated_redeem_profit += estimated_profit
            key = f"estimated-redeem:{row_index}:{bet_key(row)}"
            bets[key] = Bet(
                key=key,
                condition_id=str(row.get("conditionId") or ""),
                asset=str(row.get("asset") or ""),
                title=str(row.get("title") or "未匹配 REDEEM"),
                outcome=str(row.get("outcome") or ""),
                settled=True,
                settled_at=row_timestamp(row),
                estimated_profit=estimated_profit,
                estimated=True,
            )

    for row in closed_positions:
        bet = matching_bet(bets, row)
        if bet:
            bet.settled = True
            bet.settled_at = max(bet.settled_at, row_timestamp(row))

    for row in positions:
        bet = matching_bet(bets, row)
        if not bet:
            continue
        bet.current_value = decimal(row.get("currentValue"))
        # Resolved positions can remain in /positions until their tokens are burned.
        # A price of exactly 0 or 1 alone is not proof that the market is resolved.
        if bool(row.get("redeemable")):
            bet.settled = True

    rows = sorted(bets.values(), key=lambda bet: (bet.title, bet.outcome))
    rebates = sum(
        (
            decimal(row.get("usdcSize"))
            for row in activity_rows
            if row.get("type") in {"MAKER_REBATE", "TAKER_REBATE"}
        ),
        ZERO,
    )
    invested = sum((bet.invested for bet in rows), ZERO)
    returned = sum((bet.returned for bet in rows), ZERO)
    current_value = sum((bet.current_value for bet in rows), ZERO)
    pnl = returned + current_value - invested + estimated_redeem_profit
    stats: dict[str, Any] = {
        "bets": len(rows),
        "trade_fills": len(trade_rows),
        "buy_fills": sum(bet.buy_fills for bet in rows),
        "sell_fills": sum(bet.sell_fills for bet in rows),
        "wins": sum(bet.result == "盈利" for bet in rows),
        "losses": sum(bet.result == "亏损" for bet in rows),
        "flats": sum(bet.result == "持平" for bet in rows),
        "open": sum(bet.result == "未结算" for bet in rows),
        "invested": invested,
        "returned": returned,
        "current_value": current_value,
        "pnl": pnl,
        "rebates": rebates,
        "pnl_with_rebates": pnl + rebates,
        "unmatched_redeems": unmatched_redeems,
        "estimated_redeem_profit": estimated_redeem_profit,
    }
    return rows, stats


def aggregate_activity_summaries(
    activity_aggregates: Iterable[dict[str, Any]],
    rebate_summary: dict[str, Any],
    unmatched_redeems: Iterable[dict[str, Any]],
    positions: Iterable[dict[str, Any]],
    closed_positions: Iterable[dict[str, Any]],
) -> tuple[list[Bet], dict[str, Any]]:
    """使用本地仓位级 activity 聚合生成与逐条 activity 相同口径的统计。"""
    aggregate_rows = list(activity_aggregates)
    bets: dict[str, Bet] = {}

    for row in aggregate_rows:
        buy_fills = int(row.get("buyFills") or 0)
        if buy_fills <= 0:
            continue
        key = str(row.get("positionKey") or bet_key(row))
        bets[key] = Bet(
            key=key,
            condition_id=str(row.get("conditionId") or ""),
            asset=str(row.get("asset") or ""),
            title=str(row.get("title") or ""),
            outcome=str(row.get("outcome") or ""),
            buy_fills=buy_fills,
            buy_shares=decimal(row.get("buyShares")),
            invested=decimal(row.get("investedUsdc")),
        )

    for row in aggregate_rows:
        sell_fills = int(row.get("sellFills") or 0)
        if sell_fills <= 0:
            continue
        bet = matching_bet(bets, row)
        if bet:
            bet.sell_fills += sell_fills
            bet.sell_shares += decimal(row.get("sellShares"))
            bet.sold_for += decimal(row.get("soldUsdc"))

    for row in aggregate_rows:
        redeem_count = int(row.get("redeemCount") or 0)
        if redeem_count <= 0:
            continue
        bet = matching_bet(bets, row)
        if bet:
            bet.redeemed_for += decimal(row.get("redeemedUsdc"))
            bet.settled = True
            bet.settled_at = max(
                bet.settled_at,
                int(row.get("latestRedeemTimestamp") or 0),
            )

    unmatched_count = 0
    estimated_redeem_profit = ZERO
    for row_index, row in enumerate(unmatched_redeems):
        bet = matching_bet(bets, row)
        if bet:
            bet.redeemed_for += decimal(row.get("usdcSize"))
            bet.settled = True
            bet.settled_at = max(bet.settled_at, row_timestamp(row))
            continue
        unmatched_count += 1
        estimated_profit = decimal(row.get("usdcSize")) / Decimal("2")
        estimated_redeem_profit += estimated_profit
        key = f"estimated-redeem:{row.get('recordKey') or row_index}:{bet_key(row)}"
        bets[key] = Bet(
            key=key,
            condition_id=str(row.get("conditionId") or ""),
            asset=str(row.get("asset") or ""),
            title=str(row.get("title") or "未匹配 REDEEM"),
            outcome=str(row.get("outcome") or ""),
            settled=True,
            settled_at=row_timestamp(row),
            estimated_profit=estimated_profit,
            estimated=True,
        )

    for row in closed_positions:
        bet = matching_bet(bets, row)
        if bet:
            bet.settled = True
            bet.settled_at = max(bet.settled_at, row_timestamp(row))

    for row in positions:
        bet = matching_bet(bets, row)
        if not bet:
            continue
        bet.current_value = decimal(row.get("currentValue"))
        if bool(row.get("redeemable")):
            bet.settled = True

    rows = sorted(bets.values(), key=lambda bet: (bet.title, bet.outcome))
    rebates = (
        decimal(rebate_summary.get("makerRebateUsdc"))
        + decimal(rebate_summary.get("takerRebateUsdc"))
    )
    invested = sum((bet.invested for bet in rows), ZERO)
    returned = sum((bet.returned for bet in rows), ZERO)
    current_value = sum((bet.current_value for bet in rows), ZERO)
    pnl = returned + current_value - invested + estimated_redeem_profit
    stats: dict[str, Any] = {
        "bets": len(rows),
        "trade_fills": sum(int(row.get("tradeFills") or 0) for row in aggregate_rows),
        "buy_fills": sum(bet.buy_fills for bet in rows),
        "sell_fills": sum(bet.sell_fills for bet in rows),
        "wins": sum(bet.result == "盈利" for bet in rows),
        "losses": sum(bet.result == "亏损" for bet in rows),
        "flats": sum(bet.result == "持平" for bet in rows),
        "open": sum(bet.result == "未结算" for bet in rows),
        "invested": invested,
        "returned": returned,
        "current_value": current_value,
        "pnl": pnl,
        "rebates": rebates,
        "pnl_with_rebates": pnl + rebates,
        "unmatched_redeems": unmatched_count,
        "estimated_redeem_profit": estimated_redeem_profit,
    }
    return rows, stats


def calculate_recent_rois(
    bets: Iterable[Bet],
    now_timestamp: int | None = None,
) -> dict[str, Any]:
    rows = list(bets)
    now_timestamp = int(time.time()) if now_timestamp is None else int(now_timestamp)

    def settled_performance(seconds: int) -> tuple[int, Decimal, Decimal, Decimal]:
        cutoff = now_timestamp - seconds
        period_bets = [
            bet
            for bet in rows
            if bet.settled and cutoff <= bet.settled_at <= now_timestamp
        ]
        invested = sum((bet.invested for bet in period_bets), ZERO)
        profit = sum((bet.pnl for bet in period_bets), ZERO)
        roi = profit / invested if invested else ZERO
        return len(period_bets), invested, profit, roi

    day_positions, day_invested, day_profit, day_roi = settled_performance(24 * 60 * 60)
    week_positions, week_invested, week_profit, week_roi = settled_performance(7 * 24 * 60 * 60)
    month_positions, month_invested, month_profit, month_roi = settled_performance(30 * 24 * 60 * 60)

    return {
        "recent_24h_positions": day_positions,
        "recent_24h_invested": day_invested,
        "recent_24h_profit": day_profit,
        "recent_24h_roi": day_roi,
        "recent_week_positions": week_positions,
        "recent_week_invested": week_invested,
        "recent_week_profit": week_profit,
        "recent_week_roi": week_roi,
        "recent_month_positions": month_positions,
        "recent_month_invested": month_invested,
        "recent_month_profit": month_profit,
        "recent_month_roi": month_roi,
    }


def bet_summary(bet: Bet) -> dict[str, Any]:
    return {
        "title": bet.title,
        "outcome": bet.outcome,
        "settled_at": bet.settled_at,
        "trade_volume": float(bet.invested),
        "net_profit": float(bet.pnl),
        "roi": float(bet.pnl / bet.invested) if bet.invested else 0.0,
        "estimated": bet.estimated,
    }


def build_summary(
    bets: list[Bet],
    stats: dict[str, Any],
    recent_rois: dict[str, Any],
) -> dict[str, Any]:
    invested = stats["invested"]
    pnl = stats["pnl"]
    assert isinstance(invested, Decimal)
    assert isinstance(pnl, Decimal)
    profits = sorted((bet for bet in bets if bet.pnl > ZERO), key=lambda bet: bet.pnl, reverse=True)
    losses = sorted((bet for bet in bets if bet.pnl < ZERO), key=lambda bet: bet.pnl)
    total_roi = stats.get("activity_total_roi")
    if total_roi is None and "activity_total_roi_calculable" not in stats:
        total_roi = float(pnl / invested) if invested else 0.0
    roi_status = dict(stats.get("roi_status") or {})
    summary = {
        "data_source": str(stats.get("data_source") or "activity_raw"),
        "history_complete": bool(stats.get("activity_history_complete")),
        "elapsed_seconds": float(stats.get("elapsed_seconds") or 0),
        "total_predictions": int(stats["bets"]),
        "total_volume": float(invested),
        "net_profit": float(pnl),
        "total_roi": None if total_roi is None else float(total_roi),
        "roi_data_source": str(stats.get("roi_data_source") or ""),
        "roi_as_of": stats.get("roi_as_of"),
        "roi_status": roi_status,
        "user_name": str(stats.get("user_name") or ""),
        "user_id": str(stats.get("user_id") or ""),
        "recent_24h_positions": int(recent_rois["recent_24h_positions"]),
        "recent_24h_invested": float(recent_rois["recent_24h_invested"]),
        "recent_24h_profit": float(recent_rois["recent_24h_profit"]),
        "recent_24h_roi": (
            None if recent_rois["recent_24h_roi"] is None
            else float(recent_rois["recent_24h_roi"])
        ),
        "recent_week_positions": int(recent_rois["recent_week_positions"]),
        "recent_week_invested": float(recent_rois["recent_week_invested"]),
        "recent_week_profit": float(recent_rois["recent_week_profit"]),
        "recent_week_roi": (
            None if recent_rois["recent_week_roi"] is None
            else float(recent_rois["recent_week_roi"])
        ),
        "recent_month_positions": int(recent_rois["recent_month_positions"]),
        "recent_month_invested": float(recent_rois["recent_month_invested"]),
        "recent_month_profit": float(recent_rois["recent_month_profit"]),
        "recent_month_roi": (
            None if recent_rois["recent_month_roi"] is None
            else float(recent_rois["recent_month_roi"])
        ),
        "top_5_profits": [bet_summary(bet) for bet in profits[:5]],
        "top_5_losses": [bet_summary(bet) for bet in losses[:5]],
    }
    status_fields = {
        "day": "recent_24h_roi",
        "week": "recent_week_roi",
        "month": "recent_month_roi",
        "all": "total_roi",
    }
    for period, prefix in status_fields.items():
        status = roi_status.get(period) or {}
        summary[f"{prefix}_complete"] = bool(status.get("complete"))
        summary[f"{prefix}_calculable"] = bool(status.get("calculable"))
    return summary


def print_table(bets: list[Bet]) -> None:
    print("\n逐单结果（按 conditionId + Outcome 聚合）")
    print("-" * 120)
    print(f"{'市场':<49} {'选择':<10} {'成交':>6} {'投资(USDC)':>16} {'回款/现值':>16} {'盈亏(USDC)':>16} {'结果':>8}")
    print("-" * 120)
    for bet in bets:
        value = bet.returned + bet.current_value
        print(
            f"{shorten(bet.title, 47):<49} "
            f"{shorten(bet.outcome, 8):<10} "
            f"{bet.buy_fills + bet.sell_fills:>6} "
            f"{money(bet.invested):>16} "
            f"{money(value):>16} "
            f"{money(bet.pnl):>16} "
            f"{bet.result:>8}"
        )
    print("-" * 120)


def print_stats(
    stats: dict[str, Any],
    recent_rois: dict[str, Any] | None = None,
) -> None:
    invested = stats["invested"]
    pnl = stats["pnl"]
    assert isinstance(invested, Decimal)
    assert isinstance(pnl, Decimal)
    total_roi_value = stats.get("activity_total_roi")
    roi = (
        None
        if total_roi_value is None and stats.get("activity_total_roi_calculable") is False
        else decimal(total_roi_value) * 100
        if total_roi_value is not None
        else pnl / invested * 100
        if invested else ZERO
    )

    def format_roi(value: Any) -> str:
        return "--" if value is None else f"{decimal(value) * 100:.2f}%"

    print("\n统计结果")
    print(f"用户名:             {stats.get('user_name') or '-'}")
    print(f"用户ID:             {stats.get('user_id') or '-'}")
    print(f"独立下注持仓:       {stats['bets']} 单")
    print(f"原始成交记录:       {stats['trade_fills']} 条（BUY {stats['buy_fills']} / SELL {stats['sell_fills']}）")
    print(f"统计耗时:           {format_elapsed_time(stats.get('elapsed_seconds', 0))}")
    print(f"盈利 / 亏损 / 持平: {stats['wins']} / {stats['losses']} / {stats['flats']} 单")
    print(f"未结算持仓:         {stats['open']} 单")
    print(f"总投资:             {stats_money(invested)} USDC")
    print(f"已回款:             {stats_money(stats['returned'])} USDC")
    print(f"未结算持仓现值:     {stats_money(stats['current_value'])} USDC")
    print(f"下注净盈亏:         {stats_money(pnl)} USDC")
    if recent_rois is not None:
        print(
            f"最近24小时ROI:      {format_roi(recent_rois['recent_24h_roi'])} | "
            f"投资金额: {stats_money(recent_rois['recent_24h_invested'])} USDC | "
            f"收益金额: {stats_money(recent_rois['recent_24h_profit'])} USDC |" 
            f"持仓量: {recent_rois['recent_24h_positions']} 单 "
        )
        print(
            f"周ROI:               {format_roi(recent_rois['recent_week_roi'])} | "
            f"投资金额: {stats_money(recent_rois['recent_week_invested'])} USDC | "
            f"收益金额: {stats_money(recent_rois['recent_week_profit'])} USDC |"
            f"持仓量: {recent_rois['recent_week_positions']} 单  "
        )
        print(
            f"月ROI:               {format_roi(recent_rois['recent_month_roi'])} | "
            f"投资金额: {stats_money(recent_rois['recent_month_invested'])} USDC | "
            f"收益金额: {stats_money(recent_rois['recent_month_profit'])} USDC |"
            f"持仓量: {recent_rois['recent_month_positions']} 单  "
        )
    print(
        f"总ROI:               {'--' if roi is None else f'{roi:.2f}%'} | "
        f"投资金额: {stats_money(invested)} USDC | "
        f"收益金额: {stats_money(pnl)} USDC"
    )
    roi_status = stats.get("roi_status") or {}
    incomplete_periods = [
        label
        for period, label in (("day", "最近24小时"), ("week", "周"), ("month", "月"), ("all", "总"))
        if not bool((roi_status.get(period) or {}).get("complete"))
    ]
    if roi_status and incomplete_periods:
        print("ROI提示:             " + "、".join(incomplete_periods) + "历史数据不完整")
    print(f"Maker/Taker 返佣:   {stats_money(stats['rebates'])} USDC")
    print(f"含返佣净盈亏:       {stats_money(stats['pnl_with_rebates'])} USDC")
    if stats["unmatched_redeems"]:
        print(
            f"警告: 有 {stats['unmatched_redeems']} 条 REDEEM 无法匹配到 BUY，"
            f"已按 REDEEM 金额的 50% 估算盈利，"
            f"共 {stats_money(stats['estimated_redeem_profit'])} USDC。"
        )


def fetch_wallet(api: DataApi, wallet: str) -> tuple[list[dict[str, Any]], ...]:
    activity = api.paged_by_time(
        "/activity",
        {
            "user": wallet,
            "excludeDepositsWithdrawals": "true",
            "sortBy": "TIMESTAMP",
            "sortDirection": "ASC",
        },
        start=1,
        end=int(time.time()),
        page_size=500,
        offset_cap=5000,
    )
    positions = fetch_positions(api, wallet)
    closed = api.paged(
        "/closed-positions",
        {"user": wallet, "sortBy": "TIMESTAMP", "sortDirection": "ASC"},
        page_size=50,
        offset_cap=100000,
    )
    return activity, positions, closed


def fetch_positions(api: DataApi, wallet: str) -> list[dict[str, Any]]:
    """只获取当前持仓，供本地历史统计补充未结算持仓现值。"""
    return api.paged(
        "/positions",
        {
            "user": wallet,
            "sizeThreshold": 0,
            "includeArchived": "true",
            "sortBy": "CASHPNL",
            "sortDirection": "ASC",
        },
        page_size=500,
        offset_cap=10000,
    )


def user_name_from_rows(*row_groups: Iterable[dict[str, Any]]) -> str:
    for rows in row_groups:
        for row in rows:
            user_name = str(
                row.get("name")
                or row.get("userName")
                or row.get("username")
                or row.get("pseudonym")
                or ""
            ).strip()
            if user_name:
                return user_name
    return ""


def analyze_wallet_from_data(
    wallet: str,
    activity: Iterable[dict[str, Any]],
    positions: Iterable[dict[str, Any]],
    closed_positions: Iterable[dict[str, Any]],
    now_timestamp: int | None = None,
    *,
    started_at: float | None = None,
) -> tuple[list[Bet], dict[str, Any], dict[str, Any]]:
    """使用已经准备好的数据执行统一统计逻辑。"""
    started_at = time.perf_counter() if started_at is None else started_at
    activity_rows = list(activity)
    position_rows = list(positions)
    closed_rows = list(closed_positions)
    bets, stats = aggregate(activity_rows, position_rows, closed_rows)
    stats["user_name"] = user_name_from_rows(activity_rows, position_rows, closed_rows)
    stats["user_id"] = wallet
    stats["data_source"] = "activity_raw"
    stats["activity_history_complete"] = True
    recent_rois = calculate_recent_rois(bets, now_timestamp)
    stats["elapsed_seconds"] = time.perf_counter() - started_at
    return bets, stats, recent_rois


def analyze_wallet_from_aggregates(
    wallet: str,
    aggregate_bundle: dict[str, Any],
    positions: Iterable[dict[str, Any]],
    closed_positions: Iterable[dict[str, Any]],
    now_timestamp: int | None = None,
    *,
    started_at: float | None = None,
) -> tuple[list[Bet], dict[str, Any], dict[str, Any]]:
    """使用本地 activity 聚合执行单账号统计，不读取原始 activity 表。"""
    started_at = time.perf_counter() if started_at is None else started_at
    position_rows = list(positions)
    closed_rows = list(closed_positions)
    bets, stats = aggregate_activity_summaries(
        aggregate_bundle.get("positions") or [],
        aggregate_bundle.get("rebates") or {},
        aggregate_bundle.get("unmatched_redeems") or [],
        position_rows,
        closed_rows,
    )
    stats["user_name"] = user_name_from_rows(position_rows, closed_rows)
    stats["user_id"] = wallet
    stats["data_source"] = "activity_aggregate"
    stats["activity_history_complete"] = bool(aggregate_bundle.get("history_complete"))
    recent_rois = calculate_recent_rois(bets, now_timestamp)
    stats["elapsed_seconds"] = time.perf_counter() - started_at
    return bets, stats, recent_rois


def analyze_wallet(
    wallet: str,
    api: DataApi | None = None,
    now_timestamp: int | None = None,
    *,
    db: Any = None,
    history_api: Any = None,
) -> tuple[list[Bet], dict[str, Any], dict[str, Any]]:
    """同步增量历史后，使用本地聚合统计并以小时现金流计算 ROI。"""
    from src.utils.database import Database
    from webapp.services.account_activity_roi import (
        apply_activity_rois_to_recent_stats,
        sync_and_calculate_wallet_activity_rois,
    )

    started_at = time.perf_counter()
    if api is None:
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        api = DataApi(DEFAULT_BASE_URL, proxy)
    database = db or Database()
    as_of = int(time.time()) if now_timestamp is None else int(now_timestamp)
    roi_sync = sync_and_calculate_wallet_activity_rois(
        database,
        wallet,
        api=history_api,
        as_of_timestamp=as_of,
    )
    aggregate_bundle = database.get_leaderboard_user_activity_aggregate_bundle(wallet)
    closed_positions = database.list_leaderboard_user_closed_positions(
        wallet,
        limit=20000,
        offset=0,
        sort_by="timestamp",
        sort_dir="asc",
    )
    bets, stats, recent_rois = analyze_wallet_from_aggregates(
        wallet,
        aggregate_bundle,
        fetch_positions(api, wallet),
        closed_positions,
        as_of,
        started_at=started_at,
    )
    tracker = database.get_leaderboard_tracker(wallet) or {}
    if not stats.get("user_name"):
        stats["user_name"] = str(tracker.get("user_name") or "")
    roi_result = roi_sync["roi"]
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
    return bets, stats, recent_rois


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="统计 Polymarket 公开钱包的逐单投资和盈亏")
    parser.add_argument("wallet", help="0x 开头的 Polymarket profile/proxy wallet 地址")
    parser.add_argument(
        "--proxy",
        default=os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"),
        help="可选 HTTP(S) 代理，例如 http://127.0.0.1:7890",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Data API 地址（默认 {DEFAULT_BASE_URL}）",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    wallet = args.wallet.lower()
    if len(wallet) != 42 or not wallet.startswith("0x"):
        print("钱包地址格式错误：需要 0x 开头并包含 40 个十六进制字符。", file=sys.stderr)
        return 2
    try:
        int(wallet[2:], 16)
    except ValueError:
        print("钱包地址包含非十六进制字符。", file=sys.stderr)
        return 2

    try:
        bets, stats, recent_rois = analyze_wallet(
            wallet,
            DataApi(args.base_url, args.proxy),
        )
    except RequestFailed as exc:
        print(f"查询失败：{exc}", file=sys.stderr)
        print(
            "如果当前网络无法访问 Polymarket，请连接可访问该站点的网络，"
            "或传入 --proxy http://127.0.0.1:端口。",
            file=sys.stderr,
        )
        return 1
    except RuntimeError as exc:
        print(f"统计失败：{exc}", file=sys.stderr)
        return 1

    print(f"钱包: {wallet}")
    print_table(bets)
    print_stats(stats, recent_rois)
    print("\n说明：公共 Data API 不包含原始 CLOB orderId，因此这里的“单”是独立市场 Outcome 持仓。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
