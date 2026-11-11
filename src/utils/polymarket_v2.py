"""Polymarket Data API v2 兼容层。

背景：2026-10 起 Polymarket 旧版 Data API v1 全部下线，任何非 /v2 路径都返回
410 ``{"error":"Data API v1 has been retired"}``，并且：

* 列表接口统一返回 ``{"data": [...], "pagination": {...}}`` 信封；
* 分页改为游标（``cursor`` / ``next_cursor``），**不再接受 offset**，
  传 offset 会直接 400；
* 字段命名由 camelCase 改为 snake_case；
* ``/closed-positions`` 合并进 ``/v2/positions?status=CLOSED``；
* ``/v1/user-stats`` 的 ``proxyAddress`` 参数改名为 ``user``；
* ``/holders`` 的 ``market`` 参数改名为 ``condition``。

本模块把这些差异集中消化掉：业务代码继续用旧的 v1 路径 / 参数名 / offset 分页，
由这里翻译成 v2 请求，并把响应还原成 v1 形状（list + camelCase 字段）。
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import requests

DATA_API_HOST = "data-api.polymarket.com"
DATA_API_BASE = f"https://{DATA_API_HOST}"

# 旧路径 -> (v2 路径, 资源类型)
_PATH_MAP: Dict[str, Tuple[str, str]] = {
    "/v1/leaderboard": ("/v2/leaderboard", "leaderboard"),
    "/leaderboard": ("/v2/leaderboard", "leaderboard"),
    "/v1/user-stats": ("/v2/user-stats", "user_stats"),
    "/user-stats": ("/v2/user-stats", "user_stats"),
    "/positions": ("/v2/positions", "positions"),
    "/v1/market-positions": ("/v2/positions", "positions"),
    "/closed-positions": ("/v2/positions", "closed_positions"),
    "/activity": ("/v2/activity", "activity"),
    "/trades": ("/v2/trades", "trades"),
    "/traded": ("/v2/trades", "trades"),
    "/holders": ("/v2/holders", "holders"),
    "/user-pnl": ("/v2/user-pnl", "user_pnl"),
    "/v1/user-pnl": ("/v2/user-pnl", "user_pnl"),
}

# 排行榜排序枚举：v1 的 VOL 在 v2 叫 VOLUME
_LEADERBOARD_SORT = {"VOL": "VOLUME", "VOLUME": "VOLUME", "PNL": "PNL"}
# 持仓排序枚举：v2 只认 CURRENT_VALUE / PRICE / TOKENS / UNREALIZED_PNL /
# REALIZED_PNL / TOTAL_PNL / TIMESTAMP
_POSITION_SORT = {
    "CURRENT": "CURRENT_VALUE",
    "CURRENT_VALUE": "CURRENT_VALUE",
    "CASHPNL": "TOTAL_PNL",
    "TOTAL_PNL": "TOTAL_PNL",
    "PRICE": "PRICE",
    "TOKENS": "TOKENS",
    "UNREALIZED_PNL": "UNREALIZED_PNL",
    "REALIZED_PNL": "REALIZED_PNL",
    "TIMESTAMP": "TIMESTAMP",
}

# snake_case -> camelCase（前端/数据库仍按旧字段名读取）
_FIELD_MAP = {
    "proxy_wallet": "proxyWallet",
    "user_name": "userName",
    "x_username": "xUsername",
    "profile_image": "profileImage",
    "profile_image_optimized": "profileImageOptimized",
    "verified": "verifiedBadge",
    "display_username_public": "displayUsernamePublic",
    "current_size": "size",
    "current_value": "currentValue",
    "current_price": "currentPrice",
    "avg_price": "avgPrice",
    "total_size": "totalBought",
    "realized_pnl": "realizedPnl",
    "unrealized_pnl": "unrealizedPnl",
    "total_pnl": "totalPnl",
    "percent_pnl": "percentPnl",
    "percent_realized_pnl": "percentRealizedPnl",
    "token_id": "asset",
    "condition_id": "conditionId",
    "event_slug": "eventSlug",
    "event_id": "eventId",
    "outcome_index": "outcomeIndex",
    "end_date": "endDate",
    "first_entry_at": "firstEntryAt",
    "last_event_at": "lastEventAt",
    "usdc_size": "usdcSize",
    "transaction_hash": "transactionHash",
    "biggest_win": "largestWin",
    "join_date": "joinDate",
    "all_time_pnl": "allTimePnl",
    "entry_cost_usdc": "entryCostUsdc",
    "entry_fees_usdc": "entryFeesUsdc",
    "total_cost_usdc": "totalCostUsdc",
    "negative_risk": "negativeRisk",
    "opposite_outcome": "oppositeOutcome",
    "opposite_token_id": "oppositeTokenId",
    "is_combo": "isCombo",
}

_CACHE_LOCK = threading.RLock()
# 游标状态：key -> {"cursors": {offset: cursor}, "rows": [...], "rows_base": int}
_CURSOR_STATE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_CACHE_MAX_KEYS = 120
_PAGE_SIZE = 1000  # v2 单页上限（activity/positions/holders 均为 1000）
_MAX_RETRIES = 3


def is_data_api_url(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    return host == DATA_API_HOST


def _split(url: str) -> Tuple[str, str]:
    parts = urlsplit(url)
    scheme = parts.scheme or "https"
    host = parts.netloc or DATA_API_HOST
    return f"{scheme}://{host}", parts.path or "/"


def resolve_path(path: str, params: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    """旧路径/参数 -> (v2 路径, 资源类型, v2 参数)。"""
    path = "/" + str(path or "").lstrip("/")
    if path.startswith("/v2/"):
        v2_path, resource = path, _resource_of(path)
    else:
        v2_path, resource = _PATH_MAP.get(path, (path, _resource_of(path)))
    v2_params = translate_params(resource, params)
    # /v2/positions 一个路由同时承载开仓与已平仓，用 status 区分
    if v2_path == "/v2/positions" and str(v2_params.get("status") or "").upper() == "CLOSED":
        resource = "closed_positions"
    return v2_path, resource, v2_params


def _resource_of(path: str) -> str:
    for suffix, resource in (
        ("/leaderboard", "leaderboard"),
        ("/positions", "positions"),
        ("/activity", "activity"),
        ("/trades", "trades"),
        ("/holders", "holders"),
        ("/user-stats", "user_stats"),
        ("/user-pnl", "user_pnl"),
    ):
        if path.endswith(suffix):
            return resource
    return ""


def _snake(name: str) -> str:
    out = []
    for ch in str(name):
        if ch.isupper():
            out.append("_")
            out.append(ch.lower())
        else:
            out.append(ch)
    return "".join(out).lstrip("_")


# 旧参数名 -> v2 参数名（其余的按 camelCase -> snake_case 兜底转换）
_PARAM_RENAME = {
    "timePeriod": "time_period",
    "orderBy": "sort_by",
    "sortBy": "sort_by",
    "sortDirection": "sort_direction",
    "proxyAddress": "user",
    "proxy_address": "user",
    "user_address": "user",
    "address": "user",
    "includeArchived": "include_archived",
    "excludeDepositsWithdrawals": "exclude_deposits_withdrawals",
    "market": "condition",
    "conditionId": "condition",
    "condition_id": "condition",
    "tokenId": "token_id",
}

# v2 不认识的旧参数，直接丢弃
_DROP_PARAMS = {"userName", "user_name", "offset", "cursor"}


def translate_params(resource: str, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    params = dict(params or {})
    out: Dict[str, Any] = {}

    # 1) sizeThreshold 在 v2 拆成 filter_type/filter_amount
    size_threshold = params.pop("sizeThreshold", params.pop("size_threshold", None))
    # 2) redeemable 在 v2 换成 status=REDEEMABLE
    redeemable = params.pop("redeemable", None)

    for key, value in params.items():
        if key in _DROP_PARAMS or value is None:
            continue
        if key == "type" and isinstance(value, str):
            out["type"] = value.replace(" ", "")
            continue
        name = _PARAM_RENAME.get(key) or _snake(key)
        if name == "sort_by":
            value = _map_sort(resource, value)
        elif name == "sort_direction":
            value = str(value).upper() if str(value).upper() in {"ASC", "DESC"} else "DESC"
        out[name] = value

    if size_threshold not in (None, "", 0, "0", 0.0):
        out.setdefault("filter_type", "TOKENS")
        out.setdefault("filter_amount", size_threshold)

    if resource in {"positions", "closed_positions"} and redeemable is not None:
        flag = str(redeemable).strip().lower() in {"1", "true", "yes"}
        out.setdefault("status", "REDEEMABLE" if flag else "OPEN")

    if resource == "closed_positions":
        out["status"] = "CLOSED"
        out.setdefault("sort_by", "TIMESTAMP")
    return out


def _map_sort(resource: str, value: Any) -> str:
    text = str(value or "").strip().upper()
    if resource == "leaderboard":
        return _LEADERBOARD_SORT.get(text, "VOLUME")
    if resource in {"positions", "closed_positions"}:
        return _POSITION_SORT.get(text, "CURRENT_VALUE")
    return "TIMESTAMP"


def _normalize_row(row: Dict[str, Any], resource: str) -> Dict[str, Any]:
    if not isinstance(row, dict):
        return row
    out: Dict[str, Any] = {}
    for key, value in row.items():
        name = _FIELD_MAP.get(key, key)
        out[name] = value
    if resource == "leaderboard":
        # v1: proxyWallet / vol / rank
        out["proxyWallet"] = row.get("user_id") or row.get("proxy_wallet") or ""
        out["vol"] = float(row.get("volume") or 0.0)
        out.setdefault("userName", row.get("user_name") or "")
        out.setdefault("profileImage", row.get("profile_image") or "")
        out["verifiedBadge"] = bool(row.get("verified") or False)
        out["xUsername"] = row.get("x_username") or ""
    elif resource in {"positions", "closed_positions"}:
        # v1 closed-positions 用 timestamp 表示结束时间，v2 为 last_event_at
        if row.get("last_event_at") is not None:
            out.setdefault("timestamp", row.get("last_event_at"))
    elif resource == "activity":
        if row.get("usdc_size") is not None and "usdcSize" not in out:
            out["usdcSize"] = row.get("usdc_size")
    return out


def _pnl_value(point: Dict[str, Any]) -> float:
    """取一条 PnL 曲线的累计盈亏值。

    v2 细分了多个口径：position_pnl（持仓盈亏，含未实现）最接近旧接口的 p；
    缺失时依次退回 economic_pnl / realized_pnl。
    """
    for key in ("position_pnl", "economic_pnl", "realized_pnl"):
        value = point.get(key)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return 0.0


def _unwrap(payload: Any, resource: str, params: Dict[str, Any]) -> Any:
    """把 v2 信封还原成 v1 形状。"""
    if isinstance(payload, list):
        return [_normalize_row(row, resource) for row in payload]
    if not isinstance(payload, dict) or "data" not in payload:
        return payload
    data = payload.get("data")
    if isinstance(data, list):
        return [_normalize_row(row, resource) for row in data]
    if isinstance(data, dict):
        # /v2/user-pnl 返回 {points:[{timestamp, position_pnl, ...}]}，
        # 旧接口是 [{t, p}] 的二维序列，这里还原成旧形状。
        if resource == "user_pnl" and isinstance(data.get("points"), list):
            return [
                {"t": point.get("timestamp"), "p": _pnl_value(point)}
                for point in data["points"]
                if isinstance(point, dict) and point.get("timestamp") is not None
            ]
        row = _normalize_row(data, resource)
        # 排行榜单钱包查询：v1 返回的是「只有一条的列表」
        if resource == "leaderboard":
            sort_by = str(params.get("sort_by") or "VOLUME").upper()
            rank = row.get("rank_volume") if sort_by != "PNL" else row.get("rank_pnl")
            if rank is None:
                rank = row.get("rank_volume", row.get("rank_pnl", row.get("rank")))
            row["rank"] = rank
            return [row]
        return row
    return data


def _cache_key(v2_path: str, params: Dict[str, Any]) -> str:
    clean = {k: v for k, v in params.items() if k not in {"cursor", "limit", "offset"}}
    return v2_path + "?" + json.dumps(clean, sort_keys=True, default=str)


def _request_json(
    send: Callable[..., requests.Response],
    method: str,
    url: str,
    params: Dict[str, Any],
    timeout: Any,
    headers: Optional[Dict[str, str]],
) -> requests.Response:
    last_exc: Optional[Exception] = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            return send(method, url, params=params, timeout=timeout, headers=headers)
        except requests.exceptions.RequestException as exc:  # 网络/代理抖动
            last_exc = exc
            if attempt < _MAX_RETRIES:
                time.sleep(0.8 * attempt)
    raise last_exc if last_exc else RuntimeError("request failed")


def _fetch_page(
    send: Callable[..., requests.Response],
    method: str,
    base: str,
    v2_path: str,
    params: Dict[str, Any],
    cursor: Optional[str],
    limit: int,
    timeout: Any,
    headers: Optional[Dict[str, str]],
) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
    page_params = dict(params)
    if cursor:
        page_params["cursor"] = cursor
        page_params.pop("limit", None)  # 游标已绑定页大小
    else:
        page_params["limit"] = limit
    resp = _request_json(send, method, f"{base}{v2_path}", page_params, timeout, headers)
    if resp.status_code >= 400:
        return [], None, False
    try:
        payload = resp.json()
    except ValueError:
        return [], None, False
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return [], None, False
    pagination = payload.get("pagination") if isinstance(payload, dict) else {}
    next_cursor = (pagination or {}).get("next_cursor")
    has_more = bool((pagination or {}).get("has_more"))
    return rows, next_cursor, has_more


def _rows_at_offset(
    send: Callable[..., requests.Response],
    method: str,
    base: str,
    v2_path: str,
    params: Dict[str, Any],
    resource: str,
    offset: int,
    limit: int,
    timeout: Any,
    headers: Optional[Dict[str, str]],
) -> Tuple[List[Dict[str, Any]], bool]:
    """用游标模拟旧版 offset/limit 分页，返回 (rows, 是否有下一页)。"""
    key = _cache_key(v2_path, params)
    with _CACHE_LOCK:
        state = _CURSOR_STATE.get(key)
        if state is not None:
            _CURSOR_STATE.move_to_end(key)

    if state is None:
        state = {"cursors": {0: None}, "rows": [], "rows_base": 0}
        with _CACHE_LOCK:
            _CURSOR_STATE[key] = state
            while len(_CURSOR_STATE) > _CACHE_MAX_KEYS:
                _CURSOR_STATE.popitem(last=False)

    need_end = offset + limit
    if len(state["rows"]) and state["rows_base"] <= offset and state["rows_base"] + len(state["rows"]) >= need_end:
        chunk = state["rows"][offset - state["rows_base"]: need_end - state["rows_base"]]
        return chunk, state["rows_base"] + len(state["rows"]) >= need_end

    # 选一个 <= offset 且最近的已知游标作为起点
    starts = [pos for pos in state["cursors"] if pos <= offset]
    base_off = max(starts) if starts else 0
    cursor = state["cursors"].get(base_off)
    if base_off != 0 and cursor is None:
        base_off, cursor = 0, None

    rows: List[Dict[str, Any]] = []
    covered = base_off
    has_more = True
    while covered < need_end and has_more:
        page, next_cursor, has_more = _fetch_page(
            send, method, base, v2_path, params, cursor, _PAGE_SIZE, timeout, headers
        )
        if not page:
            has_more = False
            break
        rows.extend(page)
        covered += len(page)
        cursor = next_cursor
        state["cursors"][covered] = next_cursor
        if next_cursor is None:
            has_more = False

    state["rows"] = rows
    state["rows_base"] = base_off
    # 游标表只保留最近若干位置，避免长历史无限膨胀
    if len(state["cursors"]) > 4000:
        keep = sorted(state["cursors"])[-200:]
        state["cursors"] = {pos: state["cursors"][pos] for pos in keep}

    start_idx = offset - base_off
    chunk = rows[start_idx: start_idx + limit] if start_idx >= 0 else []
    return chunk, covered >= need_end and has_more


def handle_v1_request(
    send: Callable[..., requests.Response],
    method: str,
    url: str,
    params: Optional[Dict[str, Any]],
    timeout: Any,
    headers: Optional[Dict[str, str]],
) -> requests.Response:
    """把一次 v1 风格请求翻译成 v2 请求，并返回 v1 形状的响应对象。"""
    base, path = _split(url)
    merged: Dict[str, Any] = {}
    for key, values in parse_qs(urlsplit(url).query, keep_blank_values=True).items():
        merged[key] = values[-1] if len(values) == 1 else values
    merged.update(params or {})
    v2_path, resource, v2_params = resolve_path(path, merged)
    raw_params = dict(merged)
    offset = raw_params.get("offset")
    limit = raw_params.get("limit")

    if (
        offset is not None
        and resource
        and resource != "user_stats"
        and not (resource == "leaderboard" and raw_params.get("user"))
    ):
        rows, _ = _rows_at_offset(
            send,
            method,
            base,
            v2_path,
            v2_params,
            resource,
            max(0, int(offset or 0)),
            max(1, int(limit or 20)),
            timeout,
            headers,
        )
        # _fetch_page 返回的是 v2 原始行（snake_case），这里还原成 v1 字段名
        payload: Any = [_normalize_row(row, resource) for row in rows]
        return _synthetic_response(url, payload)

    if limit is not None:
        v2_params["limit"] = int(limit)
    resp = _request_json(send, method, f"{base}{v2_path}", v2_params, timeout, headers)
    if resp.status_code >= 400:
        return resp
    try:
        payload = resp.json()
    except ValueError:
        return resp
    return _synthetic_response(url, _unwrap(payload, resource, v2_params), status=resp.status_code)


def _synthetic_response(url: str, payload: Any, status: int = 200) -> requests.Response:
    resp = requests.models.Response()
    resp.status_code = status
    resp.url = url
    resp.reason = "OK"
    resp.encoding = "utf-8"
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    return resp


def _proxy_map() -> Dict[str, str]:
    """data-api 需要本机代理才能连通，这里复用 external_http 的解析结果。"""
    try:
        from src.utils.external_http import _auto_proxies
    except Exception:
        return {}
    try:
        return _auto_proxies(f"https://{DATA_API_HOST}/")
    except Exception:
        return {}


def v1_json(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout: Any = 30,
    base_url: str = DATA_API_BASE,
) -> Any:
    """给非 requests 调用方（urllib 等）使用的同步入口，返回 v1 形状数据。"""
    session = requests.Session()
    proxies = _proxy_map()
    try:
        from src.utils.external_http import raw_request as _raw
    except Exception:
        _raw = None

    def _send(method: str, url: str, **kwargs) -> requests.Response:
        if proxies:
            kwargs.setdefault("proxies", proxies)
        if _raw is not None:
            return _raw(session, method, url, **kwargs)
        return session.request(method, url, **kwargs)

    resp = handle_v1_request(_send, "GET", f"{base_url.rstrip('/')}{path}", params, timeout, None)
    if resp.status_code >= 400:
        raise requests.HTTPError(f"{resp.status_code} from {path}: {resp.text[:200]}")
    try:
        return resp.json()
    except ValueError:
        raise RuntimeError(f"Unexpected response from {path}")


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CURSOR_STATE.clear()
