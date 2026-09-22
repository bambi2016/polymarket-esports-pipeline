"""盈亏曲线页服务：批量更新缓存 + 24 小时过期判断 + 后台刷新防重入。"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from src.utils.database import Database
from webapp.services.account_pnl import fetch_account_pnl
from scripts.collect_leaderboard import fetch_profile_stats

REFRESH_TTL_SECONDS = 24 * 60 * 60
REQUESTS_TIMEOUT = 20

# 全部ROI 入库阈值：all_roi < MIN_ALL_ROI 的用户不写入盈亏曲线缓存（不新增到数据库）。
MIN_ALL_ROI = 0.02

_refresh_lock = threading.Lock()
_refresh_state = {
    "running": False,
    "started_at": "",
    "last_finished_at": "",
    "total": 0,
    "ok": 0,
    "fail": 0,
}


def is_refreshing() -> bool:
    return bool(_refresh_state["running"])


def get_refresh_state() -> Dict[str, Any]:
    return dict(_refresh_state)


def parse_fetched_at(value: Any) -> Optional[datetime]:
    """解析缓存里的上次更新时间（ISO 字符串），无法解析返回 None。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def is_stale(value: Any, now: Optional[datetime] = None) -> bool:
    """判断缓存是否过期：无时间或距上次更新超过 24 小时。"""
    parsed = parse_fetched_at(value)
    if parsed is None:
        return True
    now = now or datetime.now()
    return (now - parsed) > timedelta(seconds=REFRESH_TTL_SECONDS)


def _latest_profile_metrics(db: Database, wallet: str):
    conn = db._get_conn()
    try:
        row = conn.execute(
            """SELECT profile_total_pnl, profile_total_volume
               FROM leaderboard_trackers
               WHERE proxy_wallet = ?
               ORDER BY data_date DESC LIMIT 1""",
            (wallet,),
        ).fetchone()
        if not row:
            return None, None
        return row["profile_total_pnl"], row["profile_total_volume"]
    finally:
        conn.close()


