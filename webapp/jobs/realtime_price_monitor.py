"""Polymarket 实时价格曲线监控任务。"""

from __future__ import annotations

import html
import json
import re
import smtplib
import threading
import time
import traceback
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from src.collectors.polymarket_gamma import PolymarketGammaCollector
from src.utils.config import config
from src.utils.database import Database
from src.utils.logger import logger
from webapp.jobs.history_price_collection import (
    _extract_markets,
    _market_condition_id,
    _market_outcomes,
    _market_token_ids,
    _to_float,
)
from webapp.jobs.market_events import _event_identity, _event_slug, _normalize_event
from webapp.services.realtime_price_monitor_config import (
    get_realtime_price_monitor_change_threshold,
    get_realtime_price_monitor_end_threshold,
    get_realtime_price_monitor_event_volume_min,
    get_realtime_price_monitor_min_alert_probability,
    set_realtime_price_monitor_change_threshold,
    set_realtime_price_monitor_end_threshold,
    set_realtime_price_monitor_event_volume_min,
    set_realtime_price_monitor_min_alert_probability,
)
from webapp.settings import (
    DB_PATH,
    EMAIL_AUTH_CODE,
    EMAIL_RECIPIENTS,
    EMAIL_SENDER,
    EMAIL_SMTP_HOST,
    EMAIL_SMTP_PORT,
    EMAIL_USE_SSL,
    POLYMARKET_REALTIME_PRICE_LOOKAHEAD_HOURS,
    POLYMARKET_REALTIME_PRICE_LOOKBACK_HOURS,
    POLYMARKET_REALTIME_PRICE_MAX_PAGES,
    POLYMARKET_REALTIME_PRICE_MONITOR_INTERVAL_MINS,
    POLYMARKET_REALTIME_PRICE_PAGE_LIMIT,
    POLYMARKET_REALTIME_PRICE_REQUEST_TIMEOUT,
    POLYMARKET_REALTIME_PRICE_RUN_TIMEOUT,
    POLYMARKET_REALTIME_PRICE_TAG_SLUGS,
)


DATA_API_BASE = "https://data-api.polymarket.com"
MAX_TASKS = 20
_tasks: Dict[str, Dict[str, Any]] = {}
_task_lock = threading.Lock()
_run_lock = threading.Lock()
_log = logger.bind(component="realtime_price_monitor")


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_dt(value: Any, default_tz=timezone.utc) -> Optional[datetime]:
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
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(timezone.utc)


def _format_cn(dt: Optional[datetime]) -> str:
    if not dt:
        return "-"
    return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _event_start_time(raw_event: Dict[str, Any]) -> Optional[datetime]:
    return (
        _parse_dt(raw_event.get("eventStartTime"))
        or _parse_dt(raw_event.get("gameStartTime"))
        or _parse_dt(raw_event.get("startTime"))
        or _parse_dt(raw_event.get("startDate"))
        or _parse_dt(raw_event.get("start_time"))
    )


def _event_end_time(raw_event: Dict[str, Any]) -> Optional[datetime]:
    return (
        _parse_dt(raw_event.get("endTime"))
        or _parse_dt(raw_event.get("endDate"))
        or _parse_dt(raw_event.get("end_time"))
        or _parse_dt(raw_event.get("endDateTime"))
    )


def _infer_match_duration_hours(title: str) -> int:
    text = str(title or "").lower()
    if re.search(r"\bbo1\b", text):
        return 2
    if re.search(r"\bbo3\b", text):
        return 4
    if re.search(r"\bbo5\b", text):
        return 6
    return 4


def _event_time_window(raw_event: Dict[str, Any]) -> Tuple[Optional[datetime], Optional[datetime]]:
    start_dt = _event_start_time(raw_event)
    end_dt = _event_end_time(raw_event)
    if not start_dt and end_dt:
        start_dt = end_dt - timedelta(hours=_infer_match_duration_hours(raw_event.get("title") or raw_event.get("question")))
    if start_dt and not end_dt:
        end_dt = start_dt + timedelta(hours=_infer_match_duration_hours(raw_event.get("title") or raw_event.get("question")))
    return start_dt, end_dt


def _market_segment_label(market: Dict[str, Any]) -> str:
    text = " ".join(
        str(part or "")
        for part in (
            market.get("question"),
            market.get("title"),
            market.get("subtitle"),
            market.get("description"),
        )
    ).lower()
    rules = [
        (r"\bgame\s*1\b", "第1局"),
        (r"\bgame\s*2\b", "第2局"),
        (r"\bgame\s*3\b", "第3局"),
        (r"\bmap\s*1\b", "第1图"),
        (r"\bmap\s*2\b", "第2图"),
        (r"\bmap\s*3\b", "第3图"),
        (r"\bset\s*1\b", "第1盘"),
        (r"\bset\s*2\b", "第2盘"),
        (r"\bset\s*3\b", "第3盘"),
        (r"\bhalf\s*1\b", "上半场"),
        (r"\bhalf\s*2\b", "下半场"),
        (r"\bfirst half\b", "上半场"),
        (r"\bsecond half\b", "下半场"),
        (r"\bmatch winner\b", "全场"),
        (r"\bwho will win\b", "全场"),
        (r"\bwinner\b", "全场"),
    ]
    for pattern, label in rules:
        if re.search(pattern, text):
            return label
    return "全场"


