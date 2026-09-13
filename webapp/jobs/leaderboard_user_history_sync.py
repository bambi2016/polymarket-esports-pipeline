"""将排行榜去重用户的 Polymarket 历史记录增量同步到本地数据库。"""

import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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
# 显式窗口（用户诊断）拉取时，若本地最新活动早于用户起点，
# 拉取起点向前补 1 天，避免本地最新与用户起点之间的边界数据丢失。
ACTIVITY_FETCH_LOOKBACK_SECONDS = 24 * 60 * 60
REQUEST_TIMEOUT_SECONDS = 30
HISTORY_SYNC_WORKERS = 10
_WORKER_LOCAL = threading.local()
_WALLET_LOCKS: Dict[str, threading.Lock] = {}
_WALLET_LOCKS_GUARD = threading.Lock()


def activity_storage_mode() -> str:
    # FIFO ROI needs the chronological BUY/SELL/REDEEM rows, so keep raw
    # activity by default. Existing deployments may still opt into aggregate_only.
    mode = os.getenv("POLYMARKET_ACTIVITY_STORAGE_MODE", "dual_write").strip().lower()
    return mode if mode in {"dual_write", "aggregate_only"} else "dual_write"


def _wallet_lock(wallet: str) -> threading.Lock:
    with _WALLET_LOCKS_GUARD:
        return _WALLET_LOCKS.setdefault(wallet, threading.Lock())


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
        row.get("outcomeIndex"),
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
# 1789139877
# 1789139624
# 1788975729

    def get_activity(self, wallet: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        params["type"]="TRADE,REDEEM"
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
    start_timestamp: int = 0,
    end_timestamp: int = 0,
) -> Tuple[List[Dict[str, Any]], bool]:
    """获取最近活动；首次按月倒推，增量时仅读取带重叠的时间窗口。

    显式传入 start_timestamp / end_timestamp（诊断按前端日期回拉）时，
    以调用方传入的闭区间作为 Polymarket 请求窗口（调用方会按本地最新
    数据把起点向前补 1 天），上界不超出 now_timestamp。
    """
    target = max(1, int(max_records)) + 1
    now_timestamp = int(time.time()) if now_timestamp is None else int(now_timestamp)
    start = int(start_timestamp or 0)
    end = int(end_timestamp or 0)
    if start > 0:
        lo = max(1, start)
        hi = min(end, now_timestamp) if end > 0 else now_timestamp
        if hi < lo:
            return [], False
        rows, limited = _fetch_activity_range(
            api,
            wallet,
            lo,
            hi,
            target,
        )
        return rows[:max_records], bool(limited or len(rows) > max_records)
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


def fetch_activity_before(
    api: PolymarketHistoryApi,
    wallet: str,
    end_timestamp: int,
    max_records: int,
) -> Tuple[List[Dict[str, Any]], bool]:
    """读取历史回填游标之前的一批 activity，返回值按时间倒序。"""
    if end_timestamp <= 0:
        return [], False
    target = max(1, int(max_records)) + 1
    rows, limited = _fetch_activity_range(
        api,
        wallet,
        1,
        int(end_timestamp),
        target,
    )
    return rows[:max_records], bool(limited or len(rows) > max_records)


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
    activity_start_timestamp: int = 0,
    activity_end_timestamp: int = 0,
) -> Dict[str, Any]:
    with _wallet_lock(wallet):
        return _sync_wallet_locked(
            db,
            api,
            wallet,
            activity_limit=activity_limit,
            closed_position_limit=closed_position_limit,
            now_timestamp=now_timestamp,
            activity_start_timestamp=activity_start_timestamp,
            activity_end_timestamp=activity_end_timestamp,
        )