def _f(value, default: float = 0.0) -> float:
    """安全转 float。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def update_user_pnl_curves(db: Database, wallet: str, user_name: str = "") -> dict:
    """更新单个用户的盈亏曲线缓存，返回状态信息。"""
    wallet = str(wallet or "").strip().lower()
    if not wallet:
        return {"wallet": wallet, "ok": False, "reason": "empty wallet"}

    # 1) 盈亏曲线（interval=all, fidelity=1d）
    _t_pnl0 = time.time()
    points = []
    try:
        fetched = fetch_account_pnl(wallet, interval="all", fidelity="1d", timeout=REQUESTS_TIMEOUT)
        points = [{"t": p.t, "p": p.p} for p in fetched]
    except Exception as exc:
        return {"wallet": wallet, "ok": False, "reason": f"pnl fetch failed: {exc}"}
    _t_pnl1 = time.time()

    # 2) 用户统计 + 头像（polynode-trader 接口，按钱包地址，抓不到不阻塞）
    user_name = (user_name or "").strip().lstrip("@")
    _t_prof0 = time.time()
    profile = {}
    if wallet:
        try:
            profile = fetch_profile_stats(wallet) or {}
        except Exception:
            profile = {}
    _t_prof1 = time.time()
    # 接口返回的 name 优先作为 user_name 回填（排行榜用户可借此补全用户名）
    if profile.get("user_name"):
        user_name = profile["user_name"]
    avatar_url = str(profile.get("avatar_url") or "").strip()
    pos_value = _f(profile.get("position_value"))
    prof_pnl = _f(profile.get("total_pnl"))
    prof_volume = _f(profile.get("total_volume"))
    prof_max_win = _f(profile.get("max_win"))
    prof_pred = int(_f(profile.get("total_predictions")) or 0)

    # 3) 全部ROI = 总盈亏/交易量：优先用户页实时值，fallback leaderboard_trackers
    all_roi = None
    if prof_volume > 0:
        all_roi = prof_pnl / prof_volume
    else:
        try:
            pnl = float(_latest_profile_metrics(db, wallet)[0] or 0)
            volume = float(_latest_profile_metrics(db, wallet)[1] or 0)
            if volume > 0:
                all_roi = pnl / volume
        except (TypeError, ValueError):
            all_roi = None

    # 4.1) [临时性能日志] 打印各环节耗时，定位任务期间服务卡顿的瓶颈（核对后可移除）。
    print(
        f"[pnl-perf] wallet={wallet} name={user_name} "
        f"pnl_fetch={_t_pnl1 - _t_pnl0:.2f}s "
        f"profile_fetch={_t_prof1 - _t_prof0:.2f}s "
        f"html_len={profile.get('_html_len', 0)}"
    )

    # 4) [临时调试日志] 插入数据库前打印用户 id（核对后可移除）。
    if all_roi is not None and all_roi >= MIN_ALL_ROI:
        print(
            f"[pnl-debug] 入库: wallet={wallet} all_roi={all_roi:.4f} "
            f"total_pnl={prof_pnl} total_volume={prof_volume}"
        )
        ok = db.upsert_user_pnl_cache({
            "proxy_wallet": wallet,
            "user_name": user_name,
            "avatar_url": avatar_url,
            "all_roi": all_roi,
            "position_value": pos_value,
            "total_pnl": prof_pnl,
            "total_volume": prof_volume,
            "max_win": prof_max_win,
            "total_predictions": prof_pred,
            "points": points,
            "fetched_at": datetime.now().isoformat(),
        })
    else:
        # 全部ROI < 3%（或无法计算）→ 直接忽略，不新增到数据库。
        print(
            f"[pnl-debug] 忽略入库: wallet={wallet} all_roi={all_roi} "
            f"(<{MIN_ALL_ROI:.0%}) total_pnl={prof_pnl} total_volume={prof_volume}"
        )
        ok = False
    return {
        "wallet": wallet,
        "user_name": user_name,
        "ok": ok,
        "points": len(points),
        "latest_pnl": float(points[-1]["p"] or 0) if points else 0.0,
        "all_roi": all_roi,
        "skipped": ok is False,
        # 附带 profile 主页指标，供「热门跟单账号追踪」刷新流程组装 leaderboard entry，
        # 直接复用本次请求结果，避免重复调用 polynode-trader 接口。
        "profile": {
            "position_value": pos_value,
            "total_pnl": prof_pnl,
            "total_volume": prof_volume,
            "max_win": prof_max_win,
            "total_predictions": prof_pred,
            "profile_views": _f(profile.get("profile_views")),
            "avatar_url": avatar_url,
            "user_name": user_name,
        },
    }


WORKERS = 10


def _do_update(db: Database, accounts: List[Dict[str, str]], workers: Optional[int] = None) -> None:
    """执行批量更新主体（同步，线程池并发抓取，负责统计与状态落盘）。"""
    ok_count = 0
    fail_count = 0
    skip_count = 0
    started = time.time()
    total = len(accounts)
    done = 0
    with ThreadPoolExecutor(max_workers=workers or WORKERS) as pool:
        futures = {
            pool.submit(
                update_user_pnl_curves, db, account["wallet"], account.get("user_name") or ""
            ): account for account in accounts
        }
        for future in as_completed(futures):
            account = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {"wallet": account["wallet"], "ok": False, "reason": str(exc)}
            with _refresh_lock:
                if result["ok"]:
                    ok_count += 1
                elif result.get("skipped"):
                    skip_count += 1
                else:
                    fail_count += 1
                done += 1
                cur_total = _refresh_state["total"]
            tag = "OK" if result["ok"] else ("SKIP" if result.get("skipped") else "FAIL")
            print(f"[{done}/{total}] {tag} {result['wallet']} reason={result.get('reason', '')}")
            # 每个用户处理完让出 GIL，避免任务线程持续抢占导致事件循环（页面接口）饿死
            time.sleep(0.02)
    with _refresh_lock:
        _refresh_state.update({
            "running": False,
            "last_finished_at": datetime.now().isoformat(),
            "total": total,
            "ok": ok_count,
            "fail": fail_count,
            "skip": skip_count,
        })
    print(f"完成：更新 {ok_count} 个钱包，跳过 {skip_count} 个（ROI<3%），失败 {fail_count} 个，耗时 {time.time() - started:.1f}s")


def _resolve_accounts(
    db: Database,
    limit: int = 0,
    only_wallet: str = "",
    wallets: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """解析待更新用户列表。

    - wallets（多钱包列表）优先：按列表顺序补全关注/跟单表中的名字；
    - 其次 only_wallet（单钱包，向后兼容）；
    - 都没有则返回全部（可按 limit 截断）。
    """
    if wallets is not None:
        target = [w.strip().lower() for w in wallets if w and w.strip()]
        if not target:
            return []
        by_wallet = {a["wallet"]: a for a in db.list_pnl_curve_accounts()}
        return [by_wallet.get(w) or {"wallet": w, "user_name": ""} for w in target]
    if only_wallet:
        wallet = only_wallet.strip().lower()
        for account in db.list_pnl_curve_accounts():
            if account["wallet"] == wallet:
                return [account]
        return [{"wallet": wallet, "user_name": ""}]
    accounts = db.list_pnl_curve_accounts()
    if limit and limit > 0:
        accounts = accounts[:limit]
    return accounts


def run_update(
    limit: int = 0,
    only_wallet: str = "",
    wallets: Optional[List[str]] = None,
    db: Optional[Database] = None,
    workers: Optional[int] = None,
) -> dict:
    """同步批量更新（脚本/手动调用）。已有任务在跑时直接返回当前状态。

    workers：线程并发数，默认 WORKERS；后台定时任务可传低并发，
    避免持续占满本机代理通道而拖慢页面上的其他外部请求。
    """
    db = db or Database()
    accounts = _resolve_accounts(db, limit=limit, only_wallet=only_wallet, wallets=wallets)
    with _refresh_lock:
        if _refresh_state["running"]:
            return dict(_refresh_state)
        _refresh_state.update({
            "running": True,
            "started_at": datetime.now().isoformat(),
            "total": len(accounts), "ok": 0, "fail": 0,
        })
    try:
        _do_update(db, accounts, workers=workers)
    finally:
        with _refresh_lock:
            _refresh_state["running"] = False
    return dict(_refresh_state)


def trigger_refresh(
    limit: int = 0,
    only_wallet: str = "",
    wallets: Optional[List[str]] = None,
    db: Optional[Database] = None,
) -> bool:
    """后台线程触发批量刷新；已有任务在跑时返回 False。wallets 指定只刷新这些钱包。"""
    db = db or Database()
    accounts = _resolve_accounts(db, limit=limit, only_wallet=only_wallet, wallets=wallets)
    with _refresh_lock:
        if _refresh_state["running"]:
            return False
        _refresh_state.update({
            "running": True,
            "started_at": datetime.now().isoformat(),
            "total": len(accounts), "ok": 0, "fail": 0,
        })
    threading.Thread(
        target=_do_update,
        kwargs={"db": db, "accounts": accounts},
        daemon=True,
    ).start()
    return True


def stale_count(db: Database) -> int:
    """统计缓存中过期（含从未更新）的钱包数。"""
    rows = db._get_conn().execute(
        "SELECT proxy_wallet, fetched_at FROM user_pnl_cache"
    ).fetchall()
    if not rows:
        # 从未有缓存：是否过期取决于用户集合是否有数据
        return len(db.list_pnl_curve_accounts())
    return sum(1 for row in rows if is_stale(row["fetched_at"]))