def _event_url(raw_event: Dict[str, Any], slug: str) -> str:
    for key in ("url", "eventUrl", "event_url", "link"):
        value = _normalize_text(raw_event.get(key))
        if value:
            return value
    return f"https://polymarket.com/zh/event/{slug}" if slug else ""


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
        "result": task.get("result"),
    }


def _trim_tasks() -> None:
    if len(_tasks) <= MAX_TASKS:
        return
    ordered = sorted(_tasks.values(), key=lambda item: str(item.get("started_at") or ""))
    for task in ordered[: max(0, len(_tasks) - MAX_TASKS)]:
        if task.get("status") == "running":
            continue
        _tasks.pop(str(task.get("task_id") or ""), None)


def _update_task(task_id: str, **updates: Any) -> None:
    with _task_lock:
        task = _tasks.get(task_id)
        if task:
            task.update(updates)


def _append_error(task_id: str, message: str) -> None:
    with _task_lock:
        task = _tasks.get(task_id)
        if not task:
            return
        errors = task.setdefault("errors", [])
        errors.append(message)
        del errors[:-50]


def _bump_stat(stats: Dict[str, Any], key: str, amount: int = 1) -> None:
    stats[key] = int(stats.get(key) or 0) + amount


def _log_exception(message: str, exc: Exception, **context: Any) -> None:
    try:
        _log.error(message, exc_info=True, **context)
    except Exception:
        print(f"[realtime_price_monitor] {message} | context={context} | exc={exc}")
        traceback.print_exc()


