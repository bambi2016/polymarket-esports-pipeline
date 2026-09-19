"""排行榜用户盈亏曲线同步任务。

每 5 天从 Polymarket 月榜（按 VOL 排序）分页拉取前 10000 个用户，
随后批量更新这些用户的盈亏曲线（user-pnl 曲线 + profile 画像指标）。

入库规则（在 webapp/services/user_pnl_curves.py 的 update_user_pnl_curves 中
统一执行）：全部ROI < 3% 的用户直接忽略，不写入盈亏曲线缓存。
本任务只负责：拉榜 → 去重 → 触发批量更新。
"""

import time
from typing import Any, Dict, List

import requests

from src.utils.database import Database
from src.utils.external_apis import LEADERBOARD_API
from webapp.services.user_pnl_curves import run_update

LEADERBOARD_PAGE_SIZE = 50
LEADERBOARD_MAX_OFFSET = 10000
LEADERBOARD_TIMEOUT = (5.0, 10.0)
PAGE_SLEEP_SECONDS = 0.15  # 分页间隔，避免请求过频


def fetch_leaderboard_wallets(
    max_offset: int = LEADERBOARD_MAX_OFFSET,
    page_size: int = LEADERBOARD_PAGE_SIZE,
) -> Dict[str, Any]:
    """分页拉取月榜（VOL）前 max_offset 个用户的钱包。

    返回 {"ok": bool, "wallets": [...], "pages": int, "error": str|None}。
    """
    wallets: List[str] = []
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
                "wallets": wallets,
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
            wallet = (
                item.get("proxyAddress")
                or item.get("address")
                or item.get("wallet")
                or ""
            )
            wallet = str(wallet or "").strip().lower()
            if wallet:
                wallets.append(wallet)
        pages += 1
        offset += page_size
        if len(items) < page_size:
            break
        time.sleep(PAGE_SLEEP_SECONDS)
    return {"ok": True, "wallets": wallets, "pages": pages, "error": None}


def sync_leaderboard_pnl(
    max_offset: int = LEADERBOARD_MAX_OFFSET,
    page_size: int = LEADERBOARD_PAGE_SIZE,
) -> Dict[str, Any]:
    """任务主入口：拉榜 → 去重 → 批量更新盈亏曲线。

    ROI 过滤在 update_user_pnl_curves 入库前统一执行（<3% 不写入缓存）。
    """
    started_at = time.time()
    fetched = fetch_leaderboard_wallets(
        max_offset=max_offset, page_size=page_size
    )
    if not fetched["ok"]:
        return {
            "status": "error",
            "message": f"拉取排行榜失败: {fetched['error']}",
            "fetched_users": len(fetched["wallets"]),
            "pages": fetched["pages"],
            "updated_users": 0,
            "elapsed_seconds": round(time.time() - started_at, 2),
        }
    wallets = list(dict.fromkeys(fetched["wallets"]))  # 去重保序
    db = Database()
    state = run_update(wallets=wallets, db=db)
    busy = bool(state.get("running"))
    return {
        "status": "success",
        "message": (
            f"拉取 {len(wallets)} 位排行榜用户并触发盈亏曲线更新"
            + "（全部ROI<3% 的用户将在入库前被忽略）"
            + ("（已有刷新任务在运行，本次沿用该任务）" if busy else "")
        ),
        "fetched_users": len(wallets),
        "pages": fetched["pages"],
        "updated_users": state.get("total", 0),
        "refresh_ok": state.get("ok", 0),
        "refresh_fail": state.get("fail", 0),
        "busy": busy,
        "elapsed_seconds": round(time.time() - started_at, 2),
    }
