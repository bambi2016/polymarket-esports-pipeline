"""历史高交易量电竞事件价格曲线采集。"""

import json
import re
import threading
import time
import traceback
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.processors.cleaner import DataCleaner
from src.utils.config import config
from src.utils.logger import logger
from src.utils.database import Database
from webapp.jobs.market_events import _as_list, _event_identity, _event_slug, _normalize_event
from webapp.settings import (
    DB_PATH,
    POLYMARKET_HISTORY_PRICE_CONDITION_VOLUME_MIN,
    POLYMARKET_HISTORY_PRICE_DAYS,
    POLYMARKET_HISTORY_PRICE_EVENT_VOLUME_MIN,
    POLYMARKET_HISTORY_PRICE_FIDELITY,
    POLYMARKET_HISTORY_PRICE_MAX_PAGES,
    POLYMARKET_HISTORY_PRICE_PAGE_LIMIT,
    POLYMARKET_HISTORY_PRICE_REQUEST_TIMEOUT,
    POLYMARKET_HISTORY_PRICE_TAG_SLUGS,
    POLYMARKET_HISTORY_PRICE_TASK_RUN_TIMEOUT,
    POLYMARKET_HISTORY_PRICE_WINDOW_AFTER_MINS,
    POLYMARKET_HISTORY_PRICE_WINDOW_BEFORE_MINS,
)

