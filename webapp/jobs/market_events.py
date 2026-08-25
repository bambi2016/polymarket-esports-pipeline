"""市场管理事件采集任务。"""

import time
from typing import Any, Dict, Iterable, List, Set, Tuple

import requests

from src.processors.cleaner import DataCleaner
from src.utils.config import config
from src.utils.database import Database
from webapp.settings import (
    DB_PATH,
    POLYMARKET_MARKET_EVENT_TAG_SLUGS,
    POLYMARKET_MARKET_EVENTS_FETCH_CLOSED,
    POLYMARKET_MARKET_EVENTS_MAX_PAGES,
    POLYMARKET_MARKET_EVENTS_PAGE_LIMIT,
    POLYMARKET_MARKET_EVENTS_REQUEST_TIMEOUT,
    POLYMARKET_MARKET_EVENTS_RUN_TIMEOUT,
    POLYMARKET_MARKET_VOLUME_MAX_EVENTS,
    POLYMARKET_MARKET_VOLUME_RUN_TIMEOUT,
)


def _as_list(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("data", "events", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _event_identity(raw_event: Dict[str, Any]) -> str:
    return str(
        raw_event.get("id")
        or raw_event.get("event_id")
        or raw_event.get("eventId")
        or raw_event.get("slug")
        or ""
    ).strip()


def _event_slug(raw_event: Dict[str, Any]) -> str:
    return str(raw_event.get("slug") or raw_event.get("ticker") or _event_identity(raw_event)).strip()


def _extract_tag_values(raw_event: Dict[str, Any], source_tags: Iterable[str]) -> List[Any]:
    values: List[Any] = []
    for tag in raw_event.get("tags") or []:
        if isinstance(tag, dict):
            value = tag.get("slug") or tag.get("id") or tag.get("tag_id")
        else:
            value = tag
        if value not in (None, ""):
            values.append(value)

    existing = raw_event.get("tag_ids")
    if isinstance(existing, list):
        values.extend([value for value in existing if value not in (None, "")])

    values.extend([tag for tag in source_tags if tag])
    seen = set()
    unique = []
    for value in values:
        marker = str(value)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(value)
    return unique


def _normalize_event(raw_event: Dict[str, Any], source_tags: Iterable[str]) -> Dict[str, Any]:
    raw = dict(raw_event)
    source_tag_list = [tag for tag in source_tags if tag]
    event_id = _event_identity(raw)
    slug = _event_slug(raw)
    raw["id"] = event_id or slug
    raw["slug"] = slug
    raw["market_event_tag_slug"] = ",".join(source_tag_list)
    raw["market_event_tag_slugs"] = source_tag_list
    raw["tag_ids"] = _extract_tag_values(raw, source_tag_list)

    cleaned = DataCleaner.clean_event(raw)
    cleaned["event_id"] = cleaned.get("event_id") or event_id or slug
    cleaned["slug"] = cleaned.get("slug") or slug
    cleaned["league"] = ",".join(source_tag_list)
    if not cleaned.get("pm_url") and cleaned.get("slug"):
        cleaned["pm_url"] = f"https://polymarket.com/zh/event/{cleaned['slug']}"
    return cleaned


def _deadline_exceeded(deadline: float) -> bool:
    return time.monotonic() >= deadline


def _gamma_get_events(tag_slug: str, closed: bool, limit: int, offset: int) -> Any:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    params = {
        "limit": limit,
        "closed": "true" if closed else "false",
        "active": "false" if closed else "true",
        "tag_slug": tag_slug,
    }
    if offset > 0:
        params["offset"] = offset
    resp = requests.get(
        f"{base_url}/events",
        params=params,
        timeout=max(1.0, POLYMARKET_MARKET_EVENTS_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    return resp.json()


def _gamma_get_event_by_slug(slug: str) -> Dict[str, Any]:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    resp = requests.get(
        f"{base_url}/events/slug/{slug}",
        timeout=max(1.0, POLYMARKET_MARKET_EVENTS_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _to_float_or_none(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _volume_payload(raw_event: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "volume": _to_float_or_none(raw_event.get("volume")),
        "volume_24hr": _to_float_or_none(raw_event.get("volume24hr") or raw_event.get("volume_24hr")),
        "open_interest": _to_float_or_none(raw_event.get("openInterest") or raw_event.get("open_interest")),
        "liquidity": _to_float_or_none(raw_event.get("liquidity")),
        "data_updated_at": raw_event.get("updatedAt") or raw_event.get("updated_at") or "",
        "raw_data": raw_event,
    }


def _fetch_tag_events(
    tag_slug: str,
    closed: bool,
    deadline: float,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    events: List[Dict[str, Any]] = []
    errors: List[str] = []
    page_limit = max(1, POLYMARKET_MARKET_EVENTS_PAGE_LIMIT)
    max_pages = max(1, POLYMARKET_MARKET_EVENTS_MAX_PAGES)

    for page in range(max_pages):
        if _deadline_exceeded(deadline):
            errors.append("市场事件刷新达到运行时间上限，已提前停止")
            break
        offset = page * page_limit
        try:
            payload = _gamma_get_events(
                tag_slug=tag_slug,
                closed=closed,
                limit=page_limit,
                offset=offset,
            )
            page_events = _as_list(payload)
        except Exception as exc:
            errors.append(f"{tag_slug} {'closed' if closed else 'active'} 第 {page + 1} 页失败：{exc}")
            break

        if not page_events:
            break

        events.extend(page_events)
        if len(page_events) < page_limit:
            break

    return events, errors


def refresh_market_events() -> Dict[str, Any]:
    """按配置抓取 Polymarket 体育/电竞事件，保存到 events 表并去重。"""
    tag_slugs = [tag.strip() for tag in POLYMARKET_MARKET_EVENT_TAG_SLUGS if tag.strip()]
    if not tag_slugs:
        return {"status": "warning", "msg": "未配置市场事件 tag_slug", "saved": 0, "unique": 0}

    deadline = time.monotonic() + max(5.0, POLYMARKET_MARKET_EVENTS_RUN_TIMEOUT)
    db = Database(str(DB_PATH))
    by_id: Dict[str, Dict[str, Any]] = {}
    id_tags: Dict[str, Set[str]] = {}
    fetched = 0
    errors: List[str] = []

    for tag_slug in tag_slugs:
        if _deadline_exceeded(deadline):
            errors.append("市场事件刷新达到运行时间上限，已提前停止")
            break
        for closed in ([False, True] if POLYMARKET_MARKET_EVENTS_FETCH_CLOSED else [False]):
            if _deadline_exceeded(deadline):
                errors.append("市场事件刷新达到运行时间上限，已提前停止")
                break
            events, fetch_errors = _fetch_tag_events(tag_slug, closed=closed, deadline=deadline)
            errors.extend(fetch_errors)
            fetched += len(events)

            for raw_event in events:
                event_id = _event_identity(raw_event)
                slug = _event_slug(raw_event)
                key = event_id or slug
                if not key:
                    continue

                if key not in by_id:
                    by_id[key] = raw_event
                    id_tags[key] = set()
                elif raw_event.get("closed") is True:
                    by_id[key].update(raw_event)
                id_tags[key].add(tag_slug)

    saved = 0
    failed = 0
    for key, raw_event in by_id.items():
        cleaned = _normalize_event(raw_event, sorted(id_tags.get(key) or []))
        if not cleaned.get("event_id"):
            failed += 1
            continue
        if db.insert_event(cleaned):
            saved += 1
        else:
            failed += 1

    status = "ok" if not errors and failed == 0 else "warning"
    return {
        "status": status,
        "msg": f"市场事件刷新完成：抓取 {fetched} 条，去重 {len(by_id)} 条，入库 {saved} 条",
        "tag_slugs": tag_slugs,
        "fetched": fetched,
        "unique": len(by_id),
        "saved": saved,
        "failed": failed,
        "errors": errors[:20],
    }


def refresh_not_started_event_volumes() -> Dict[str, Any]:
    """每小时更新未开始事件的交易量。"""
    db = Database(str(DB_PATH))
    deadline = time.monotonic() + max(5.0, POLYMARKET_MARKET_VOLUME_RUN_TIMEOUT)
    rows = db.list_market_events(limit=10000, offset=0).get("items", [])

    candidates = []
    now = time.time()
    for row in rows:
        slug = str(row.get("slug") or "").strip()
        start_ts = None
        start_time = row.get("start_time")
        if start_time:
            text = str(start_time).strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                from datetime import datetime, timezone

                dt = datetime.fromisoformat(text)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                start_ts = dt.timestamp()
            except Exception:
                start_ts = None
        if slug and start_ts and start_ts > now:
            candidates.append(row)

    candidates.sort(key=lambda item: str(item.get("start_time") or ""))
    candidates = candidates[:max(1, POLYMARKET_MARKET_VOLUME_MAX_EVENTS)]

    updated = 0
    failed = 0
    errors: List[str] = []
    for row in candidates:
        if _deadline_exceeded(deadline):
            errors.append("未开始事件交易量刷新达到运行时间上限，已提前停止")
            break
        slug = str(row.get("slug") or "").strip()
        event_id = str(row.get("event_id") or "").strip()
        try:
            raw_event = _gamma_get_event_by_slug(slug)
            if db.update_event_volume(event_id, _volume_payload(raw_event)):
                updated += 1
            else:
                failed += 1
        except Exception as exc:
            failed += 1
            errors.append(f"{slug} 交易量刷新失败：{exc}")

    status = "ok" if not errors and failed == 0 else "warning"
    return {
        "status": status,
        "msg": f"未开始事件交易量刷新完成：候选 {len(candidates)} 个，更新 {updated} 个，失败 {failed} 个",
        "candidates": len(candidates),
        "updated": updated,
        "failed": failed,
        "errors": errors[:20],
    }