def _sync_wallet_locked(
    db,
    api: PolymarketHistoryApi,
    wallet: str,
    *,
    activity_limit: int,
    closed_position_limit: int,
    now_timestamp: Optional[int],
    activity_start_timestamp: int = 0,
    activity_end_timestamp: int = 0,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {"wallet": wallet, "errors": []}
    now_timestamp = int(time.time()) if now_timestamp is None else int(now_timestamp)
    migration_state = db.get_leaderboard_user_activity_migration_state()
    if not migration_state.get("completed"):
        raise RuntimeError("activity 聚合初始迁移尚未完成，历史同步暂不可用")

    activity_state = db.get_leaderboard_user_activity_sync_state(wallet)
    hourly_state = db.get_leaderboard_user_activity_hourly_sync_state(wallet)
    hourly_initialized = bool(
        int(hourly_state.get("checked_through_timestamp") or 0)
        or hourly_state.get("last_success_at")
        or hourly_state.get("backfill_complete")
    )
    result["activity_history_truncated"] = not bool(activity_state["backfill_complete"])
    try:
        earliest_timestamp = 0
        checked_through = int(activity_state.get("checked_through_timestamp") or 0)
        hourly_checked_through = int(hourly_state.get("checked_through_timestamp") or 0)
        sync_cursors = [
            value for value in (checked_through, hourly_checked_through) if value > 0
        ]
        if sync_cursors:
            earliest_timestamp = max(
                1,
                min(sync_cursors) - INCREMENTAL_OVERLAP_SECONDS,
            )
        # 显式窗口（用户诊断）时：若本地最新活动早于用户起点，拉取起点
        # 向前补 1 天，避免用户起点与本地最新之间的边界数据丢失；
        # 本地为空或已覆盖用户起点时不扩展。
        effective_activity_start = activity_start_timestamp
        if activity_start_timestamp > 0:
            local_latest = int(activity_state.get("latest_activity_timestamp") or 0)
            if local_latest > 0 and local_latest < activity_start_timestamp:
                effective_activity_start = max(
                    1,
                    local_latest - ACTIVITY_FETCH_LOOKBACK_SECONDS,
                )
        activity_rows, activity_limited = fetch_recent_activity(
            api,
            wallet,
            activity_limit,
            now_timestamp=now_timestamp,
            earliest_timestamp=earliest_timestamp,
            start_timestamp=effective_activity_start,
            end_timestamp=activity_end_timestamp,
        )
        activity_records = _dedupe_records([normalize_activity(row) for row in activity_rows])
        fetched_timestamps = [int(record.get("timestamp") or 0) for record in activity_records]
        if checked_through:
            backfill_before = int(activity_state.get("backfill_before_timestamp") or 0)
            backfill_complete = bool(activity_state.get("backfill_complete"))
        elif activity_limited and fetched_timestamps:
            backfill_before = max(0, min(fetched_timestamps) - 1)
            backfill_complete = False
        else:
            backfill_before = 0
            backfill_complete = True

        # 显式前端窗口（诊断回拉历史）不代表全量历史，禁止用其初始化 hourly 聚合。
        initialize_hourly_from_same_rows = (
            not hourly_initialized and not checked_through and activity_start_timestamp <= 0
        )
        hourly_complete = (
            not activity_limited
            if initialize_hourly_from_same_rows
            else bool(hourly_state.get("backfill_complete"))
        )
        hourly_backfill_before = (
            max(0, min(fetched_timestamps) - 1)
            if initialize_hourly_from_same_rows and activity_limited and fetched_timestamps
            else int(hourly_state.get("backfill_before_timestamp") or 0)
        )

        activity_result = db.upsert_leaderboard_user_activity(
            wallet,
            activity_records,
            max_records=activity_limit,
            history_truncated=bool(activity_state["history_truncated"] or activity_limited),
            storage_mode=activity_storage_mode(),
            checked_through_timestamp=now_timestamp,
            backfill_before_timestamp=backfill_before,
            backfill_complete=backfill_complete,
            write_hourly=hourly_initialized or initialize_hourly_from_same_rows,
            hourly_checked_through_timestamp=now_timestamp,
            hourly_backfill_before_timestamp=hourly_backfill_before,
            hourly_backfill_complete=hourly_complete,
            hourly_history_truncated=(
                activity_limited
                if initialize_hourly_from_same_rows
                else bool(hourly_state.get("history_truncated"))
            ),
        )

        if not hourly_initialized and not initialize_hourly_from_same_rows:
            hourly_rows, hourly_limited = fetch_recent_activity(
                api,
                wallet,
                activity_limit,
                now_timestamp=now_timestamp,
                earliest_timestamp=0,
            )
            hourly_records = _dedupe_records([
                normalize_activity(row) for row in hourly_rows
            ])
            hourly_timestamps = [
                int(record.get("timestamp") or 0)
                for record in hourly_records
                if int(record.get("timestamp") or 0) > 0
            ]
            hourly_result = db.upsert_leaderboard_user_activity_hourly(
                wallet,
                hourly_records,
                checked_through_timestamp=now_timestamp,
                backfill_before_timestamp=(
                    max(0, min(hourly_timestamps) - 1)
                    if hourly_limited and hourly_timestamps else 0
                ),
                backfill_complete=not hourly_limited,
                history_truncated=hourly_limited,
            )
            activity_result["hourly_inserted"] = int(hourly_result.get("inserted") or 0)
            activity_result["hourly_stored"] = int(hourly_result.get("stored") or 0)
            activity_result["hourly_history_truncated"] = bool(hourly_limited)
        else:
            activity_result["hourly_history_truncated"] = not hourly_complete

        result["activity"] = activity_result
        result["activity_history_truncated"] = not backfill_complete
        result["activity_history_complete"] = backfill_complete
        refreshed_hourly_state = db.get_leaderboard_user_activity_hourly_sync_state(wallet)
        result["roi_history_truncated"] = bool(
            refreshed_hourly_state.get("history_truncated")
        )
        result["roi_history_complete"] = bool(
            refreshed_hourly_state.get("backfill_complete")
            and not refreshed_hourly_state.get("history_truncated")
        )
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

    if not any(str(error).startswith("交易记录:") for error in result["errors"]):
        try:
            from webapp.services.account_activity_roi import calculate_wallet_activity_rois

            result["roi"] = calculate_wallet_activity_rois(
                db,
                wallet,
                as_of_timestamp=now_timestamp,
                save_snapshot=True,
            )
        except Exception as exc:
            result["errors"].append(f"ROI 快照: {exc}")

    return result


def _sync_wallet_worker(
    db,
    api: Optional[PolymarketHistoryApi],
    wallet: str,
    *,
    activity_limit: int,
    closed_position_limit: int,
    now_timestamp: Optional[int],
) -> Dict[str, Any]:
    """在线程中同步一个钱包；真实请求为每个线程使用独立 Session。"""
    if api is not None:
        worker_api = api
    else:
        worker_api = getattr(_WORKER_LOCAL, "api", None)
        if worker_api is None:
            worker_api = PolymarketHistoryApi()
            _WORKER_LOCAL.api = worker_api
    return _sync_wallet(
        db,
        worker_api,
        wallet,
        activity_limit=activity_limit,
        closed_position_limit=closed_position_limit,
        now_timestamp=now_timestamp,
    )


def sync_leaderboard_user_histories(
    *,
    db=None,
    api: Optional[PolymarketHistoryApi] = None,
    wallets: Optional[List[str]] = None,
    activity_limit: int = ACTIVITY_RECORD_LIMIT,
    closed_position_limit: int = CLOSED_POSITION_RECORD_LIMIT,
    now_timestamp: Optional[int] = None,
    workers: int = HISTORY_SYNC_WORKERS,
) -> Dict[str, Any]:
    """并发补齐排行榜用户的活动和结束持仓历史，为 ROI、评分和账号详情提供本地数据。"""
    from src.utils.database import Database

    started_at = time.perf_counter()
    db = db or Database()
    migration_state = db.get_leaderboard_user_activity_migration_state()
    if not migration_state.get("completed"):
        return {
            "status": "paused",
            "reason": "activity_aggregate_migration_pending",
            "msg": "activity 聚合初始迁移尚未完成，历史同步暂不可用",
            "migration": migration_state,
            "workers": max(1, int(workers or HISTORY_SYNC_WORKERS)),
            "elapsed_seconds": round(time.perf_counter() - started_at, 3),
        }
    target_wallets = sorted({
        str(wallet or "").strip().lower()
        for wallet in (wallets if wallets is not None else db.get_leaderboard_tracker_wallets())
        if str(wallet or "").strip()
    })

    activity_truncated_wallets = set()
    roi_truncated_wallets = set()
    closed_truncated_wallets = set()
    failed_wallets = set()
    activity_inserted = 0
    closed_inserted = 0
    errors = []

    worker_count = max(1, int(workers or HISTORY_SYNC_WORKERS))
    completed = 0
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="leaderboard-history") as executor:
        futures = {
            executor.submit(
                _sync_wallet_worker,
                db,
                api,
                wallet,
                activity_limit=activity_limit,
                closed_position_limit=closed_position_limit,
                now_timestamp=now_timestamp,
            ): wallet
            for wallet in target_wallets
        }
        for future in as_completed(futures):
            wallet = futures[future]
            completed += 1
            try:
                wallet_result = future.result()
            except Exception as exc:
                wallet_result = {
                    "wallet": wallet,
                    "errors": [f"用户同步异常: {exc}"],
                }
            print(f"[排行榜用户历史同步] {completed}/{len(target_wallets)} {wallet}")
            activity_result = wallet_result.get("activity") or {}
            closed_result = wallet_result.get("closed_positions") or {}
            activity_inserted += int(activity_result.get("inserted") or 0)
            closed_inserted += int(closed_result.get("inserted") or 0)
            if wallet_result.get("activity_history_truncated"):
                activity_truncated_wallets.add(wallet)
            if wallet_result.get("roi_history_truncated"):
                roi_truncated_wallets.add(wallet)
            if wallet_result.get("closed_history_truncated"):
                closed_truncated_wallets.add(wallet)
            if wallet_result["errors"]:
                failed_wallets.add(wallet)
                errors.append({"wallet": wallet, "errors": wallet_result["errors"]})

    activity_or_roi_truncated_wallets = activity_truncated_wallets | roi_truncated_wallets
    oversized_wallets = activity_or_roi_truncated_wallets | closed_truncated_wallets
    result = {
        "status": "ok" if not failed_wallets else "warning",
        "total_users": len(target_wallets),
        "synced_users": len(target_wallets) - len(failed_wallets),
        "failed_users": len(failed_wallets),
        "activity_inserted": activity_inserted,
        "closed_positions_inserted": closed_inserted,
        "activity_over_limit_users": len(activity_or_roi_truncated_wallets),
        "activity_backfill_pending_users": len(activity_or_roi_truncated_wallets),
        "activity_history_incomplete_users": len(activity_or_roi_truncated_wallets),
        "roi_history_over_limit_users": len(roi_truncated_wallets),
        "closed_positions_over_limit_users": len(closed_truncated_wallets),
        "any_history_over_limit_users": len(oversized_wallets),
        "workers": worker_count,
        "errors": errors[:100],
        "elapsed_seconds": round(time.perf_counter() - started_at, 3),
    }
    print(
        "[排行榜用户历史同步] 完成: "
        f"用户 {result['total_users']}，成功 {result['synced_users']}，失败 {result['failed_users']}；"
        f"activity 历史不完整 {result['activity_history_incomplete_users']} 人，"
        f"结束持仓超 2 万 {result['closed_positions_over_limit_users']} 人，"
        f"任一项未完整 {result['any_history_over_limit_users']} 人。"
    )
    return result
