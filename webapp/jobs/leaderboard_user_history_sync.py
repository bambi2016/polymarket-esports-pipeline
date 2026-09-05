"""将排行榜去重用户的 Polymarket 历史记录增量同步到本地数据库。"""

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.utils.external_apis import DATA_ACTIVITY_API, DATA_CLOSED_POSITIONS_API


ACTIVITY_RECORD_LIMIT = 100000
CLOSED_POSITION_RECORD_LIMIT = 20000
ACTIVITY_PAGE_SIZE = 500
ACTIVITY_OFFSET_CAP = 5000
CLOSED_POSITION_PAGE_SIZE = 50
CLOSED_POSITION_OFFSET_CAP = 100000
ACTIVITY_WINDOW_SECONDS = 30 * 24 * 60 * 60
INCREMENTAL_OVERLAP_SECONDS = 24 * 60 * 60
REQUEST_TIMEOUT_SECONDS = 30


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _integer(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _timestamp(row: Dict[str, Any]) -> int:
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


def _record_hash(prefix: str, values: List[Any]) -> str:
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":"), default=str)
    return f"{prefix}:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def normalize_closed_position(row: Dict[str, Any]) -> Dict[str, Any]:
    timestamp = _timestamp(row)
    record_key = _record_hash("closed", [
        row.get("conditionId"),
        row.get("asset"),
        row.get("outcomeIndex"),
        row.get("outcome"),
        timestamp,
        row.get("endDate") or row.get("end_date"),
    ])
    return {
        "record_key": record_key,
        "condition_id": str(row.get("conditionId") or ""),
        "asset": str(row.get("asset") or ""),
        "title": str(row.get("title") or ""),
        "slug": str(row.get("slug") or ""),
        "event_slug": str(row.get("eventSlug") or row.get("event_slug") or ""),
        "outcome": str(row.get("outcome") or ""),
        "outcome_index": _integer(row.get("outcomeIndex")),
        "avg_price": _number(row.get("avgPrice")),
        "total_bought": _number(row.get("totalBought")),
        "realized_pnl": _number(row.get("realizedPnl")),
        "end_date": str(row.get("endDate") or row.get("end_date") or ""),
        "timestamp": timestamp,
        "raw_data": row,
    }


def normalize_activity(row: Dict[str, Any]) -> Dict[str, Any]:
    timestamp = _timestamp(row)
    transaction_hash = str(
        row.get("transactionHash") or row.get("transaction_hash") or row.get("txHash") or ""
    )
    record_key = _record_hash("activity", [
        transaction_hash,
        row.get("type"),
        row.get("side"),
        row.get("conditionId"),
        row.get("asset"),
        timestamp,
        row.get("size"),
        row.get("usdcSize"),
        row.get("price"),
        row.get("outcome"),
    ])
    return {
        "record_key": record_key,
        "activity_type": str(row.get("type") or ""),
        "side": str(row.get("side") or ""),
        "condition_id": str(row.get("conditionId") or ""),
        "asset": str(row.get("asset") or ""),
        "title": str(row.get("title") or ""),
        "slug": str(row.get("slug") or ""),
        "event_slug": str(row.get("eventSlug") or row.get("event_slug") or ""),
        "outcome": str(row.get("outcome") or ""),
        "outcome_index": _integer(row.get("outcomeIndex")),
        "size": _number(row.get("size")),
        "usdc_size": _number(row.get("usdcSize")),
        "price": _number(row.get("price")),
        "transaction_hash": transaction_hash,
        "timestamp": timestamp,
        "raw_data": row,
    }


def _dedupe_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    deduped: Dict[str, Dict[str, Any]] = {}
    for record in records:
        deduped.setdefault(str(record.get("record_key") or ""), record)
    return [record for key, record in deduped.items() if key]


