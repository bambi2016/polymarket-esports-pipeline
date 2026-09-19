"""排行榜用户盈亏曲线同步任务。

每 5 天从 Polymarket 月榜（按 VOL 排序）分页拉取前 10000 个用户，
随后批量更新这些用户的盈亏曲线（user-pnl 曲线 + profile 画像指标）。

执行链路：
    fetch_leaderboard_entries()  分页拉榜（offset 0 → 10000，步长 50）
    → 解析每项全部ROI（优先接口 roi 字段，否则 pnl/volume 计算）
    → 全部ROI < 3% 的用户直接忽略（不新增到数据库）
    → 去重保序
    → run_update(wallets=...)    复用盈亏曲线刷新服务（10 线程并发）
"""

import time
from typing import Any, Dict, List, Optional

import requests

from src.utils.database import Database
from src.utils.external_apis import LEADERBOARD_API
from webapp.services.user_pnl_curves import run_update

LEADERBOARD_PAGE_SIZE = 50
LEADERBOARD_MAX_OFFSET = 10000
LEADERBOARD_TIMEOUT = (5.0, 10.0)
PAGE_SLEEP_SECONDS = 0.15  # 分页间隔，避免请求过频

# 全部ROI 过滤阈值：小于 3%（0.03）的用户直接忽略，不更新、不新增到数据库。
MIN_ALL_ROI = 0.03


def _extract_roi(item: Dict[str, Any]) -> Optional[float]:
    """从排行榜条目解析全部ROI。

    优先使用接口返回的 roi 字段（Polymarket 接口惯例为小数值，0.03 = 3%）；
    缺失时按 总盈亏(pnl)/交易量(volume) 计算。
    无法解析或交易量为 0 时返回 None。
    """
    roi = item.get("roi")
    if roi is not None:
        try:
            return float(roi)
        except (TypeError, ValueError):
            pass
    pnl = item.get("pnl") or item.get("netProfit") or item.get("usdcPnl") or 0
    volume = item.get("volume") or item.get("usdcVolume") or 0
    try:
        pnl_f = float(pnl)
        volume_f = float(volume)
    except (TypeError, ValueError):
        return None
    if volume_f == 0:
        return None
    return pnl_f / volume_f


def _wallet_of(item: Dict[str, Any]) -> str:
    wallet = (
        item.get("proxyAddress")
        or item.get("address")
        or item.get("wallet")
        or ""
    )
    return str(wallet or "").strip().lower()


def fetch_leaderboard_entries(
    max_offset: int = LEADERBOARD_MAX_OFFSET,
    page_size: int = LEADERBOARD_PAGE_SIZE,
) -> Dict[str, Any]:
    """分页拉取月榜（VOL）前 max_offset 个用户。

    返回 {"ok": bool, "entries": [{"wallet": str, "roi": float|None}, ...],
          "pages": int, "error": str|None}。
    """
    entries: List[Dict[str, Any]] = []
    pages = 0
    offset = 0
    while offset <= max_offset:
        try:
            resp = requests.get(
                LEADERBOARD_API,
                params={
                    "timePeriod": "month",
                    "orderBy": "VOL",
                    "limit": page_size,
                    "offset": offset,
                    "category": "overall",
                },
                timeout=LEADERBOARD_TIMEOUT,
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "entries": entries,
                "pages": pages,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if isinstance(data, dict):
            items = (
                data.get("data")
                or data.get("leaderboard")
                or data.get("results")
                or []
            )
        elif isinstance(data, list):
            items = data
        else:
            items = []
        if not items:
            break
        for item in items:
            if not isinstance(item, dict):
                continue
            wallet = _wallet_of(item)
            if wallet:
                entries.append({"wallet": wallet, "roi": _extract_roi(item)})
        pages += 1
        offset += page_size
        if len(items) < page_size:
            break
        time.sleep(PAGE_SLEEP_SECONDS)
    return {"ok": True, "entries": entries, "pages": pages, "error": None}


def filter_by_roi(entries: List[Dict[str, Any]], min_roi: float = MIN_ALL_ROI) -> Dict[str, Any]:
    """按全部ROI 过滤：< min_roi 的直接忽略。

    安全兜底：如果所有条目都无法解析 ROI（接口字段不匹配），说明过滤规则
    不可用，此时保留全部用户并标记 roi_parse_warning，避免误杀。
    """
    parsed = [e for e in entries if e.get("roi") is not None]
    if entries and not parsed:
        return {
            "kept": list(entries),
            "skipped": [],
            "roi_parse_warning": True,
        }
    kept: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for entry in entries:
        roi = entry.get("roi")
        if roi is None or roi < min_roi:
            skipped.append(entry)
        else:
            kept.append(entry)
    return {"kept": kept, "skipped": skipped, "roi_parse_warning": False}


def sync_leaderboard_pnl(
    max_offset: int = LEADERBOARD_MAX_OFFSET,
    page_size: int = LEADERBOARD_PAGE_SIZE,
) -> Dict[str, Any]:
    """任务主入口：拉榜 → ROI 过滤 → 去重 → 批量更新盈亏曲线。"""
    started_at = time.time()
    fetched = fetch_leaderboard_entries(
        max_offset=max_offset, page_size=page_size
    )
    if not fetched["ok"]:
        return {
            "status": "error",
            "message": f"拉取排行榜失败: {fetched['error']}",
            "fetched_users": len(fetched["entries"]),
            "pages": fetched["pages"],
            "updated_users": 0,
            "elapsed_seconds": round(time.time() - started_at, 2),
        }
    filtered = filter_by_roi(fetched["entries"])
    wallets = list(
        dict.fromkeys(e["wallet"] for e in filtered["kept"])
    )  # 去重保序
    skipped = list(
        dict.fromkeys(e["wallet"] for e in filtered["skipped"])
    )
    db = Database()
    state = run_update(wallets=wallets, db=db)
    busy = bool(state.get("running"))
    return {
        "status": "success",
        "message": (
            f"拉取 {len(wallets)} 位排行榜用户（全部ROI≥{MIN_ALL_ROI:.0%}）"
            f"并触发盈亏曲线更新，忽略 {len(skipped)} 位（ROI<{MIN_ALL_ROI:.0%}）"
            + ("；接口 ROI 字段无法解析，已保留全部" if filtered["roi_parse_warning"] else "")
            + ("（已有刷新任务在运行，本次沿用该任务）" if busy else "")
        ),
        "fetched_users": len(wallets) + len(skipped),
        "pages": fetched["pages"],
        "updated_users": len(wallets),
        "skipped_users": len(skipped),
        "roi_parse_warning": filtered["roi_parse_warning"],
        "refresh_ok": state.get("ok", 0),
        "refresh_fail": state.get("fail", 0),
        "busy": busy,
        "elapsed_seconds": round(time.time() - started_at, 2),
    }
