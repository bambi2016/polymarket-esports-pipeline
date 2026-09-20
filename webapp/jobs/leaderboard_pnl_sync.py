"""排行榜用户盈亏曲线同步任务。

每 5 天从 Polymarket 月榜（按 VOL 排序）分页拉取前 10000 个用户，
每成功拉取一页（50 人）后立即批量更新这些用户的盈亏曲线
（user-pnl 曲线 + profile 画像指标），边拉边更新，不等待全部拉完。

入库规则（在 webapp/services/user_pnl_curves.py 的 update_user_pnl_curves 中
统一执行）：全部ROI < 3% 的用户直接忽略，不写入盈亏曲线缓存。
"""

import time
from typing import Any, Dict, List

import requests

from src.utils.database import Database
from src.utils.external_apis import LEADERBOARD_API
from webapp.services.user_pnl_curves import run_update

LEADERBOARD_PAGE_SIZE = 50
LEADERBOARD_MAX_OFFSET = 1000
# leaderboard 月榜单页数据量大（50 条 × 多字段），且本机走代理，给足读超时。
LEADERBOARD_TIMEOUT = (10.0, 30.0)
LEADERBOARD_RETRIES = 2  # 单页失败重试次数（退避 1.5s / 3s）
PAGE_SLEEP_SECONDS = 0.15  # 分页间隔，避免请求过频
CONSECUTIVE_FAIL_LIMIT = 3  # 连续失败页数达到该值时停止任务
# 后台任务使用低并发更新（前台手动刷新生效持仓/盈亏曲线仍为 10 线程），
# 避免持续占满本机代理通道，拖慢页面上其他外部请求。
# 任务并发 worker 数：任务持续打 polymarket + 解析 HTML，并发过高会
# 占满代理通道 / 抢占 GIL，导致页面接口（含纯查库）卡死。取保守值。
LEADERBOARD_UPDATE_WORKERS = 2


class LeaderboardPageError(Exception):
    """单页拉取重试后仍失败。"""


def fetch_leaderboard_page(
    offset: int,
    page_size: int = LEADERBOARD_PAGE_SIZE,
) -> List[str]:
    """拉取单页排行榜用户钱包（自动重试）。

    返回该页钱包列表；空列表表示没有更多数据。
    重试后仍失败时抛 LeaderboardPageError。
    """
    last_error = ""
    for attempt in range(1 + LEADERBOARD_RETRIES):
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
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < LEADERBOARD_RETRIES:
                print(
                    f"[leaderboard-pnl-sync] 第 {offset // page_size + 1} 页"
                    f"（offset={offset}）失败（第 {attempt + 1} 次）: {last_error}，重试中..."
                )
                time.sleep(1.5 * (attempt + 1))
            continue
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
            return []  # 真空页 = 排行榜已到末尾
        wallets: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            # 注意：官方响应字段名为 proxyWallet（驼峰），其余命名做兼容。
            wallet = (
                item.get("proxyWallet")
                or item.get("proxyAddress")
                or item.get("address")
                or item.get("wallet")
                or ""
            )
            wallet = str(wallet or "").strip().lower()
            if wallet:
                wallets.append(wallet)
        if not wallets:
            # 有数据但解析不出钱包 → 响应结构可能变了，抛错带字段名诊断，
            # 避免被上层误判为"排行榜末尾"而静默结束。
            sample = items[0]
            keys = sorted(sample.keys()) if isinstance(sample, dict) else []
            raise LeaderboardPageError(
                f"响应含 {len(items)} 条记录但未解析出钱包字段（proxyWallet 等），"
                f"记录字段: {keys}"
            )
        return wallets
    raise LeaderboardPageError(last_error or "unknown error")


def sync_leaderboard_pnl(
    max_offset: int = LEADERBOARD_MAX_OFFSET,
    page_size: int = LEADERBOARD_PAGE_SIZE,
) -> Dict[str, Any]:
    """任务主入口：逐页拉榜，每页成功后立即更新该页用户的盈亏曲线。

    单页失败跳过继续（重试已在单页内完成）；连续失败 CONSECUTIVE_FAIL_LIMIT 页
    则停止任务返回错误，避免空转。ROI 过滤在 update_user_pnl_curves 入库前执行。
    """
    started_at = time.time()
    db = Database()
    seen: set = set()
    pages_ok = 0
    pages_fail = 0
    consecutive_fail = 0
    offset = 0
    while offset <= max_offset:
        try:
            wallets = fetch_leaderboard_page(offset, page_size=page_size)
        except LeaderboardPageError as exc:
            pages_fail += 1
            consecutive_fail += 1
            print(
                f"[leaderboard-pnl-sync] 第 {offset // page_size + 1} 页"
                f"（offset={offset}）重试后仍失败，跳过: {exc}"
            )
            if consecutive_fail >= CONSECUTIVE_FAIL_LIMIT:
                return {
                    "status": "error",
                    "message": (
                        f"连续 {consecutive_fail} 页拉取失败，任务已停止: {exc}"
                    ),
                    "fetched_users": len(seen),
                    "pages": pages_ok,
                    "failed_pages": pages_fail,
                    "updated_users": len(seen),
                    "elapsed_seconds": round(time.time() - started_at, 2),
                }
            offset += page_size
            continue
        consecutive_fail = 0
        if not wallets:
            break  # 空页 = 排行榜已到末尾
        # 该页内去重 + 与已处理用户去重
        new_wallets = [w for w in dict.fromkeys(wallets) if w not in seen]
        seen.update(new_wallets)
        pages_ok += 1
        if new_wallets:
            print(
                f"[leaderboard-pnl-sync] 第 {offset // page_size + 1} 页"
                f"（offset={offset}）获取 {len(new_wallets)} 位用户，立即更新..."
            )
            run_update(wallets=new_wallets, db=db, workers=LEADERBOARD_UPDATE_WORKERS)
        offset += page_size
        time.sleep(PAGE_SLEEP_SECONDS)
    elapsed = round(time.time() - started_at, 2)
    return {
        "status": "success",
        "message": (
            f"逐页拉取并更新完成：{len(seen)} 位排行榜用户触发盈亏曲线更新"
            + f"，成功页 {pages_ok}，失败页 {pages_fail}"
            + "（全部ROI<3% 的用户已在入库前被忽略）"
        ),
        "fetched_users": len(seen),
        "pages": pages_ok,
        "failed_pages": pages_fail,
        "updated_users": len(seen),
        "elapsed_seconds": elapsed,
    }