class PolymarketHistoryApi:
    def __init__(self, session=None, timeout: int = REQUEST_TIMEOUT_SECONDS):
        self.session = session or requests.Session()
        self.timeout = timeout

    def get_activity(self, wallet: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self._get(DATA_ACTIVITY_API, wallet, params)

    def get_closed_positions(self, wallet: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self._get(DATA_CLOSED_POSITIONS_API, wallet, params)

    def _get(self, url: str, wallet: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        last_error = None
        for attempt in range(3):
            try:
                response = self.session.get(
                    url,
                    params={"user": wallet, **params},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list):
                    raise RuntimeError(f"Polymarket 返回格式异常: {type(data).__name__}")
                return data
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"请求 Polymarket 历史数据失败: {last_error}")


def _page_activity_range(
    api: PolymarketHistoryApi,
    wallet: str,
    start: int,
    end: int,
    max_rows: int,
) -> Tuple[List[Dict[str, Any]], bool]:
    rows: List[Dict[str, Any]] = []
    offset = 0
    while len(rows) < max_rows:
        requested = min(ACTIVITY_PAGE_SIZE, max_rows - len(rows))
        page = api.get_activity(wallet, {
            "start": start,
            "end": end,
            "sortBy": "TIMESTAMP",
            "sortDirection": "DESC",
            "limit": requested,
            "offset": offset,
        })
        rows.extend(page)
        if len(page) < requested:
            return rows, False
        if len(rows) >= max_rows:
            return rows, True
        offset += len(page)
        if offset > ACTIVITY_OFFSET_CAP:
            return rows, True
    return rows, True


def _fetch_activity_range(
    api: PolymarketHistoryApi,
    wallet: str,
    start: int,
    end: int,
    max_rows: int,
) -> Tuple[List[Dict[str, Any]], bool]:
    if max_rows <= 0:
        return [], True

    if max_rows > ACTIVITY_OFFSET_CAP:
        overflow_probe = api.get_activity(wallet, {
            "start": start,
            "end": end,
            "sortBy": "TIMESTAMP",
            "sortDirection": "DESC",
            "limit": 1,
            "offset": ACTIVITY_OFFSET_CAP,
        })
        if overflow_probe:
            if start >= end:
                rows, _ = _page_activity_range(
                    api,
                    wallet,
                    start,
                    end,
                    min(max_rows, ACTIVITY_OFFSET_CAP + 1),
                )
                return rows, True
            midpoint = (start + end) // 2
            newer, newer_limited = _fetch_activity_range(
                api,
                wallet,
                midpoint + 1,
                end,
                max_rows,
            )
            if newer_limited or len(newer) >= max_rows:
                return newer[:max_rows], True
            older, older_limited = _fetch_activity_range(
                api,
                wallet,
                start,
                midpoint,
                max_rows - len(newer),
            )
            return newer + older, older_limited

    return _page_activity_range(api, wallet, start, end, max_rows)


def fetch_recent_activity(
    api: PolymarketHistoryApi,
    wallet: str,
    max_records: int,
    *,
    now_timestamp: Optional[int] = None,
    earliest_timestamp: int = 0,
) -> Tuple[List[Dict[str, Any]], bool]:
    """获取最近活动；首次按月倒推，增量时仅读取带重叠的时间窗口。"""
    target = max(1, int(max_records)) + 1
    now_timestamp = int(time.time()) if now_timestamp is None else int(now_timestamp)
    if earliest_timestamp > 0:
        rows, limited = _fetch_activity_range(
            api,
            wallet,
            max(1, earliest_timestamp),
            now_timestamp,
            target,
        )
        return rows[:max_records], bool(limited or len(rows) > max_records)

    first_page = api.get_activity(wallet, {
        "start": 1,
        "end": now_timestamp,
        "sortBy": "TIMESTAMP",
        "sortDirection": "ASC",
        "limit": 1,
        "offset": 0,
    })
    if not first_page:
        return [], False
    oldest_timestamp = max(1, _timestamp(first_page[0]))

    rows: List[Dict[str, Any]] = []
    window_end = now_timestamp
    while window_end >= oldest_timestamp and len(rows) < target:
        window_start = max(oldest_timestamp, window_end - ACTIVITY_WINDOW_SECONDS + 1)
        part, limited = _fetch_activity_range(
            api,
            wallet,
            window_start,
            window_end,
            target - len(rows),
        )
        rows.extend(part)
        if len(rows) >= target:
            return rows[:max_records], True
        if limited:
            return rows[:max_records], True
        if window_start == oldest_timestamp:
            break
        window_end = window_start - 1
    return rows[:max_records], False


def fetch_recent_closed_positions(
    api: PolymarketHistoryApi,
    db,
    wallet: str,
    max_records: int,
    *,
    incremental: bool,
) -> Tuple[List[Dict[str, Any]], bool]:
    """获取最近结束持仓；增量模式遇到一整页本地记录后停止。"""
    target = max(1, int(max_records)) + 1
    rows: List[Dict[str, Any]] = []
    offset = 0
    while len(rows) < target:
        requested = min(CLOSED_POSITION_PAGE_SIZE, target - len(rows))
        page = api.get_closed_positions(wallet, {
            "sortBy": "TIMESTAMP",
            "sortDirection": "DESC",
            "limit": requested,
            "offset": offset,
        })
        normalized_page = [normalize_closed_position(row) for row in page]
        rows.extend(page)
        if incremental and normalized_page:
            page_keys = [record["record_key"] for record in normalized_page]
            existing = db.get_existing_leaderboard_history_keys(
                wallet,
                "closed_positions",
                page_keys,
            )
            if len(existing) == len(set(page_keys)):
                return rows[:max_records], False
        if len(page) < requested:
            return rows[:max_records], False
        if len(rows) >= target:
            return rows[:max_records], True
        offset += len(page)
        if offset > CLOSED_POSITION_OFFSET_CAP:
            return rows[:max_records], True
    return rows[:max_records], True


def _sync_wallet(
    db,
    api: PolymarketHistoryApi,
    wallet: str,
    *,
    activity_limit: int,
    closed_position_limit: int,
    now_timestamp: Optional[int],
) -> Dict[str, Any]:
    result: Dict[str, Any] = {"wallet": wallet, "errors": []}

    activity_state = db.get_leaderboard_user_history_state(wallet, "activity")
    result["activity_history_truncated"] = bool(activity_state["history_truncated"])
    try:
        earliest_timestamp = 0
        if activity_state["record_count"] and activity_state["latest_timestamp"]:
            earliest_timestamp = max(
                1,
                activity_state["latest_timestamp"] - INCREMENTAL_OVERLAP_SECONDS,
            )
        activity_rows, activity_limited = fetch_recent_activity(
            api,
            wallet,
            activity_limit,
            now_timestamp=now_timestamp,
            earliest_timestamp=earliest_timestamp,
        )
        activity_records = _dedupe_records([normalize_activity(row) for row in activity_rows])
        result["activity"] = db.upsert_leaderboard_user_activity(
            wallet,
            activity_records,
            max_records=activity_limit,
            history_truncated=bool(activity_state["history_truncated"] or activity_limited),
        )
        result["activity_history_truncated"] = bool(result["activity"]["history_truncated"])
    except Exception as exc:
        result["errors"].append(f"交易记录: {exc}")

    closed_state = db.get_leaderboard_user_history_state(wallet, "closed_positions")
    result["closed_history_truncated"] = bool(closed_state["history_truncated"])
    try:
        closed_rows, closed_limited = fetch_recent_closed_positions(
            api,
            db,
            wallet,
            closed_position_limit,
            incremental=closed_state["record_count"] > 0,
        )
        closed_records = _dedupe_records([normalize_closed_position(row) for row in closed_rows])
        result["closed_positions"] = db.upsert_leaderboard_user_closed_positions(
            wallet,
            closed_records,
            max_records=closed_position_limit,
            history_truncated=bool(closed_state["history_truncated"] or closed_limited),
        )
        result["closed_history_truncated"] = bool(result["closed_positions"]["history_truncated"])
    except Exception as exc:
        result["errors"].append(f"结束持仓: {exc}")

    return result


def sync_leaderboard_user_histories(
    *,
    db=None,
    api: Optional[PolymarketHistoryApi] = None,
    wallets: Optional[List[str]] = None,
    activity_limit: int = ACTIVITY_RECORD_LIMIT,
    closed_position_limit: int = CLOSED_POSITION_RECORD_LIMIT,
    now_timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """同步排行榜全部去重用户，并汇总超限与失败用户数量。"""
    from src.utils.database import Database

    started_at = time.perf_counter()
    db = db or Database()
    api = api or PolymarketHistoryApi()
    target_wallets = sorted({
        str(wallet or "").strip().lower()
        for wallet in (wallets if wallets is not None else db.get_leaderboard_tracker_wallets())
        if str(wallet or "").strip()
    })

    activity_truncated_wallets = set()
    closed_truncated_wallets = set()
    failed_wallets = set()
    activity_inserted = 0
    closed_inserted = 0
    errors = []

    for index, wallet in enumerate(target_wallets, start=1):
        print(f"[排行榜用户历史同步] {index}/{len(target_wallets)} {wallet}")
        wallet_result = _sync_wallet(
            db,
            api,
            wallet,
            activity_limit=activity_limit,
            closed_position_limit=closed_position_limit,
            now_timestamp=now_timestamp,
        )
        activity_result = wallet_result.get("activity") or {}
        closed_result = wallet_result.get("closed_positions") or {}
        activity_inserted += int(activity_result.get("inserted") or 0)
        closed_inserted += int(closed_result.get("inserted") or 0)
        if wallet_result.get("activity_history_truncated"):
            activity_truncated_wallets.add(wallet)
        if wallet_result.get("closed_history_truncated"):
            closed_truncated_wallets.add(wallet)
        if wallet_result["errors"]:
            failed_wallets.add(wallet)
            errors.append({"wallet": wallet, "errors": wallet_result["errors"]})

    oversized_wallets = activity_truncated_wallets | closed_truncated_wallets
    result = {
        "status": "ok" if not failed_wallets else "warning",
        "total_users": len(target_wallets),
        "synced_users": len(target_wallets) - len(failed_wallets),
        "failed_users": len(failed_wallets),
        "activity_inserted": activity_inserted,
        "closed_positions_inserted": closed_inserted,
        "activity_over_limit_users": len(activity_truncated_wallets),
        "closed_positions_over_limit_users": len(closed_truncated_wallets),
        "any_history_over_limit_users": len(oversized_wallets),
        "errors": errors[:100],
        "elapsed_seconds": round(time.perf_counter() - started_at, 3),
    }
    print(
        "[排行榜用户历史同步] 完成: "
        f"用户 {result['total_users']}，成功 {result['synced_users']}，失败 {result['failed_users']}；"
        f"交易记录超 10 万 {result['activity_over_limit_users']} 人，"
        f"结束持仓超 2 万 {result['closed_positions_over_limit_users']} 人，"
        f"任一超限 {result['any_history_over_limit_users']} 人。"
    )
    return result