MAX_TASKS = 20
_tasks: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
_log = logger.bind(component="history_price_collection")


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        text = str(value).strip().replace(",", "")
        if not text:
            return default
        suffix = text[-1].upper()
        if suffix in {"K", "M", "B"}:
            base = float(text[:-1] or 0)
            scale = {"K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}[suffix]
            return base * scale
        return float(text)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_dt(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if len(text) >= 3 and text[-3] in ("+", "-") and text[-2:].isdigit():
        text = text + ":00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                dt = datetime.strptime(text[:10], "%Y-%m-%d")
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_json_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            if "," in value:
                return [part.strip() for part in value.split(",") if part.strip()]
            return [value.strip()] if value.strip() else []
    return []


def _market_id(raw_market: Dict[str, Any]) -> str:
    return str(
        raw_market.get("id")
        or raw_market.get("market_id")
        or raw_market.get("conditionId")
        or raw_market.get("condition_id")
        or ""
    ).strip()


def _market_condition_id(raw_market: Dict[str, Any]) -> str:
    return str(raw_market.get("conditionId") or raw_market.get("condition_id") or "").strip()


def _market_token_ids(raw_market: Dict[str, Any]) -> List[str]:
    tokens = (
        raw_market.get("clobTokenIds")
        or raw_market.get("clob_token_ids")
        or raw_market.get("tokens")
        or []
    )
    values = _as_json_list(tokens)
    return [str(item or "").strip() for item in values if str(item or "").strip()]


def _market_outcomes(raw_market: Dict[str, Any]) -> List[str]:
    values = _as_json_list(raw_market.get("outcomes") or [])
    outcomes = []
    for item in values:
        if isinstance(item, dict):
            text = item.get("name") or item.get("title") or item.get("value")
        else:
            text = item
        if str(text or "").strip():
            outcomes.append(str(text).strip())
    return outcomes


def _normalize_market(raw_market: Dict[str, Any], event_id: str) -> Dict[str, Any]:
    market = DataCleaner.clean_market(raw_market)
    market["market_id"] = market.get("market_id") or _market_id(raw_market)
    market["event_id"] = event_id
    market["condition_id"] = market.get("condition_id") or _market_condition_id(raw_market)
    market["clob_token_ids"] = market.get("clob_token_ids") or _market_token_ids(raw_market)
    market["outcomes"] = market.get("outcomes") or _market_outcomes(raw_market)
    market["volume"] = _to_float(raw_market.get("volume"))
    market["volume_24hr"] = _to_float(raw_market.get("volume24hr") or raw_market.get("volume_24hr"))
    market["liquidity"] = _to_float(raw_market.get("liquidity"))
    market["end_date"] = raw_market.get("endDate") or raw_market.get("end_date") or raw_market.get("endTime") or ""
    market["active"] = bool(raw_market.get("active", False))
    market["closed"] = bool(raw_market.get("closed", True))
    market["raw_data"] = raw_market
    return market


def _extract_markets(raw_event: Dict[str, Any]) -> List[Dict[str, Any]]:
    markets = raw_event.get("markets")
    if isinstance(markets, list):
        return [item for item in markets if isinstance(item, dict)]
    if isinstance(markets, str):
        return [item for item in _as_json_list(markets) if isinstance(item, dict)]
    return []


def _infer_match_duration_mins(title: str) -> int:
    title = str(title or "")
    match = re.search(r"\bBO\s*([135])\b", title, re.IGNORECASE)
    if not match:
        match = re.search(r"\(BO\s*([135])\)", title, re.IGNORECASE)
    value = match.group(1) if match else ""
    if value == "1":
        return 120
    if value == "3":
        return 240
    if value == "5":
        return 360
    return 240


def _event_time_window(
    raw_event: Dict[str, Any],
    cleaned_event: Dict[str, Any],
    before_mins: int,
    after_mins: int,
) -> Optional[Tuple[int, int]]:
    start_dt = (
        _parse_dt(raw_event.get("eventStartTime"))
        or _parse_dt(raw_event.get("gameStartTime"))
        or _parse_dt(raw_event.get("startTime"))
        or _parse_dt(raw_event.get("startDate"))
        or _parse_dt(raw_event.get("start_time"))
    )
    end_dt = (
        _parse_dt(cleaned_event.get("end_time"))
        or _parse_dt(raw_event.get("endTime"))
        or _parse_dt(raw_event.get("endDate"))
        or _parse_dt(raw_event.get("end_date"))
    )
    if not start_dt and end_dt:
        start_dt = end_dt - timedelta(minutes=_infer_match_duration_mins(cleaned_event.get("title") or raw_event.get("title")))
    if not start_dt:
        return None
    if not end_dt or end_dt <= start_dt:
        end_dt = start_dt + timedelta(minutes=_infer_match_duration_mins(cleaned_event.get("title") or raw_event.get("title")))
    start_ts = int((start_dt - timedelta(minutes=max(0, before_mins))).timestamp())
    end_ts = int((end_dt + timedelta(minutes=max(0, after_mins))).timestamp())
    return start_ts, end_ts


def _gamma_get_events(tag_slug: str, page_limit: int, offset: int) -> Any:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    resp = requests.get(
        f"{base_url}/events",
        params={
            "limit": page_limit,
            "offset": offset,
            "closed": "true",
            "active": "false",
            "tag_slug": tag_slug,
        },
        timeout=max(1.0, POLYMARKET_HISTORY_PRICE_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    return resp.json()


def _gamma_get_events_with_fallback(
    tag_slug: str,
    page_limit: int,
    offset: int,
    depth: int = 0,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """单页超时后自动拆分成更小页重试，尽量保住可用数据。"""
    try:
        payload = _gamma_get_events(tag_slug, page_limit=page_limit, offset=offset)
        return _as_list(payload), []
    except requests.Timeout as exc:
        _log_exception(
            "历史事件分页请求超时",
            exc,
            tag_slug=tag_slug,
            page_limit=page_limit,
            offset=offset,
            depth=depth,
        )
        if page_limit <= 10 or depth >= 3:
            return [], [f"{tag_slug} 第 {offset // max(page_limit, 1) + 1} 页历史事件获取超时：{exc}"]
        left_limit = max(1, page_limit // 2)
        right_limit = max(1, page_limit - left_limit)
        if left_limit == page_limit:
            return [], [f"{tag_slug} 第 {offset // max(page_limit, 1) + 1} 页历史事件获取超时：{exc}"]
        left_events, left_errors = _gamma_get_events_with_fallback(
            tag_slug,
            page_limit=left_limit,
            offset=offset,
            depth=depth + 1,
        )
        right_events, right_errors = _gamma_get_events_with_fallback(
            tag_slug,
            page_limit=right_limit,
            offset=offset + left_limit,
            depth=depth + 1,
        )
        return left_events + right_events, left_errors + right_errors
    except Exception as exc:
        _log_exception(
            "历史事件分页请求失败",
            exc,
            tag_slug=tag_slug,
            page_limit=page_limit,
            offset=offset,
            depth=depth,
        )
        return [], [f"{tag_slug} 第 {offset // max(page_limit, 1) + 1} 页历史事件获取失败：{exc}"]


def _gamma_get_event_by_slug(slug: str) -> Dict[str, Any]:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    resp = requests.get(
        f"{base_url}/events/slug/{slug}",
        timeout=max(1.0, POLYMARKET_HISTORY_PRICE_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _gamma_get_markets_by_slug(slug: str, limit: int = 50) -> List[Dict[str, Any]]:
    try:
        from src.collectors.polymarket_gamma import PolymarketGammaCollector

        collector = PolymarketGammaCollector()
        payload = collector.get_markets(slug=slug, limit=limit)
        return [item for item in _as_list(payload) if isinstance(item, dict)]
    except Exception as exc:
        _log_exception("Gamma markets 补拉失败，改用备用接口", exc, slug=slug, limit=limit)
        base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
        try:
            resp = requests.get(
                f"{base_url}/markets",
                params={"slug": slug, "limit": limit},
                timeout=max(1.0, POLYMARKET_HISTORY_PRICE_REQUEST_TIMEOUT),
            )
            resp.raise_for_status()
            return [item for item in _as_list(resp.json()) if isinstance(item, dict)]
        except Exception as fallback_exc:
            _log_exception("Gamma markets 备用接口也失败", fallback_exc, slug=slug, limit=limit)
            raise


def _fetch_price_history(token_id: str, start_ts: int, end_ts: int, fidelity: int) -> Any:
    clob_url = str(config["apis"]["py"]["clob_base_url"]).rstrip("/")
    resp = requests.get(
        f"{clob_url}/prices-history",
        params={
            "market": token_id,
            "fidelity": max(1, int(fidelity or 1)),
            "startTs": start_ts,
            "endTs": end_ts,
        },
        timeout=max(1.0, POLYMARKET_HISTORY_PRICE_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    return resp.json()


def _history_items(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, dict):
        for key in ("history", "data", "prices"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _price_points_from_history(market_id: str, token_id: str, payload: Any) -> List[Dict[str, Any]]:
    points = []
    for item in _history_items(payload):
        ts_raw = item.get("t") or item.get("timestamp") or item.get("time")
        price_raw = item.get("p") or item.get("price")
        if ts_raw in (None, "") or price_raw in (None, ""):
            continue
        try:
            ts_num = float(ts_raw)
            if ts_num > 10_000_000_000:
                ts_num = ts_num / 1000.0
            timestamp = datetime.fromtimestamp(ts_num, timezone.utc).isoformat()
            price = float(price_raw)
            volume = _to_float(item.get("v") or item.get("volume"))
        except (TypeError, ValueError, OSError):
            continue
        points.append({
            "market_id": market_id,
            "token_id": token_id,
            "timestamp": timestamp,
            "price": price,
            "volume": volume,
        })
    return points


def _task_snapshot(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "status": task.get("status"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
        "current_tag": task.get("current_tag") or "",
        "current_event": task.get("current_event") or "",
        "params": task.get("params") or {},
        "stats": task.get("stats") or {},
        "errors": task.get("errors") or [],
        "error_msg": task.get("error_msg") or "",
    }


def _update_task(task_id: str, **updates: Any) -> None:
    with _lock:
        task = _tasks.get(task_id)
        if task:
            task.update(updates)


def _append_error(task_id: str, message: str) -> None:
    with _lock:
        task = _tasks.get(task_id)
        if not task:
            return
        errors = task.setdefault("errors", [])
        errors.append(message)
        del errors[:-50]


def _bump_stat(stats: Dict[str, int], key: str, amount: int = 1) -> None:
    stats[key] = int(stats.get(key) or 0) + amount


def _log_exception(message: str, exc: Exception, **context: Any) -> None:
    try:
        _log.error(message, exc_info=True, **context)
    except Exception:
        print(f"[history_price_collection] {message} | context={context} | exc={exc}")
        traceback.print_exc()


def _collect_task(task_id: str, params: Dict[str, Any]) -> None:
    stats = {
        "scanned_events": 0,
        "matched_events": 0,
        "matched_conditions": 0,
        "collected_tokens": 0,
        "saved_price_points": 0,
        "skipped_price_points": 0,
        "failed": 0,
    }
    start_monotonic = time.monotonic()
    db = Database(str(DB_PATH))
    cutoff = datetime.now(timezone.utc) - timedelta(days=_to_int(params.get("days"), POLYMARKET_HISTORY_PRICE_DAYS))
    seen_events = set()
    page_limit = max(1, _to_int(params.get("page_limit"), POLYMARKET_HISTORY_PRICE_PAGE_LIMIT))
    max_pages = max(1, _to_int(params.get("max_pages"), POLYMARKET_HISTORY_PRICE_MAX_PAGES))
    event_volume_min = _to_float(params.get("event_volume_min"), POLYMARKET_HISTORY_PRICE_EVENT_VOLUME_MIN)
    condition_volume_min = _to_float(params.get("condition_volume_min"), POLYMARKET_HISTORY_PRICE_CONDITION_VOLUME_MIN)
    fidelity = max(1, _to_int(params.get("fidelity"), POLYMARKET_HISTORY_PRICE_FIDELITY))
    before_mins = _to_int(params.get("window_before_mins"), POLYMARKET_HISTORY_PRICE_WINDOW_BEFORE_MINS)
    after_mins = _to_int(params.get("window_after_mins"), POLYMARKET_HISTORY_PRICE_WINDOW_AFTER_MINS)
    run_timeout = max(5.0, _to_float(params.get("run_timeout"), POLYMARKET_HISTORY_PRICE_TASK_RUN_TIMEOUT))

    _log.info(
        "历史价格采集任务开始",
        task_id=task_id,
        tags=params.get("tags") or [],
        days=params.get("days"),
        event_volume_min=event_volume_min,
        condition_volume_min=condition_volume_min,
        fidelity=fidelity,
        window_before_mins=before_mins,
        window_after_mins=after_mins,
        page_limit=page_limit,
        max_pages=max_pages,
        run_timeout=run_timeout,
        cutoff=cutoff.isoformat(),
    )

    try:
        for tag in params.get("tags") or []:
            if time.monotonic() - start_monotonic >= run_timeout:
                _append_error(task_id, "任务达到运行时间上限，已提前停止")
                break
            _update_task(task_id, current_tag=tag, stats=dict(stats))
            _log.info("开始扫描类型", task_id=task_id, tag_slug=tag, current_stats=dict(stats))
            for page in range(max_pages):
                if time.monotonic() - start_monotonic >= run_timeout:
                    _append_error(task_id, "任务达到运行时间上限，已提前停止")
                    break
                try:
                    events, fetch_errors = _gamma_get_events_with_fallback(
                        tag,
                        page_limit=page_limit,
                        offset=page * page_limit,
                    )
                    for err in fetch_errors:
                        _append_error(task_id, err)
                except Exception as exc:
                    _bump_stat(stats, "failed")
                    _log_exception(
                        "历史事件页拉取异常",
                        exc,
                        tag_slug=tag,
                        page=page + 1,
                        page_limit=page_limit,
                        offset=page * page_limit,
                    )
                    _append_error(task_id, f"{tag} 第 {page + 1} 页历史事件获取失败：{exc}")
                    break
                _log.info(
                    "历史事件页完成",
                    task_id=task_id,
                    tag_slug=tag,
                    page=page + 1,
                    fetched_events=len(events),
                    fetch_errors=len(fetch_errors),
                    current_stats=dict(stats),
                )
                if not events:
                    if fetch_errors:
                        _log.info(
                            "历史事件页为空但存在错误，继续下一页",
                            task_id=task_id,
                            tag_slug=tag,
                            page=page + 1,
                        )
                        continue
                    _log.info(
                        "历史事件页为空，结束该类型扫描",
                        task_id=task_id,
                        tag_slug=tag,
                        page=page + 1,
                    )
                    break
                for raw_event in events:
                    _bump_stat(stats, "scanned_events")
                    event_id = _event_identity(raw_event)
                    slug = _event_slug(raw_event)
                    key = event_id or slug
                    if not key or key in seen_events:
                        continue
                    seen_events.add(key)
                    cleaned = _normalize_event(raw_event, [tag])
                    start_dt = _parse_dt(cleaned.get("start_time"))
                    if not start_dt or start_dt < cutoff:
                        _log.info(
                            "历史事件跳过：不在时间范围内",
                            task_id=task_id,
                            tag_slug=tag,
                            event_id=cleaned.get("event_id") or key,
                            slug=slug,
                            start_time=cleaned.get("start_time"),
                            cutoff=cutoff.isoformat(),
                        )
                        continue
                    volume = max(
                        _to_float(raw_event.get("volume")),
                        _to_float(raw_event.get("volume24hr") or raw_event.get("volume_24hr")),
                        _to_float(cleaned.get("volume")),
                        _to_float(cleaned.get("volume_24hr")),
                    )
                    if volume < event_volume_min:
                        _log.info(
                            "历史事件跳过：交易量不足",
                            task_id=task_id,
                            tag_slug=tag,
                            event_id=cleaned.get("event_id") or key,
                            slug=slug,
                            volume=volume,
                            event_volume_min=event_volume_min,
                        )
                        continue
                    _bump_stat(stats, "matched_events")
                    _log.info(
                        "历史事件命中",
                        task_id=task_id,
                        tag_slug=tag,
                        event_id=cleaned.get("event_id") or key,
                        slug=slug,
                        title=cleaned.get("title") or raw_event.get("title"),
                        start_time=cleaned.get("start_time"),
                        volume=volume,
                    )
                    _update_task(task_id, current_event=cleaned.get("title") or slug, stats=dict(stats))
                    try:
                        detail = _gamma_get_event_by_slug(slug) if slug else raw_event
                        if detail:
                            raw_event = detail
                            cleaned = _normalize_event(raw_event, [tag])
                    except Exception as exc:
                        _log_exception(
                            "历史事件详情补拉失败",
                            exc,
                            tag_slug=tag,
                            slug=slug,
                            event_id=cleaned.get("event_id") or key,
                        )
                        _append_error(task_id, f"{slug} 详情补拉失败，使用列表数据继续：{exc}")

                    window = _event_time_window(raw_event, cleaned, before_mins, after_mins)
                    if not window:
                        _log.error(
                            "历史事件缺少可用时间窗口",
                            tag_slug=tag,
                            slug=slug,
                            event_id=cleaned.get("event_id") or key,
                            title=cleaned.get("title") or raw_event.get("title"),
                        )
                        _append_error(task_id, f"{slug} 缺少比赛开始时间，跳过价格曲线")
                        continue
                    start_ts, end_ts = window
                    _log.info(
                        "历史事件时间窗口确定",
                        task_id=task_id,
                        tag_slug=tag,
                        event_id=cleaned.get("event_id") or key,
                        slug=slug,
                        start_ts=start_ts,
                        end_ts=end_ts,
                    )
                    if db.insert_event(cleaned) is False:
                        _bump_stat(stats, "failed")
                        _log.error(
                            "历史事件保存失败",
                            tag_slug=tag,
                            slug=slug,
                            event_id=cleaned.get("event_id") or key,
                            title=cleaned.get("title") or raw_event.get("title"),
                        )
                        _append_error(task_id, f"{slug} 事件保存失败")
                        continue

                    markets_for_event = _extract_markets(raw_event)
                    has_eligible_market = any(
                        _market_condition_id(m) and _market_token_ids(m)
                        for m in markets_for_event
                    )
                    _log.info(
                        "历史事件市场提取完成",
                        task_id=task_id,
                        tag_slug=tag,
                        event_id=cleaned.get("event_id") or key,
                        slug=slug,
                        markets_count=len(markets_for_event),
                        has_eligible_market=has_eligible_market,
                    )
                    if (not markets_for_event or not has_eligible_market) and slug:
                        try:
                            fallback_markets = _gamma_get_markets_by_slug(slug)
                            if fallback_markets:
                                markets_for_event = fallback_markets
                            _log.info(
                                "历史事件 market 补拉完成",
                                task_id=task_id,
                                tag_slug=tag,
                                event_id=cleaned.get("event_id") or key,
                                slug=slug,
                                fallback_markets=len(fallback_markets),
                            )
                        except Exception as exc:
                            _log_exception(
                                "历史事件 markets 补拉失败",
                                exc,
                                tag_slug=tag,
                                slug=slug,
                                event_id=cleaned.get("event_id") or key,
                            )
                            _append_error(task_id, f"{slug} markets 详情获取失败：{exc}")

                    eligible_market_count = 0
                    for raw_market in markets_for_event:
                        condition_id = _market_condition_id(raw_market)
                        market_volume = max(
                            _to_float(raw_market.get("volume")),
                            _to_float(raw_market.get("volume24hr") or raw_market.get("volume_24hr")),
                        )
                        token_ids = _market_token_ids(raw_market)
                        if not condition_id or not token_ids or market_volume < condition_volume_min:
                            _log.info(
                                "历史 market 跳过",
                                task_id=task_id,
                                tag_slug=tag,
                                event_id=cleaned.get("event_id") or key,
                                slug=slug,
                                condition_id=condition_id,
                                market_id=_market_id(raw_market),
                                token_ids=len(token_ids),
                                market_volume=market_volume,
                                condition_volume_min=condition_volume_min,
                            )
                            continue
                        market = _normalize_market(raw_market, str(cleaned.get("event_id") or key))
                        if not market.get("market_id"):
                            _log.info(
                                "历史 market 跳过：缺少 market_id",
                                task_id=task_id,
                                tag_slug=tag,
                                event_id=cleaned.get("event_id") or key,
                                slug=slug,
                                condition_id=condition_id,
                            )
                            continue
                        if db.insert_market(market) is False:
                            _bump_stat(stats, "failed")
                            _log.error(
                                "历史 market 保存失败",
                                tag_slug=tag,
                                slug=slug,
                                condition_id=condition_id,
                                market_id=market.get("market_id"),
                            )
                            _append_error(task_id, f"{slug} {condition_id} market 保存失败")
                            continue
                        _bump_stat(stats, "matched_conditions")
                        eligible_market_count += 1
                        _log.info(
                            "历史 market 命中",
                            task_id=task_id,
                            tag_slug=tag,
                            event_id=cleaned.get("event_id") or key,
                            slug=slug,
                            condition_id=condition_id,
                            market_id=market.get("market_id"),
                            token_ids=len(token_ids),
                            market_volume=market_volume,
                        )
                        for token_id in token_ids:
                            try:
                                history = _fetch_price_history(token_id, start_ts, end_ts, fidelity)
                                points = _price_points_from_history(str(market["market_id"]), token_id, history)
                                write_result = db.insert_price_points_unique(points)
                                _bump_stat(stats, "collected_tokens")
                                _bump_stat(stats, "saved_price_points", write_result.get("inserted", 0))
                                _bump_stat(stats, "skipped_price_points", write_result.get("skipped", 0))
                                _log.info(
                                    "历史价格点写入完成",
                                    task_id=task_id,
                                    tag_slug=tag,
                                    event_id=cleaned.get("event_id") or key,
                                    slug=slug,
                                    condition_id=condition_id,
                                    market_id=market.get("market_id"),
                                    token_id=token_id,
                                    fetched_points=len(points),
                                    inserted=write_result.get("inserted", 0),
                                    skipped=write_result.get("skipped", 0),
                                )
                            except Exception as exc:
                                _bump_stat(stats, "failed")
                                _log_exception(
                                    "价格曲线获取失败",
                                    exc,
                                    tag_slug=tag,
                                    slug=slug,
                                    event_id=cleaned.get("event_id") or key,
                                    condition_id=condition_id,
                                    market_id=market.get("market_id"),
                                    token_id=token_id,
                                    start_ts=start_ts,
                                    end_ts=end_ts,
                                    fidelity=fidelity,
                                )
                                _append_error(task_id, f"{slug} {condition_id} token {token_id} 曲线获取失败：{exc}")
                    if not eligible_market_count:
                        _log.info(
                            "历史事件没有命中的 market/token",
                            task_id=task_id,
                            tag_slug=tag,
                            event_id=cleaned.get("event_id") or key,
                            slug=slug,
                        )
                        _append_error(task_id, f"{slug} 没有找到满足条件的 market/token，已跳过")
                    _update_task(task_id, stats=dict(stats))
                if len(events) < page_limit:
                    break
        _update_task(
            task_id,
            status="done",
            stats=dict(stats),
            current_tag="",
            current_event="",
            finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        _log.info("历史价格采集任务结束", task_id=task_id, final_stats=dict(stats))
    except Exception as exc:
        _log_exception("历史价格采集任务异常终止", exc, task_id=task_id, params=params)
        _update_task(
            task_id,
            status="error",
            error_msg=str(exc),
            stats=dict(stats),
            finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )


def start_history_price_collection(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    raw = payload or {}
    tags = raw.get("tags")
    if isinstance(tags, str):
        tags = [item.strip() for item in tags.split(",") if item.strip()]
    elif isinstance(tags, Iterable):
        tags = [str(item).strip() for item in tags if str(item).strip()]
    else:
        tags = list(POLYMARKET_HISTORY_PRICE_TAG_SLUGS)
    if not tags:
        tags = list(POLYMARKET_HISTORY_PRICE_TAG_SLUGS)

    params = {
        "tags": tags,
        "days": _to_int(raw.get("days"), POLYMARKET_HISTORY_PRICE_DAYS),
        "event_volume_min": _to_float(raw.get("event_volume_min"), POLYMARKET_HISTORY_PRICE_EVENT_VOLUME_MIN),
        "condition_volume_min": _to_float(raw.get("condition_volume_min"), POLYMARKET_HISTORY_PRICE_CONDITION_VOLUME_MIN),
        "fidelity": _to_int(raw.get("fidelity"), POLYMARKET_HISTORY_PRICE_FIDELITY),
        "window_before_mins": _to_int(raw.get("window_before_mins"), POLYMARKET_HISTORY_PRICE_WINDOW_BEFORE_MINS),
        "window_after_mins": _to_int(raw.get("window_after_mins"), POLYMARKET_HISTORY_PRICE_WINDOW_AFTER_MINS),
        "page_limit": _to_int(raw.get("page_limit"), POLYMARKET_HISTORY_PRICE_PAGE_LIMIT),
        "max_pages": _to_int(raw.get("max_pages"), POLYMARKET_HISTORY_PRICE_MAX_PAGES),
        "run_timeout": _to_float(raw.get("run_timeout"), POLYMARKET_HISTORY_PRICE_TASK_RUN_TIMEOUT),
    }
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "status": "running",
        "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": None,
        "current_tag": "",
        "current_event": "",
        "params": params,
        "stats": {},
        "errors": [],
        "error_msg": "",
    }
    _log.info("历史价格采集任务已提交", task_id=task_id, params=params)
    with _lock:
        _tasks[task_id] = task
        ordered = sorted(_tasks.values(), key=lambda item: str(item.get("started_at") or ""))
        for old in ordered[: max(0, len(_tasks) - MAX_TASKS)]:
            if old.get("status") == "running":
                continue
            _tasks.pop(str(old.get("task_id") or ""), None)
        snapshot = _task_snapshot(task)

    thread = threading.Thread(target=_collect_task, args=(task_id, params), daemon=True)
    thread.start()
    return snapshot


def get_history_price_collection_status(task_id: str) -> Optional[Dict[str, Any]]:
    with _lock:
        task = _tasks.get(str(task_id or "").strip())
        return _task_snapshot(task) if task else None