def _gamma_get_events(tag_slug: str, offset: int = 0, limit: int = 100) -> List[Dict[str, Any]]:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    resp = requests.get(
        f"{base_url}/events",
        params={
            "active": "true",
            "closed": "false",
            "archived": "false",
            "tag_slug": tag_slug,
            "order": "startDate",
            "ascending": "true",
            "limit": limit,
            "offset": offset,
        },
        timeout=max(1.0, POLYMARKET_REALTIME_PRICE_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("events", "data", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _gamma_get_event_by_slug(slug: str) -> Dict[str, Any]:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    resp = requests.get(
        f"{base_url}/events/slug/{slug}",
        timeout=max(1.0, POLYMARKET_REALTIME_PRICE_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    payload = resp.json()
    return payload if isinstance(payload, dict) else {}


def _gamma_get_markets_by_slug(slug: str) -> List[Dict[str, Any]]:
    try:
        collector = PolymarketGammaCollector()
        payload = collector.get_markets(slug=slug, limit=50)
        markets = payload if isinstance(payload, list) else payload.get("markets") if isinstance(payload, dict) else []
        return [item for item in markets or [] if isinstance(item, dict)]
    except Exception as exc:
        _log_exception("实时监控 markets 补拉失败，改用备用接口", exc, slug=slug)
        base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
        try:
            resp = requests.get(
                f"{base_url}/markets",
                params={"slug": slug, "limit": 50},
                timeout=max(1.0, POLYMARKET_REALTIME_PRICE_REQUEST_TIMEOUT),
            )
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, list):
                return [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, dict):
                for key in ("markets", "data", "results"):
                    value = payload.get(key)
                    if isinstance(value, list):
                        return [item for item in value if isinstance(item, dict)]
        except Exception as fallback_exc:
            _log_exception("实时监控 markets 备用接口也失败", fallback_exc, slug=slug)
        return []


def _gamma_get_tags() -> List[Dict[str, Any]]:
    try:
        collector = PolymarketGammaCollector()
        payload = collector.get_tags()
        return [item for item in payload if isinstance(item, dict)]
    except Exception as exc:
        _log_exception("实时监控 tags 获取失败", exc)
        return []


def _resolve_tag_slug(tag_slug: str) -> str:
    tag_slug = _normalize_text(tag_slug)
    if not tag_slug:
        return ""
    tags = _gamma_get_tags()
    if not tags:
        return tag_slug
    keyword_map = {
        "league-of-legends": ["league-of-legends", "league of legends", "lol"],
        "dota-2": ["dota-2", "dota 2", "dota", "the international"],
        "counter-strike": ["counter-strike", "counter strike", "cs2", "csgo"],
        "valorant": ["valorant"],
    }
    requested = tag_slug.lower()
    candidates = keyword_map.get(requested, [requested])
    for tag in tags:
        slug = _normalize_text(tag.get("slug"))
        name = _normalize_text(tag.get("name") or tag.get("title"))
        text = f"{slug} {name}".lower()
        if any(keyword in text for keyword in candidates):
            return slug or tag_slug
    return tag_slug


def _fetch_upcoming_events(tag_slug: str) -> Tuple[List[Dict[str, Any]], str, List[str]]:
    errors: List[str] = []
    tag_candidates = []
    resolved = _resolve_tag_slug(tag_slug)
    for candidate in (tag_slug, resolved):
        candidate = _normalize_text(candidate)
        if candidate and candidate not in tag_candidates:
            tag_candidates.append(candidate)

    events: List[Dict[str, Any]] = []
    seen = set()
    for candidate in tag_candidates:
        current_events: List[Dict[str, Any]] = []
        for page in range(max(1, POLYMARKET_REALTIME_PRICE_MAX_PAGES)):
            try:
                page_events = _gamma_get_events(candidate, offset=page * POLYMARKET_REALTIME_PRICE_PAGE_LIMIT, limit=POLYMARKET_REALTIME_PRICE_PAGE_LIMIT)
            except Exception as exc:
                message = f"{candidate} 第 {page + 1} 页事件获取失败：{exc}"
                errors.append(message)
                _log_exception("实时监控事件分页请求失败", exc, tag_slug=candidate, page=page + 1)
                break
            if not page_events:
                break
            current_events.extend(page_events)
            if len(page_events) < POLYMARKET_REALTIME_PRICE_PAGE_LIMIT:
                break

        if current_events:
            _log.info(
                "实时监控 tag 事件获取完成",
                requested_tag=tag_slug,
                resolved_tag=candidate,
                fetched=len(current_events),
            )
        elif candidate != tag_slug:
            _log.info("实时监控 tag 回退后仍无事件", requested_tag=tag_slug, resolved_tag=candidate)

        for item in current_events:
            event_id = _event_identity(item)
            slug = _event_slug(item)
            key = event_id or slug
            if not key or key in seen:
                continue
            seen.add(key)
            events.append(item)

        if events:
            break

    return events, (events and tag_candidates[0]) or resolved or tag_slug, errors


def _normalize_event_item(item: Dict[str, Any]) -> Dict[str, Any]:
    start_dt = _parse_dt(item.get("start_time"), default_tz=timezone.utc)
    end_dt = _parse_dt(item.get("end_time"), default_tz=timezone.utc)
    raw = item.get("raw_data") if isinstance(item.get("raw_data"), dict) else {}
    slug = _normalize_text(item.get("slug"))
    pm_url = _normalize_text(raw.get("url") or raw.get("eventUrl") or raw.get("link"))
    if not pm_url and slug:
        pm_url = f"https://polymarket.com/zh/event/{slug}"
    return {
        "event_id": _normalize_text(item.get("event_id")),
        "slug": slug,
        "title": _normalize_text(item.get("title")) or "-",
        "event_type": _normalize_text(item.get("event_type") or item.get("league") or item.get("game") or ""),
        "start_time": item.get("start_time") or "",
        "start_time_text": _format_cn(start_dt),
        "end_time": item.get("end_time") or "",
        "end_time_text": _format_cn(end_dt),
        "volume": _to_float(item.get("volume")),
        "pm_url": pm_url,
        "status": _normalize_text(item.get("status")) or "",
        "is_ended": bool(item.get("is_ended")),
    }


def _fetch_price_history(token_id: str, start_ts: int, end_ts: int, fidelity: int = 1) -> List[Dict[str, Any]]:
    clob_url = str(config["apis"]["py"]["clob_base_url"]).rstrip("/")
    resp = requests.get(
        f"{clob_url}/prices-history",
        params={
            "market": token_id,
            "fidelity": max(1, int(fidelity or 1)),
            "startTs": start_ts,
            "endTs": end_ts,
        },
        timeout=max(1.0, POLYMARKET_REALTIME_PRICE_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, dict):
        for key in ("history", "data", "prices"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _latest_history_point(points: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    valid = []
    for item in points:
        ts_raw = item.get("t") or item.get("timestamp") or item.get("time")
        price_raw = item.get("p") or item.get("price")
        if ts_raw in (None, "") or price_raw in (None, ""):
            continue
        try:
            ts_num = float(ts_raw)
            if ts_num > 10_000_000_000:
                ts_num = ts_num / 1000.0
            price = float(price_raw)
            volume = _to_float(item.get("v") or item.get("volume"))
            valid.append({
                "timestamp": datetime.fromtimestamp(ts_num, timezone.utc),
                "price": price,
                "volume": volume,
            })
        except Exception:
            continue
    if not valid:
        return None
    valid.sort(key=lambda row: row["timestamp"])
    return valid[-1]


def _price_snapshot_points(market_id: str, token_id: str, latest: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{
        "market_id": market_id,
        "token_id": token_id,
        "timestamp": latest["timestamp"].astimezone(timezone.utc).isoformat(),
        "price": latest["price"],
        "volume": latest.get("volume", 0.0),
    }]


def _should_alert(
    previous_price: Optional[float],
    current_price: float,
    threshold: float,
    min_alert_probability: float,
) -> Tuple[bool, float]:
    if previous_price in (None, 0) or current_price in (None, 0):
        return False, 0.0
    change_pct = abs(current_price - previous_price) / previous_price
    return (
        current_price >= float(min_alert_probability) and change_pct >= float(threshold),
        change_pct,
    )


def _is_token_ended(price: float, end_threshold: float) -> bool:
    return price >= float(end_threshold) or price <= (1 - float(end_threshold))


def _email_config_ready() -> bool:
    return bool(EMAIL_SMTP_HOST and EMAIL_SENDER and EMAIL_AUTH_CODE and EMAIL_RECIPIENTS)


def _format_price(value: Any) -> str:
    try:
        return f"{float(value):.4f}".rstrip("0").rstrip(".")
    except Exception:
        return "-"


def _format_pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:.2f}%"
    except Exception:
        return "-"


def _build_alert_email_html(alert_rows: List[Dict[str, Any]]) -> str:
    body_rows = []
    for row in alert_rows:
        body_rows.append(
            "<tr>"
            f"<td>{html.escape(str(row.get('event_title') or '-'))}</td>"
            f"<td style='max-width:260px;word-break:break-all;overflow-wrap:anywhere;'>"
            f"<a href=\"{html.escape(str(row.get('event_url') or ''), quote=True)}\" "
            f"style='color:#0d6efd;word-break:break-all;overflow-wrap:anywhere;' target='_blank' rel='noopener noreferrer'>"
            f"{html.escape(str(row.get('event_url') or '-'))}</a></td>"
            f"<td>{html.escape(str(row.get('market_title') or '-'))}</td>"
            f"<td>{html.escape(str(row.get('segment_label') or '全场'))}</td>"
            f"<td>{html.escape(str(row.get('outcome') or '-'))}</td>"
            f"<td>{html.escape(_format_price(row.get('previous_price')))}</td>"
            f"<td>{html.escape(_format_price(row.get('current_price')))}</td>"
            f"<td>{html.escape(_format_pct(row.get('change_pct')))}</td>"
            "</tr>"
        )
    return (
        "<html><body>"
        "<p>Polymarket 实时价格出现快速变化，请跟进。</p>"
        "<table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:14px;width:100%;table-layout:fixed;'>"
        "<thead><tr><th>事件</th><th>事件地址</th><th>条件</th><th>段位</th><th>方向</th><th>前值</th><th>现值</th><th>变化</th></tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table>"
        "</body></html>"
    )


def _send_alert_email(alert_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not alert_rows:
        return {"email_sent": False, "email_error": "no alerts"}
    if not _email_config_ready():
        return {"email_sent": False, "email_error": "邮箱配置不完整，跳过发送"}
    msg = MIMEMultipart("alternative")
    msg["Subject"] = "Polymarket 实时价格出现快速波动，请跟进"
    msg["From"] = EMAIL_SENDER
    msg["To"] = ", ".join(EMAIL_RECIPIENTS)
    msg.attach(MIMEText(_build_alert_email_html(alert_rows), "html", "utf-8"))
    try:
        if EMAIL_USE_SSL:
            smtp = smtplib.SMTP_SSL(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
        else:
            smtp = smtplib.SMTP(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
            smtp.starttls()
        try:
            smtp.login(EMAIL_SENDER, EMAIL_AUTH_CODE)
            smtp.sendmail(EMAIL_SENDER, EMAIL_RECIPIENTS, msg.as_string())
        finally:
            smtp.quit()
        return {"email_sent": True, "email_error": ""}
    except Exception as exc:
        return {"email_sent": False, "email_error": f"{type(exc).__name__}: {exc}"}


def _ensure_event_saved(db: Database, raw_event: Dict[str, Any], tag_slug: str) -> Dict[str, Any]:
    detail = raw_event
    slug = _event_slug(raw_event)
    try:
        if slug:
            detail = _gamma_get_event_by_slug(slug) or raw_event
    except Exception as exc:
        _log_exception("实时监控事件详情补拉失败", exc, slug=slug, tag_slug=tag_slug)
    tags = []
    for tag in detail.get("tags") or []:
        if isinstance(tag, dict):
            tag_slug_value = _normalize_text(tag.get("slug"))
            if tag_slug_value:
                tags.append(tag_slug_value)
    cleaned = _normalize_event(detail, tags or [tag_slug])
    if cleaned.get("event_id"):
        db.insert_event(cleaned)
    return detail


def _upsert_event_state(
    db: Database,
    raw_event: Dict[str, Any],
    detail: Dict[str, Any],
    tag_slugs: List[str],
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    monitor_status: str,
    hot_condition_count: int = 0,
    hot_token_count: int = 0,
    last_checked_at: str = "",
    last_alert_at: str = "",
    last_error: str = "",
    started_monitoring_at: str = "",
    ended_at: str = "",
) -> Dict[str, Any]:
    slug = _event_slug(detail or raw_event)
    event_id = _event_identity(detail or raw_event)
    record = {
        "event_id": event_id,
        "slug": slug,
        "title": _normalize_text((detail or raw_event).get("title")) or _normalize_text((detail or raw_event).get("question")) or "-",
        "pm_url": _event_url(detail or raw_event, slug),
        "tag_slugs": ",".join([tag for tag in tag_slugs if tag]),
        "event_type": _normalize_text((detail or raw_event).get("game") or (detail or raw_event).get("league") or (detail or raw_event).get("category") or ""),
        "start_time": start_dt.isoformat() if start_dt else "",
        "end_time": end_dt.isoformat() if end_dt else "",
        "volume": _to_float((detail or raw_event).get("volume")),
        "monitor_status": monitor_status,
        "hot_condition_count": hot_condition_count,
        "hot_token_count": hot_token_count,
        "last_checked_at": last_checked_at,
        "last_alert_at": last_alert_at,
        "last_error": last_error,
        "raw_data": detail or raw_event,
        "started_monitoring_at": started_monitoring_at,
        "ended_at": ended_at,
    }
    db.upsert_realtime_price_monitor_event(record)
    return record


def _event_all_tokens_ended(db: Database, event_id: str, end_threshold: float) -> bool:
    token_rows = db.list_realtime_price_monitor_tokens(event_id)
    if not token_rows:
        return False
    for row in token_rows:
        status = str(row.get("status") or "").strip().lower()
        if status == "ended":
            continue
        current_price = row.get("last_price")
        if current_price in (None, ""):
            return False
        try:
            if not _is_token_ended(float(current_price), end_threshold):
                return False
        except Exception:
            return False
    return True


def _reconcile_expired_monitor_events(db: Database, end_threshold: float) -> int:
    now = datetime.now(timezone.utc)
    now_text = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    reconciled = 0
    try:
        data = db.list_realtime_price_monitor_events(status="monitoring", limit=1000, offset=0)
        for event in data.get("items", []) or []:
            event_id = str(event.get("event_id") or "").strip()
            if not event_id:
                continue
            end_dt = _parse_dt(event.get("end_time"), default_tz=timezone.utc)
            should_end = bool(end_dt and now >= end_dt)
            if not should_end:
                should_end = _event_all_tokens_ended(db, event_id, end_threshold)
            if not should_end:
                continue
            if db.update_realtime_price_monitor_event_status(
                event_id,
                "ended",
                last_checked_at=event.get("last_checked_at") or now_text,
                ended_at=event.get("ended_at") or now_text,
            ):
                reconciled += 1
    except Exception as exc:
        _log_exception("实时监控事件收口失败", exc, end_threshold=end_threshold)
    return reconciled


def _run_monitor_cycle(task_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
    if not _run_lock.acquire(blocking=False):
        return {"status": "busy"}
    started_at = datetime.now(timezone.utc)
    started_text = started_at.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    db = Database(str(DB_PATH))
    stats = {
        "scanned_events": 0,
        "active_events": 0,
        "hot_conditions": 0,
        "hot_tokens": 0,
        "saved_points": 0,
        "alerts": 0,
        "ended_tokens": 0,
        "failed": 0,
        "skipped": 0,
    }
    alert_rows: List[Dict[str, Any]] = []
    lookback_hours = max(1, _to_int(params.get("lookback_hours"), POLYMARKET_REALTIME_PRICE_LOOKBACK_HOURS))
    lookahead_hours = max(1, _to_int(params.get("lookahead_hours"), POLYMARKET_REALTIME_PRICE_LOOKAHEAD_HOURS))
    raw_event_volume_min = params.get("event_volume_min")
    event_volume_min = (
        float(raw_event_volume_min)
        if raw_event_volume_min not in (None, "")
        else get_realtime_price_monitor_event_volume_min()
    )
    raw_change_threshold = params.get("change_threshold")
    change_threshold = (
        float(raw_change_threshold)
        if raw_change_threshold not in (None, "")
        else get_realtime_price_monitor_change_threshold()
    )
    raw_min_alert_probability = params.get("min_alert_probability")
    min_alert_probability = (
        float(raw_min_alert_probability)
        if raw_min_alert_probability not in (None, "")
        else get_realtime_price_monitor_min_alert_probability()
    )
    raw_end_threshold = params.get("end_threshold")
    end_threshold = (
        float(raw_end_threshold)
        if raw_end_threshold not in (None, "")
        else get_realtime_price_monitor_end_threshold()
    )
    tags = [str(item).strip() for item in (params.get("tags") or POLYMARKET_REALTIME_PRICE_TAG_SLUGS) if str(item).strip()]
    run_timeout = max(10.0, float(params.get("run_timeout") or POLYMARKET_REALTIME_PRICE_RUN_TIMEOUT))
    deadline = time.monotonic() + run_timeout
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(hours=lookback_hours)
    window_end = now + timedelta(hours=lookahead_hours)
    current_tag = ""
    current_event = ""

    _log.info(
        "实时监控任务开始",
        task_id=task_id,
        tags=tags,
        lookback_hours=lookback_hours,
        lookahead_hours=lookahead_hours,
        event_volume_min=event_volume_min,
        change_threshold=change_threshold,
        min_alert_probability=min_alert_probability,
        end_threshold=end_threshold,
        run_timeout=run_timeout,
    )

    try:
        for tag_slug in tags:
            if time.monotonic() >= deadline:
                _append_error(task_id, "任务达到运行时间上限，已提前停止")
                break
            current_tag = tag_slug
            _update_task(task_id, current_tag=current_tag, stats=dict(stats))
            events, resolved_tag, errors = _fetch_upcoming_events(tag_slug)
            for err in errors:
                _append_error(task_id, err)
            _log.info("实时监控事件候选获取完成", task_id=task_id, requested_tag=tag_slug, resolved_tag=resolved_tag, events=len(events))
            for raw_event in events:
                if time.monotonic() >= deadline:
                    _append_error(task_id, "任务达到运行时间上限，已提前停止")
                    break
                stats["scanned_events"] += 1
                slug = _event_slug(raw_event)
                event_id = _event_identity(raw_event)
                key = event_id or slug
                if not key:
                    continue
                start_dt, end_dt = _event_time_window(raw_event)
                if not start_dt:
                    _log.info("实时监控事件跳过：缺少开始时间", task_id=task_id, tag_slug=tag_slug, slug=slug)
                    stats["skipped"] += 1
                    continue
                if start_dt < window_start or start_dt > window_end:
                    continue
                detail = _ensure_event_saved(db, raw_event, tag_slug)
                start_dt, end_dt = _event_time_window(detail or raw_event)
                now = datetime.now(timezone.utc)
                if end_dt and now >= end_dt:
                    monitor_status = "ended"
                elif now < start_dt:
                    monitor_status = "upcoming"
                else:
                    monitor_status = "monitoring"
                if monitor_status == "monitoring":
                    stats["active_events"] += 1
                current_event = _normalize_text((detail or raw_event).get("title")) or slug
                _update_task(task_id, current_event=current_event, stats=dict(stats))

                markets = _extract_markets(detail or raw_event)
                if not markets and slug:
                    markets = _gamma_get_markets_by_slug(slug)
                hot_markets = []
                for market in markets:
                    market_volume = max(_to_float(market.get("volume")), _to_float(market.get("volume24hr") or market.get("volume_24hr")))
                    condition_id = _market_condition_id(market)
                    token_ids = _market_token_ids(market)
                    if not condition_id or not token_ids or market_volume < event_volume_min:
                        continue
                    hot_markets.append(market)
                stats["hot_conditions"] += len(hot_markets)

                event_token_count = 0
                event_last_alert_at = ""
                event_last_error = ""
                token_last_checked_at = started_text
                event_started_monitoring_at = started_text if monitor_status == "monitoring" else ""
                for market in hot_markets:
                    condition_id = _market_condition_id(market)
                    token_ids = _market_token_ids(market)
                    market_volume = max(_to_float(market.get("volume")), _to_float(market.get("volume24hr") or market.get("volume_24hr")))
                    market_title = _normalize_text(market.get("question") or market.get("title") or current_event)
                    segment_label = _market_segment_label(market)
                    outcomes = _market_outcomes(market)
                    market_id = _normalize_text(market.get("id") or market.get("market_id") or condition_id)
                    try:
                        db.insert_market({
                            "market_id": market_id,
                            "event_id": event_id,
                            "condition_id": condition_id,
                            "clob_token_ids": token_ids,
                            "question": market.get("question") or market_title,
                            "outcomes": outcomes,
                            "outcome_prices": market.get("outcome_prices") or [],
                            "volume": market_volume,
                            "liquidity": _to_float(market.get("liquidity")),
                            "volume_24hr": _to_float(market.get("volume24hr") or market.get("volume_24hr")),
                            "end_date": market.get("endDate") or market.get("end_date") or "",
                            "active": bool(market.get("active", True)),
                            "closed": bool(market.get("closed", False)),
                            "raw_data": market,
                        })
                    except Exception as exc:
                        _log_exception(
                            "实时监控 market 保存失败",
                            exc,
                            task_id=task_id,
                            event_id=event_id,
                            market_id=market_id,
                            condition_id=condition_id,
                        )
                    for idx, token_id in enumerate(token_ids):
                        if time.monotonic() >= deadline:
                            break
                        token_id = _normalize_text(token_id)
                        if not token_id:
                            continue
                        token_last_checked_at = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
                        try:
                            token_rows = db.list_realtime_price_monitor_tokens(event_id)
                            matched_token = next((row for row in token_rows if str(row.get("token_id") or "") == token_id), None)
                            if matched_token and str(matched_token.get("status") or "").lower() == "ended":
                                continue
                            end_ts = int(datetime.now(timezone.utc).timestamp())
                            start_ts = int((datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp())
                            history_points = _fetch_price_history(token_id, start_ts, end_ts, fidelity=1)
                            latest = _latest_history_point(history_points)
                            if not latest:
                                event_last_error = f"{market_title} / {token_id} 没有可用价格点"
                                db.upsert_realtime_price_monitor_token({
                                    "event_id": event_id,
                                    "market_id": market_id,
                                    "condition_id": condition_id,
                                    "token_id": token_id,
                                    "market_title": market_title,
                                    "outcome": outcomes[idx] if idx < len(outcomes) else "",
                                    "segment_label": segment_label,
                                    "market_volume": market_volume,
                                    "status": "watching",
                                    "last_checked_at": token_last_checked_at,
                                    "last_error": event_last_error,
                                })
                                continue
                            current_price = float(latest["price"])
                            prev_price = None
                            if matched_token and matched_token.get("last_price") not in (None, ""):
                                try:
                                    prev_price = float(matched_token.get("last_price"))
                                except Exception:
                                    prev_price = None
                            elif history_points:
                                prior = sorted(
                                    [
                                        point for point in history_points
                                        if point.get("price") not in (None, "")
                                    ],
                                    key=lambda row: (
                                        _parse_dt(row.get("timestamp")) or
                                        datetime.fromtimestamp(float(row.get("t") or row.get("timestamp") or 0), timezone.utc)
                                    ),
                                )
                                if len(prior) >= 2:
                                    try:
                                        prev_price = float(prior[-2].get("p") or prior[-2].get("price"))
                                    except Exception:
                                        prev_price = None
                            alert_needed, change_pct = _should_alert(
                                prev_price,
                                current_price,
                                change_threshold,
                                min_alert_probability,
                            )
                            ended = _is_token_ended(current_price, end_threshold)
                            token_status = "ended" if ended else "watching"
                            if ended:
                                stats["ended_tokens"] += 1
                            snapshot = _price_snapshot_points(market_id, token_id, latest)
                            write_result = db.insert_price_points_unique(snapshot)
                            stats["saved_points"] += int(write_result.get("inserted") or 0)
                            if alert_needed:
                                stats["alerts"] += 1
                                alert_rows.append({
                                    "event_id": event_id,
                                    "event_title": current_event,
                                    "event_url": _event_url(detail or raw_event, slug),
                                    "market_id": market_id,
                                    "condition_id": condition_id,
                                    "market_title": market_title,
                                    "outcome": outcomes[idx] if idx < len(outcomes) else "",
                                    "segment_label": segment_label,
                                    "previous_price": prev_price,
                                    "current_price": current_price,
                                    "change_pct": change_pct,
                                    "token_id": token_id,
                                })
                                event_last_alert_at = token_last_checked_at
                                _log.info(
                                    "实时监控触发价格告警",
                                    task_id=task_id,
                                    event_id=event_id,
                                    slug=slug,
                                    market_id=market_id,
                                    condition_id=condition_id,
                                    token_id=token_id,
                                    previous_price=prev_price,
                                    current_price=current_price,
                                    change_pct=change_pct,
                                )
                            db.upsert_realtime_price_monitor_token({
                                "event_id": event_id,
                                "market_id": market_id,
                                "condition_id": condition_id,
                                "token_id": token_id,
                                "market_title": market_title,
                                "outcome": outcomes[idx] if idx < len(outcomes) else "",
                                "segment_label": segment_label,
                                "market_volume": market_volume,
                                "last_price": current_price,
                                "prev_price": prev_price,
                                "change_pct": change_pct,
                                "status": token_status,
                                "last_checked_at": token_last_checked_at,
                                "last_alert_at": event_last_alert_at if alert_needed else "",
                                "last_error": "",
                                "ended_at": token_last_checked_at if ended else "",
                            })
                            event_token_count += 1
                            stats["hot_tokens"] += 1
                            _log.info(
                                "实时监控 token 刷新完成",
                                task_id=task_id,
                                event_id=event_id,
                                market_id=market_id,
                                condition_id=condition_id,
                                token_id=token_id,
                                current_price=current_price,
                                prev_price=prev_price,
                                ended=ended,
                            )
                        except Exception as exc:
                            stats["failed"] += 1
                            event_last_error = f"{market_title} / {token_id} 监控失败：{exc}"
                            _log_exception(
                                "实时监控 token 处理失败",
                                exc,
                                task_id=task_id,
                                event_id=event_id,
                                market_id=market_id,
                                condition_id=condition_id,
                                token_id=token_id,
                            )
                            db.upsert_realtime_price_monitor_token({
                                "event_id": event_id,
                                "market_id": market_id,
                                "condition_id": condition_id,
                                "token_id": token_id,
                                "market_title": market_title,
                                "outcome": outcomes[idx] if idx < len(outcomes) else "",
                                "segment_label": segment_label,
                                "market_volume": market_volume,
                                "status": "watching",
                                "last_checked_at": token_last_checked_at,
                                "last_error": str(exc),
                            })

                event_should_end = monitor_status == "ended" or bool(end_dt and datetime.now(timezone.utc) >= end_dt)
                if not event_should_end:
                    event_should_end = _event_all_tokens_ended(db, event_id, end_threshold)
                if event_should_end:
                    monitor_status = "ended"
                ended_at_text = token_last_checked_at if event_token_count else started_text
                db.upsert_realtime_price_monitor_event({
                    "event_id": event_id,
                    "slug": slug,
                    "title": current_event,
                    "pm_url": _event_url(detail or raw_event, slug),
                    "tag_slugs": ",".join([tag_slug]),
                    "event_type": _normalize_text((detail or raw_event).get("game") or (detail or raw_event).get("league") or ""),
                    "start_time": start_dt.isoformat() if start_dt else "",
                    "end_time": end_dt.isoformat() if end_dt else "",
                    "volume": _to_float((detail or raw_event).get("volume")),
                    "monitor_status": monitor_status,
                    "hot_condition_count": len(hot_markets),
                    "hot_token_count": event_token_count,
                    "last_checked_at": token_last_checked_at if event_token_count else started_text,
                    "last_alert_at": event_last_alert_at,
                    "last_error": event_last_error,
                    "raw_data": detail or raw_event,
                    "started_monitoring_at": started_text if monitor_status == "monitoring" else "",
                    "ended_at": ended_at_text if monitor_status == "ended" else "",
                })
                _update_task(task_id, stats=dict(stats))

        email_result = _send_alert_email(alert_rows)
        if alert_rows:
            for row in alert_rows:
                db.insert_realtime_price_monitor_alert({
                    **row,
                    "alert_type": "price_jump",
                    "message": f"{row.get('market_title')} 价格在一分钟内变化超过阈值",
                    "email_sent": bool(email_result.get("email_sent")),
                    "email_error": email_result.get("email_error", ""),
                })
        reconciled_ended = _reconcile_expired_monitor_events(db, end_threshold)
        result = {
            "status": "ok" if not stats["failed"] else "warning",
            "stats": stats,
            "alert_count": len(alert_rows),
            "email_sent": bool(email_result.get("email_sent")),
            "email_error": email_result.get("email_error", ""),
            "reconciled_ended_events": reconciled_ended,
            "tag_slugs": tags,
            "started_at": started_text,
            "finished_at": datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        }
        _log.info("实时监控任务结束", task_id=task_id, result=result)
        return result
    finally:
        _run_lock.release()


def run_realtime_price_monitor_once(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """给定时任务或手动调试调用的一次性执行入口。"""
    params = payload or {}
    task_id = f"scheduled-{uuid.uuid4().hex[:8]}"
    return _run_monitor_cycle(task_id, params)


def start_realtime_price_monitor(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    raw = payload or {}
    tags = raw.get("tags")
    if isinstance(tags, str):
        tags = [item.strip() for item in tags.split(",") if item.strip()]
    elif isinstance(tags, Iterable):
        tags = [str(item).strip() for item in tags if str(item).strip()]
    else:
        tags = list(POLYMARKET_REALTIME_PRICE_TAG_SLUGS)
    if not tags:
        tags = list(POLYMARKET_REALTIME_PRICE_TAG_SLUGS)

    raw_event_volume_min = raw.get("event_volume_min")
    if raw_event_volume_min not in (None, ""):
        event_volume_min = set_realtime_price_monitor_event_volume_min(raw_event_volume_min)
    else:
        event_volume_min = get_realtime_price_monitor_event_volume_min()

    raw_change_threshold = raw.get("change_threshold")
    if raw_change_threshold not in (None, ""):
        change_threshold = set_realtime_price_monitor_change_threshold(raw_change_threshold)
    else:
        change_threshold = get_realtime_price_monitor_change_threshold()

    raw_min_alert_probability = raw.get("min_alert_probability")
    if raw_min_alert_probability not in (None, ""):
        min_alert_probability = set_realtime_price_monitor_min_alert_probability(raw_min_alert_probability)
    else:
        min_alert_probability = get_realtime_price_monitor_min_alert_probability()

    raw_end_threshold = raw.get("end_threshold")
    if raw_end_threshold not in (None, ""):
        end_threshold = set_realtime_price_monitor_end_threshold(raw_end_threshold)
    else:
        end_threshold = get_realtime_price_monitor_end_threshold()

    params = {
        "tags": tags,
        "lookback_hours": _to_int(raw.get("lookback_hours"), POLYMARKET_REALTIME_PRICE_LOOKBACK_HOURS),
        "lookahead_hours": _to_int(raw.get("lookahead_hours"), POLYMARKET_REALTIME_PRICE_LOOKAHEAD_HOURS),
        "event_volume_min": event_volume_min,
        "change_threshold": change_threshold,
        "min_alert_probability": min_alert_probability,
        "end_threshold": end_threshold,
        "run_timeout": float(raw.get("run_timeout") or POLYMARKET_REALTIME_PRICE_RUN_TIMEOUT),
    }
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "status": "running",
        "started_at": datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": None,
        "current_tag": "",
        "current_event": "",
        "params": params,
        "stats": {},
        "errors": [],
        "error_msg": "",
        "result": None,
    }
    with _task_lock:
        _tasks[task_id] = task
        _trim_tasks()
    _log.info("实时监控任务已提交", task_id=task_id, params=params)
    thread = threading.Thread(target=_run_realtime_price_monitor_task, args=(task_id, params), daemon=True)
    thread.start()
    return _task_snapshot(task)


def _run_realtime_price_monitor_task(task_id: str, params: Dict[str, Any]) -> None:
    try:
        result = _run_monitor_cycle(task_id, params)
        _update_task(
            task_id,
            status="done" if result.get("status") == "ok" else result.get("status") or "done",
            finished_at=result.get("finished_at"),
            result=result,
            current_tag="",
            current_event="",
        )
    except Exception as exc:
        _log_exception("实时监控任务异常终止", exc, task_id=task_id, params=params)
        _update_task(
            task_id,
            status="error",
            error_msg=str(exc),
            finished_at=datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            current_tag="",
            current_event="",
        )


def get_realtime_price_monitor_status(task_id: str) -> Optional[Dict[str, Any]]:
    with _task_lock:
        task = _tasks.get(str(task_id or "").strip())
        return _task_snapshot(task) if task else None
