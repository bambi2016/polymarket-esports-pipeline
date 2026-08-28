"""市场管理页面与 API。"""

import json
import re
import threading
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse

from src.utils.config import config
from src.utils.database import Database
from webapp.settings import (
    POLYMARKET_MARKET_EVENT_TAG_SLUGS,
    POLYMARKET_MARKET_EVENTS_REQUEST_TIMEOUT,
)
from webapp.services.account_pnl import get_or_fetch_account_pnl

router = APIRouter(tags=["market_management"])

templates = None
CN_TZ = ZoneInfo("Asia/Shanghai")
DATA_API_BASE = "https://data-api.polymarket.com"
MAX_ANALYSIS_TASKS = 20
MIN_HOLDER_AMOUNT = 1000.0
_analysis_tasks: Dict[str, Dict[str, Any]] = {}
_analysis_event_tasks: Dict[str, str] = {}
_analysis_tasks_lock = threading.Lock()


def init(_templates):
    global templates
    templates = _templates


def _parse_dt(value: Any, default_tz=CN_TZ) -> Optional[datetime]:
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
    return dt


def _to_input_value(dt: datetime) -> str:
    return dt.astimezone(CN_TZ).strftime("%Y-%m-%dT%H:%M")


def _to_cn_text(dt: Optional[datetime]) -> str:
    if not dt:
        return "-"
    return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M")


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_float_filter(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _normalize_wallet(value: Any) -> str:
    return str(value or "").strip().lower()


def _event_is_ended(item: Dict[str, Any]) -> bool:
    status = str(item.get("status") or "").lower()
    raw = item.get("raw_data") if isinstance(item.get("raw_data"), dict) else {}
    return (
        status in {"ended", "closed", "resolved", "final", "finished"}
        or raw.get("closed") is True
    )


def _event_state(item: Dict[str, Any], now: Optional[datetime] = None) -> str:
    if _event_is_ended(item):
        return "ended"
    start_dt = _parse_dt(item.get("start_time"), default_tz=timezone.utc)
    if not start_dt:
        return "unknown"
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return "not_started" if start_dt.astimezone(timezone.utc) > now.astimezone(timezone.utc) else "running"


def _event_type_text(item: Dict[str, Any]) -> str:
    raw = item.get("raw_data") if isinstance(item.get("raw_data"), dict) else {}
    source_tags = raw.get("market_event_tag_slugs")
    if isinstance(source_tags, list) and source_tags:
        return "、".join(str(tag) for tag in source_tags if tag)
    if item.get("league"):
        return str(item["league"])
    if item.get("game") and item.get("game") != "unknown":
        return str(item["game"])
    if item.get("pm_sport"):
        return str(item["pm_sport"])
    return "-"


def _gamma_get_event_by_slug(slug: str) -> Dict[str, Any]:
    base_url = str(config["apis"]["py"]["base_url"]).rstrip("/")
    resp = requests.get(
        f"{base_url}/events/slug/{slug}",
        timeout=max(1.0, POLYMARKET_MARKET_EVENTS_REQUEST_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


def _extract_slug_from_url_or_text(value: str) -> str:
    """支持完整 Polymarket URL 或直接输入 slug。"""
    text = str(value or "").strip()
    if not text:
        return ""
    embedded_url = re.search(r"https?://[^\s\])>\"']+", text)
    if embedded_url:
        text = embedded_url.group(0)
    text = text.strip(" \t\r\n<>[]()\"'")
    if text.startswith("http://") or text.startswith("https://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(text)
        parts = [unquote(part).strip() for part in parsed.path.split("/") if part.strip()]
        for part in reversed(parts):
            if part not in {"zh", "event", "events", "sports", "esports"}:
                return part
        return ""
    return re.sub(r"[?#].*$", "", text).strip().strip("/")


def _save_market_event_from_gamma_slug(slug: str) -> Tuple[Dict[str, Any], str]:
    """按 slug 查本地；本地不存在时从 Gamma 拉取并保存。"""
    slug = _extract_slug_from_url_or_text(slug)
    if not slug:
        raise ValueError("未识别到事件 slug")

    db = Database()
    event = db.get_market_event(slug=slug)
    if event:
        return event, "local"

    from webapp.jobs.market_events import _normalize_event

    raw_event = _gamma_get_event_by_slug(slug)
    if not raw_event:
        raise ValueError("Polymarket 未返回事件信息")

    source_tags = []
    for tag in raw_event.get("tags") or []:
        if isinstance(tag, dict):
            tag_slug = str(tag.get("slug") or "").strip()
            if tag_slug:
                source_tags.append(tag_slug)
    cleaned = _normalize_event(raw_event, source_tags)
    if not cleaned.get("event_id"):
        raise ValueError("事件缺少 event_id，无法保存")
    if not db.insert_event(cleaned):
        raise RuntimeError("事件保存失败")
    saved = db.get_market_event(event_id=str(cleaned.get("event_id") or ""), slug=str(cleaned.get("slug") or slug)) or cleaned
    return saved, "imported"


def _extract_markets(raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    markets = raw.get("markets")
    if isinstance(markets, list):
        return [item for item in markets if isinstance(item, dict)]
    if isinstance(markets, str):
        parsed = _as_list(markets)
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _market_condition_id(market: Dict[str, Any]) -> str:
    return str(
        market.get("conditionId")
        or market.get("condition_id")
        or market.get("condition")
        or ""
    ).strip()


def _market_clob_token_ids(market: Dict[str, Any]) -> List[str]:
    tokens = (
        market.get("clobTokenIds")
        or market.get("clob_token_ids")
        or market.get("tokens")
        or []
    )
    if isinstance(tokens, str):
        parsed = _as_list(tokens)
        if parsed:
            tokens = parsed
        elif "," in tokens:
            tokens = [part.strip() for part in tokens.split(",")]
        else:
            tokens = [tokens.strip()] if tokens.strip() else []
    if isinstance(tokens, list):
        return [str(token or "").strip() for token in tokens if str(token or "").strip()]
    return []


def _market_outcomes(market: Dict[str, Any]) -> List[str]:
    outcomes = market.get("outcomes") or []
    if isinstance(outcomes, str):
        parsed = _as_list(outcomes)
        outcomes = parsed if parsed else [part.strip() for part in outcomes.split(",")]
    if isinstance(outcomes, list):
        values = []
        for item in outcomes:
            if isinstance(item, dict):
                text = item.get("name") or item.get("title") or item.get("value")
            else:
                text = item
            if str(text or "").strip():
                values.append(str(text).strip())
        return values
    return []


def _fetch_holders(condition_id: str, limit: int) -> Any:
    resp = requests.get(
        f"{DATA_API_BASE}/holders",
        params={"market": condition_id, "limit": limit},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def _holder_groups(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            return [item for item in payload["data"] if isinstance(item, dict)]
        if isinstance(payload.get("holders"), list):
            return [payload]
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _wallet_from_holder(holder: Dict[str, Any]) -> str:
    for key in ("proxyWallet", "proxy_wallet", "wallet", "address", "user", "userAddress"):
        wallet = _normalize_wallet(holder.get(key))
        if wallet.startswith("0x"):
            return wallet
    return ""


def _holder_amount(holder: Dict[str, Any]) -> float:
    for key in ("amount", "balance", "shares", "size", "quantity", "value"):
        if key in holder:
            return _to_float(holder.get(key))
    return 0.0


def _holder_display_name(holder: Dict[str, Any], stats: Dict[str, Any]) -> str:
    for source in (stats, holder):
        for key in ("user_name", "userName", "name", "pseudonym"):
            text = str(source.get(key) or "").strip()
            if text:
                return text
    wallet = _wallet_from_holder(holder)
    return f"{wallet[:6]}...{wallet[-4:]}" if wallet else "-"


def _score_fields_from_record(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not record:
        return {}
    score = record.get("score") if isinstance(record.get("score"), dict) else {}
    return {
        "account_score": score.get("expert_score", record.get("expert_score")),
        "hidden_master_score": score.get("hidden_master_score", record.get("hidden_master_score")),
        "score_confidence": score.get("confidence", record.get("confidence")),
        "score_generated_at": record.get("generated_at") or "",
    }


def _holder_stats_from_metrics(wallet: str,
                               metrics: Dict[str, Any],
                               source: str,
                               known: bool = True) -> Dict[str, Any]:
    all_pnl = _to_float(metrics.get("all_pnl") or metrics.get("total_profit"))
    all_vol = _to_float(metrics.get("all_vol"))
    raw_roi = metrics.get("all_roi")
    all_roi = _to_float(raw_roi) if raw_roi not in (None, "") else (all_pnl / all_vol if all_vol else None)
    return {
        "wallet": wallet,
        "known": known,
        "user_name": metrics.get("user_name") or metrics.get("userName") or "",
        "all_roi": all_roi,
        "all_pnl": all_pnl if known else None,
        "all_vol": all_vol if known else None,
        "source": source,
    }


def _ensure_holder_pnl_cached(wallet: str, db: Database) -> None:
    try:
        get_or_fetch_account_pnl(
            wallet,
            interval="all",
            fidelity="1d",
            prefer_cached=True,
            db=db,
        )
    except Exception as exc:
        print(f"Fetch holder pnl cache failed: {wallet} {exc}")


def _fetch_holder_stats(wallet: str, db: Database, cache: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    wallet = _normalize_wallet(wallet)
    if not wallet:
        return {
            "wallet": "",
            "known": False,
            "all_roi": None,
            "all_pnl": None,
            "all_vol": None,
            "account_score": None,
            "score_error": "",
        }
    if wallet in cache:
        return cache[wallet]

    saved_score = db.get_account_score(wallet)
    record = db.get_leaderboard_tracker(wallet) or {}
    if record:
        stats = _holder_stats_from_metrics(wallet, record, "db", known=True)
        stats.update(_score_fields_from_record(saved_score))
        if stats.get("account_score") is None:
            try:
                from webapp.routers.account_score import score_wallet_from_metrics

                _ensure_holder_pnl_cached(wallet, db)
                scored = score_wallet_from_metrics(wallet, record)
                stats.update(_score_fields_from_record(scored))
                metrics = scored.get("metrics") if isinstance(scored.get("metrics"), dict) else {}
                if metrics:
                    stats["user_name"] = metrics.get("user_name") or stats.get("user_name") or ""
                    stats["all_roi"] = _to_float(metrics.get("all_roi"))
                    stats["all_pnl"] = _to_float(metrics.get("total_profit") or metrics.get("all_pnl"))
            except Exception as exc:
                stats["score_error"] = str(exc)
                print(f"Score holder from local metrics failed: {wallet} {exc}")
        cache[wallet] = stats
        return stats

    if saved_score:
        metrics = saved_score.get("metrics") if isinstance(saved_score.get("metrics"), dict) else {}
        stats = _holder_stats_from_metrics(wallet, metrics, "score_cache", known=True)
        stats.update(_score_fields_from_record(saved_score))
        cache[wallet] = stats
        return stats

    try:
        from scripts.collect_leaderboard import collect_single_account

        entry = collect_single_account(wallet) or {}
        if entry:
            db.upsert_leaderboard_trackers([entry])
    except Exception as exc:
        entry = {}
        print(f"Collect holder account failed: {wallet} {exc}")

    if not entry:
        stats = {
            "wallet": wallet,
            "known": False,
            "user_name": "",
            "all_roi": None,
            "all_pnl": None,
            "all_vol": None,
            "account_score": None,
            "hidden_master_score": None,
            "score_confidence": None,
            "score_generated_at": "",
            "score_error": "未获取到用户信息",
            "source": "unknown",
        }
        cache[wallet] = stats
        return stats

    stats = _holder_stats_from_metrics(wallet, entry, "api", known=True)
    try:
        from webapp.routers.account_score import score_wallet_from_metrics

        _ensure_holder_pnl_cached(wallet, db)
        scored = score_wallet_from_metrics(wallet, entry)
        stats.update(_score_fields_from_record(scored))
    except Exception as exc:
        stats["score_error"] = str(exc)
        print(f"Score holder after collect failed: {wallet} {exc}")
    cache[wallet] = stats
    return stats


def _outcome_key(
    group: Dict[str, Any],
    holder: Dict[str, Any],
    token_ids: List[str],
    outcomes: List[str],
) -> Tuple[int, str]:
    token = str(
        holder.get("asset")
        or holder.get("token")
        or holder.get("tokenId")
        or group.get("asset")
        or group.get("token")
        or group.get("tokenId")
        or group.get("clobTokenId")
        or ""
    ).strip()
    outcome_index_raw = (
        holder.get("outcomeIndex")
        if holder.get("outcomeIndex") is not None
        else group.get("outcomeIndex")
    )
    try:
        outcome_index = int(outcome_index_raw)
    except (TypeError, ValueError):
        outcome_index = token_ids.index(token) if token in token_ids else -1
    if outcome_index < 0 and token in token_ids:
        outcome_index = token_ids.index(token)
    outcome = (
        str(outcomes[outcome_index]).strip()
        if 0 <= outcome_index < len(outcomes)
        else str(holder.get("outcome") or group.get("outcome") or token or "未知方向").strip()
    )
    return outcome_index, outcome or "未知方向"


def _analyze_market_holders(
    market: Dict[str, Any],
    holder_limit: int,
    min_volume: float,
    db: Database,
    stats_cache: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    condition_id = _market_condition_id(market)
    title = str(
        market.get("question")
        or market.get("title")
        or market.get("groupItemTitle")
        or "-"
    ).strip()
    outcomes = _market_outcomes(market)
    token_ids = _market_clob_token_ids(market)
    market_volume = _to_float(market.get("volume"))
    result: Dict[str, Any] = {
        "condition_id": condition_id,
        "market_title": title,
        "outcomes": outcomes,
        "token_ids": token_ids,
        "volume": market_volume,
        "status": "ok",
        "msg": "",
        "sides": [],
    }
    if market_volume < min_volume:
        result["status"] = "skipped"
        result["msg"] = (
            f"市场交易量 {market_volume:,.0f} USDC 低于分析阈值 "
            f"{min_volume:,.0f} USDC，已忽略"
        )
        return result
    if not condition_id:
        result["status"] = "error"
        result["msg"] = "缺少 conditionId，无法查询顶级持仓者"
        return result

    payload = _fetch_holders(condition_id, holder_limit)
    side_map: Dict[str, Dict[str, Any]] = {}
    for group in _holder_groups(payload):
        holders = group.get("holders") if isinstance(group.get("holders"), list) else []
        if not holders and _wallet_from_holder(group):
            holders = [group]
        for holder in holders:
            if not isinstance(holder, dict):
                continue
            wallet = _wallet_from_holder(holder)
            if not wallet:
                continue
            amount = _holder_amount(holder)
            if amount < MIN_HOLDER_AMOUNT:
                continue
            outcome_index, outcome = _outcome_key(group, holder, token_ids, outcomes)
            side_key = str(outcome_index) if outcome_index >= 0 else outcome
            stats = _fetch_holder_stats(wallet, db, stats_cache)
            all_roi = stats.get("all_roi")
            roi_known = isinstance(all_roi, (int, float))
            holder_row = {
                "wallet": wallet,
                "user_name": _holder_display_name(holder, stats),
                "amount": amount,
                "outcome": outcome,
                "outcome_index": outcome_index,
                "all_roi": all_roi if roi_known else None,
                "all_pnl": stats.get("all_pnl"),
                "all_vol": stats.get("all_vol"),
                "account_score": stats.get("account_score"),
                "hidden_master_score": stats.get("hidden_master_score"),
                "score_confidence": stats.get("score_confidence"),
                "score_generated_at": stats.get("score_generated_at"),
                "score_error": stats.get("score_error") or "",
                "roi_positive": bool(roi_known and all_roi > 0),
                "stats_source": stats.get("source") or "unknown",
            }
            side = side_map.setdefault(
                side_key,
                {
                    "outcome": outcome,
                    "outcome_index": outcome_index,
                    "holders": [],
                    "holder_count": 0,
                    "positive_count": 0,
                    "negative_count": 0,
                    "unknown_count": 0,
                    "is_winner": False,
                },
            )
            side["holders"].append(holder_row)
            side["holder_count"] += 1
            if not roi_known:
                side["unknown_count"] += 1
            elif all_roi > 0:
                side["positive_count"] += 1
            else:
                side["negative_count"] += 1

    sides = list(side_map.values())
    if sides:
        best_positive = max(side["positive_count"] for side in sides)
        best_count = sum(1 for side in sides if side["positive_count"] == best_positive)
        for side in sides:
            side["is_winner"] = (
                side["positive_count"] == best_positive
                and best_positive > 0
                and best_count == 1
            )
    result["sides"] = sides
    if not sides:
        result["status"] = "empty"
        result["msg"] = "未查询到顶级持仓者"
    return result


def _analysis_event_key(event_id: str = "", slug: str = "") -> str:
    event_id = str(event_id or "").strip()
    slug = str(slug or "").strip()
    return f"id:{event_id}" if event_id else f"slug:{slug}"


def _task_snapshot(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "status": task.get("status"),
        "event_id": task.get("event_id") or "",
        "slug": task.get("slug") or "",
        "event_title": task.get("event_title") or "",
        "current_market": task.get("current_market") or "",
        "total_markets": int(task.get("total_markets") or 0),
        "done_markets": int(task.get("done_markets") or 0),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
        "result": task.get("result"),
        "error_msg": task.get("error_msg"),
    }


def _trim_analysis_tasks() -> None:
    if len(_analysis_tasks) <= MAX_ANALYSIS_TASKS:
        return
    ordered = sorted(
        _analysis_tasks.values(),
        key=lambda task: str(task.get("started_at") or ""),
    )
    for task in ordered[: max(0, len(_analysis_tasks) - MAX_ANALYSIS_TASKS)]:
        if task.get("status") == "running":
            continue
        task_id = str(task.get("task_id") or "")
        event_key = str(task.get("event_key") or "")
        _analysis_tasks.pop(task_id, None)
        if event_key and _analysis_event_tasks.get(event_key) == task_id:
            _analysis_event_tasks.pop(event_key, None)


def _update_analysis_task(task_id: str, **updates: Any) -> None:
    with _analysis_tasks_lock:
        task = _analysis_tasks.get(task_id)
        if not task:
            return
        task.update(updates)


def _build_top_holder_analysis_result(
    task_id: str,
    event_id: str,
    slug: str,
    min_volume: float,
    holder_limit: int,
) -> Dict[str, Any]:
    db = Database()
    event = db.get_market_event(event_id=event_id, slug=slug)
    if not event:
        raise ValueError("事件不存在")

    normalized = _normalize_event_item(event)
    _update_analysis_task(
        task_id,
        event_title=normalized.get("title") or "",
        event_id=event.get("event_id") or event_id,
        slug=normalized.get("slug") or slug,
    )
    volume = _to_float(event.get("volume"))
    if volume < min_volume:
        return {
            "status": "skipped",
            "msg": f"交易量 {volume:,.0f} USDC 低于分析阈值 {min_volume:,.0f} USDC，已忽略",
            "event": normalized,
            "min_volume": min_volume,
            "holder_limit": holder_limit,
            "min_holder_amount": MIN_HOLDER_AMOUNT,
            "analyzed_at": _to_cn_text(datetime.now(timezone.utc)),
            "markets": [],
        }

    raw = event.get("raw_data") if isinstance(event.get("raw_data"), dict) else {}
    markets = _extract_markets(raw)
    fetch_error = ""
    if not markets and normalized.get("slug"):
        try:
            raw = _gamma_get_event_by_slug(normalized["slug"])
            markets = _extract_markets(raw)
            if raw:
                db.update_market_event_raw_data(str(event.get("event_id") or ""), raw)
        except Exception as exc:
            fetch_error = f"补拉 Gamma 事件详情失败：{exc}"

    _update_analysis_task(task_id, total_markets=len(markets), done_markets=0)
    stats_cache: Dict[str, Dict[str, Any]] = {}
    market_results = []
    for index, market in enumerate(markets, start=1):
        market_title = str(
            market.get("question")
            or market.get("title")
            or market.get("groupItemTitle")
            or "-"
        ).strip()
        _update_analysis_task(task_id, current_market=market_title, done_markets=index - 1)
        try:
            market_results.append(
                _analyze_market_holders(
                    market=market,
                    holder_limit=holder_limit,
                    min_volume=min_volume,
                    db=db,
                    stats_cache=stats_cache,
                )
            )
        except Exception as exc:
            market_results.append(
                {
                    "condition_id": _market_condition_id(market),
                    "market_title": market_title,
                    "outcomes": _market_outcomes(market),
                    "token_ids": _market_clob_token_ids(market),
                    "volume": _to_float(market.get("volume")),
                    "status": "error",
                    "msg": str(exc),
                    "sides": [],
                }
            )
        _update_analysis_task(task_id, done_markets=index)

    status = "ok"
    msg = ""
    if not markets:
        status = "empty"
        msg = fetch_error or "事件详情中没有可分析的 markets"
    elif fetch_error:
        status = "warning"
        msg = fetch_error

    return {
        "status": status,
        "msg": msg,
        "event": normalized,
        "min_volume": min_volume,
        "holder_limit": holder_limit,
        "min_holder_amount": MIN_HOLDER_AMOUNT,
        "analyzed_at": _to_cn_text(datetime.now(timezone.utc)),
        "markets": market_results,
    }


def _run_top_holder_analysis_task(
    task_id: str,
    event_id: str,
    slug: str,
    min_volume: float,
    holder_limit: int,
) -> None:
    try:
        result = _build_top_holder_analysis_result(
            task_id=task_id,
            event_id=event_id,
            slug=slug,
            min_volume=min_volume,
            holder_limit=holder_limit,
        )
        final_status = "skipped" if result.get("status") == "skipped" else "done"
        _update_analysis_task(
            task_id,
            status=final_status,
            result=result,
            current_market="",
            finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as exc:
        traceback.print_exc()
        _update_analysis_task(
            task_id,
            status="error",
            error_msg=str(exc),
            current_market="",
            finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )


def _normalize_event_item(item: Dict[str, Any]) -> Dict[str, Any]:
    start_dt = _parse_dt(item.get("start_time"), default_tz=timezone.utc)
    end_dt = _parse_dt(item.get("end_time"), default_tz=timezone.utc)
    raw = item.get("raw_data") if isinstance(item.get("raw_data"), dict) else {}
    slug = str(item.get("slug") or "").strip()
    pm_url = str(raw.get("url") or raw.get("eventUrl") or raw.get("link") or "").strip()
    if not pm_url and slug:
        pm_url = f"https://polymarket.com/event/{slug}"

    return {
        "event_id": item.get("event_id") or "",
        "slug": slug,
        "title": item.get("title") or "-",
        "volume": _to_float(item.get("volume")),
        "volume_24hr": _to_float(item.get("volume_24hr")),
        "event_type": _event_type_text(item),
        "start_time": item.get("start_time") or "",
        "start_time_text": _to_cn_text(start_dt),
        "start_time_ts": int(start_dt.timestamp()) if start_dt else None,
        "end_time": item.get("end_time") or "",
        "end_time_text": _to_cn_text(end_dt),
        "status": item.get("status") or "",
        "is_ended": _event_is_ended(item),
        "event_state": _event_state(item),
        "pm_url": pm_url,
        "updated_at": item.get("updated_at") or "",
    }


@router.get("/market-management", tags=["market_management"])
async def market_management_page(request: Request):
    """市场管理页面。"""
    return templates.TemplateResponse(
        request=request,
        name="market_management.html",
        context={"active_page": "market_management"},
    )


@router.get("/api/market-management/events", tags=["market_management"])
async def market_management_events(
    start_after: str = Query(default=""),
    start_before: str = Query(default=""),
    keyword: str = Query(default=""),
    event_type: str = Query(default=""),
    event_status: str = Query(default="not_started"),
    volume_min: str = Query(default=""),
    volume_max: str = Query(default=""),
    sort_by: str = Query(default="volume"),
    sort_dir: str = Query(default="desc"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """按开始时间范围查询已保存的 Polymarket 事件。"""
    try:
        now_cn = datetime.now(CN_TZ)
        default_after = now_cn - timedelta(hours=24)
        default_before = now_cn + timedelta(hours=24)
        after_dt = _parse_dt(start_after) or default_after
        before_dt = _parse_dt(start_before) or default_before

        db = Database()
        data = db.list_market_events(
            keyword=keyword.strip(),
            event_type=event_type.strip(),
            limit=5000,
            offset=0,
        )

        filtered = []
        after_utc = after_dt.astimezone(timezone.utc)
        before_utc = before_dt.astimezone(timezone.utc)
        now_utc = datetime.now(timezone.utc)
        event_status = (event_status or "").strip()
        volume_min_value = _parse_float_filter(volume_min)
        volume_max_value = _parse_float_filter(volume_max)
        for item in data.get("items", []):
            start_dt = _parse_dt(item.get("start_time"), default_tz=timezone.utc)
            if not start_dt:
                continue
            start_utc = start_dt.astimezone(timezone.utc)
            if start_utc < after_utc or start_utc > before_utc:
                continue
            if event_status and _event_state(item, now=now_utc) != event_status:
                continue
            volume = _to_float(item.get("volume"))
            if volume_min_value is not None and volume < volume_min_value:
                continue
            if volume_max_value is not None and volume > volume_max_value:
                continue
            filtered.append(item)

        sort_by = (sort_by or "start_time").strip()
        sort_dir = (sort_dir or "asc").strip().lower()
        reverse = sort_dir == "desc"
        if sort_by == "volume":
            filtered.sort(key=lambda row: _to_float(row.get("volume")), reverse=reverse)
        else:
            filtered.sort(
                key=lambda row: (
                    _parse_dt(row.get("start_time"), default_tz=timezone.utc)
                    or datetime.max.replace(tzinfo=timezone.utc)
                ),
                reverse=reverse,
            )
        page_items = filtered[offset:offset + limit]
        return {
            "code": 0,
            "data": {
                "items": [_normalize_event_item(item) for item in page_items],
                "total": len(filtered),
                "offset": offset,
                "limit": limit,
                "default_start_after": _to_input_value(default_after),
                "default_start_before": _to_input_value(default_before),
                "configured_tag_slugs": POLYMARKET_MARKET_EVENT_TAG_SLUGS,
            },
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})


@router.post("/api/market-management/import-url", tags=["market_management"])
async def market_management_import_url(payload: Dict[str, Any] = Body(...)):
    """按 Polymarket URL 或 slug 查询事件；本地不存在则从 Gamma 拉取并保存。"""
    try:
        raw_value = str(payload.get("url") or payload.get("slug") or "").strip()
        slug = _extract_slug_from_url_or_text(raw_value)
        if not slug:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "请输入有效的 Polymarket 事件 URL 或 slug"})

        event, source = _save_market_event_from_gamma_slug(slug)
        return {
            "code": 0,
            "msg": "本地已存在" if source == "local" else "已从 Polymarket 查询并保存",
            "data": {
                "source": source,
                "event": _normalize_event_item(event),
            },
        }
    except requests.HTTPError as exc:
        status = getattr(exc.response, "status_code", 500) or 500
        if status == 404:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "Polymarket 未找到这个事件"})
        traceback.print_exc()
        return JSONResponse(status_code=502, content={"code": 1, "msg": f"查询 Polymarket 失败：{exc}"})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"code": 1, "msg": str(exc)})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})


@router.post("/api/market-management/top-holder-analysis", tags=["market_management"])
async def market_management_top_holder_analysis(
    event_id: str = Query(default=""),
    slug: str = Query(default=""),
    min_volume: float = Query(default=10000, ge=0),
    holder_limit: int = Query(default=20, ge=1, le=20),
):
    """提交顶级持仓者后台分析任务。"""
    try:
        event_id = str(event_id or "").strip()
        slug = str(slug or "").strip()
        if not event_id and not slug:
            return JSONResponse(status_code=400, content={"code": 1, "msg": "缺少 event_id 或 slug"})

        db = Database()
        event = db.get_market_event(event_id=event_id, slug=slug)
        if not event:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "事件不存在"})
        normalized = _normalize_event_item(event)
        event_id = str(event.get("event_id") or event_id or "").strip()
        slug = str(normalized.get("slug") or slug or "").strip()
        event_key = _analysis_event_key(event_id=event_id, slug=slug)

        with _analysis_tasks_lock:
            existing_id = _analysis_event_tasks.get(event_key)
            existing = _analysis_tasks.get(existing_id or "")
            if existing and existing.get("status") in {"running", "done", "skipped"}:
                return {
                    "code": 0,
                    "msg": "顶级持仓者分析任务已存在",
                    "data": _task_snapshot(existing),
                }

            task_id = uuid.uuid4().hex[:12]
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            task = {
                "task_id": task_id,
                "event_key": event_key,
                "status": "running",
                "event_id": event_id,
                "slug": slug,
                "event_title": normalized.get("title") or "",
                "current_market": "",
                "total_markets": 0,
                "done_markets": 0,
                "started_at": now_str,
                "finished_at": None,
                "result": None,
                "error_msg": None,
            }
            _analysis_tasks[task_id] = task
            _analysis_event_tasks[event_key] = task_id
            _trim_analysis_tasks()
            snapshot = _task_snapshot(task)

        thread = threading.Thread(
            target=_run_top_holder_analysis_task,
            args=(task_id, event_id, slug, min_volume, holder_limit),
            daemon=True,
        )
        thread.start()

        return {
            "code": 0,
            "msg": "顶级持仓者分析任务已提交",
            "data": snapshot,
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})


@router.get("/api/market-management/top-holder-analysis-status", tags=["market_management"])
async def market_management_top_holder_analysis_status(
    task_id: str = Query(default=""),
):
    """查询顶级持仓者后台分析任务状态。"""
    task_id = str(task_id or "").strip()
    if not task_id:
        return JSONResponse(status_code=400, content={"code": 1, "msg": "缺少 task_id"})
    with _analysis_tasks_lock:
        task = _analysis_tasks.get(task_id)
        if not task:
            return JSONResponse(status_code=404, content={"code": 1, "msg": "任务不存在或已过期"})
        return {"code": 0, "data": _task_snapshot(task)}


@router.get("/api/market-management/top-holder-analysis", tags=["market_management"])
async def market_management_top_holder_analysis_legacy(
    event_id: str = Query(default=""),
    slug: str = Query(default=""),
    min_volume: float = Query(default=10000, ge=0),
    holder_limit: int = Query(default=20, ge=1, le=20),
):
    """兼容旧调用：同步返回分析结果。新前端使用 POST + 轮询。"""
    try:
        data = _build_top_holder_analysis_result(
            task_id="",
            event_id=event_id,
            slug=slug,
            min_volume=min_volume,
            holder_limit=holder_limit,
        )
        return {"code": 0, "data": data}
    except ValueError as exc:
        return JSONResponse(status_code=404, content={"code": 1, "msg": str(exc)})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})
