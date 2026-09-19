"""账号盈亏曲线缓存服务。"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.utils.database import Database
from src.utils.external_apis import USER_PNL_API
from src.domain import to_dict
from .contracts import PnlPoint

ALLOWED_INTERVALS = {"1d", "3d", "1w", "1m", "1y", "ytd", "all"}
ALLOWED_FIDELITY = {"1h", "6h", "1d", "1w"}

_PNL_MEMORY_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}


def normalize_epoch_seconds(value: Any) -> int:
    """把外部接口的秒或毫秒时间戳统一为 Unix 秒。"""
    try:
        timestamp = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if timestamp > 10_000_000_000:
        timestamp /= 1000
    return int(timestamp) if timestamp > 0 else 0


def normalize_pnl_points(data: Any) -> list[PnlPoint]:
    raw = data if isinstance(data, list) else []
    points: list[PnlPoint] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        t = normalize_epoch_seconds(item.get("t") or item.get("timestamp") or item.get("time"))
        try:
            p = float(item.get("p") or item.get("pnl") or item.get("value") or item.get("profit") or 0)
        except (TypeError, ValueError):
            continue
        if t <= 0:
            continue
        points.append(PnlPoint(t, p))
    points.sort(key=lambda point: point.t)
    return points


def normalize_interval(interval: str = "all", fidelity: str = "1d") -> Tuple[str, str]:
    interval = str(interval or "all").strip().lower()
    fidelity = str(fidelity or "1d").strip().lower()
    if interval not in ALLOWED_INTERVALS:
        interval = "all"
    if fidelity not in ALLOWED_FIDELITY:
        fidelity = "1d"
    return interval, fidelity


def _cache_key(wallet: str, interval: str, fidelity: str) -> Tuple[str, str, str]:
    return (str(wallet or "").strip().lower(), interval, fidelity)


_INTERVAL_CUTOFF_DAYS = {
    "1d": 1,
    "3d": 3,
    "1w": 7,
    "1m": 30,
    "1y": 365,
}


def _slice_points(points: list[PnlPoint], interval: str) -> list[PnlPoint]:
    """按区间从全量点中本地切分。

    1d/3d/1w/1m/1y/ytd 统一在本地按截止时间切分，不依赖上游对子区间的支持，
    避免上游对某些 interval 返回空数据导致曲线不渲染。
    """
    if interval in _INTERVAL_CUTOFF_DAYS:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_INTERVAL_CUTOFF_DAYS[interval])).timestamp()
    elif interval == "ytd":
        now = datetime.now(timezone.utc)
        cutoff = datetime(now.year, 1, 1, tzinfo=timezone.utc).timestamp()
    else:
        return points
    return [point for point in points if float(point.t or 0) >= cutoff]


def get_cached_account_pnl(wallet: str,
                           interval: str = "all",
                           fidelity: str = "1d",
                           db: Optional[Database] = None) -> Optional[Dict[str, Any]]:
    wallet = str(wallet or "").strip().lower()
    interval, fidelity = normalize_interval(interval, fidelity)
    key = _cache_key(wallet, interval, fidelity)
    if key in _PNL_MEMORY_CACHE:
        return _PNL_MEMORY_CACHE[key]
    database = db or Database()
    cached = database.get_account_pnl_history(wallet, interval, fidelity)
    if cached:
        _PNL_MEMORY_CACHE[key] = cached
        return cached
    if interval != "all":
        base = get_cached_account_pnl(wallet, "all", fidelity, database)
        if base:
            points = _slice_points(normalize_pnl_points(base.get("points") or []), interval)
            derived = {
                "proxy_wallet": wallet,
                "interval": interval,
                "fidelity": fidelity,
                "points": to_dict(points),
                "latest_pnl": points[-1].p if points else 0,
                "points_count": len(points),
                "fetched_at": base.get("fetched_at") or "",
            }
            _PNL_MEMORY_CACHE[key] = derived
            return derived
    return None


def fetch_account_pnl(wallet: str,
                      interval: str = "all",
                      fidelity: str = "1d",
                      timeout: int = 20) -> list[PnlPoint]:
    wallet = str(wallet or "").strip().lower()
    interval, fidelity = normalize_interval(interval, fidelity)
    # 统一先取全量（all），再在本地按 interval 切分，规避上游子区间支持不一致导致空数据
    upstream_interval = "all"
    resp = requests.get(
        USER_PNL_API,
        params={
            "user_address": wallet,
            "interval": upstream_interval,
            "fidelity": fidelity,
        },
        timeout=timeout,
    )
    try:
        resp.raise_for_status()
    except requests.exceptions.HTTPError:
        if resp.status_code == 400:
            return []
        raise
    points = normalize_pnl_points(resp.json())
    return _slice_points(points, interval)


def get_or_fetch_account_pnl(wallet: str,
                             interval: str = "all",
                             fidelity: str = "1d",
                             prefer_cached: bool = True,
                             db: Optional[Database] = None) -> Dict[str, Any]:
    wallet = str(wallet or "").strip().lower()
    interval, fidelity = normalize_interval(interval, fidelity)
    database = db or Database()

    # 实时优先：先请求上游；失败（代理/网络/超时）时优雅降级
    try:
        points = fetch_account_pnl(wallet, interval, fidelity)
    except Exception as exc:
        # 有本地缓存 → 返回缓存并标记 stale；无缓存 → 返回空 + 错误信息，不抛 500
        cached = get_cached_account_pnl(wallet, interval, fidelity, database)
        if cached:
            cached = dict(cached)
            cached["source"] = "cache"
            cached["stale"] = True
            return cached
        return {
            "proxy_wallet": wallet,
            "interval": interval,
            "fidelity": fidelity,
            "points": [],
            "latest_pnl": 0,
            "points_count": 0,
            "fetched_at": "",
            "source": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }

    record = {
        "proxy_wallet": wallet,
        "interval": interval,
        "fidelity": fidelity,
        "points": to_dict(points),
        "latest_pnl": points[-1].p if points else 0,
        "points_count": len(points),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    database.upsert_account_pnl_history(record)
    _PNL_MEMORY_CACHE[_cache_key(wallet, interval, fidelity)] = record
    return {**record, "source": "api"}
