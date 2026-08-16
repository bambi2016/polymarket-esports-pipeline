"""Polymarket 排行榜/跟单账号数据采集

逻辑：
1. 分别查 weekly 和 monthly 排行榜，各取前 200 人（分页 10 页，每页 20）
2. 计算每个用户的 PNL/VOL 比率（盈亏/交易量），排除比率 < 3% 的用户
3. 取 weekly 和 monthly 的并集
4. 对每个符合条件的用户查全部时间（all）排行
5. 全量结果中再次排除比率 < 3% 的用户
6. 存入数据库，若一天执行多次则先删除当天数据再写入
"""

import sys
import os
import time
from datetime import datetime, date
from typing import List, Dict, Optional, Set

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests
from src.utils.database import Database


API_BASE = "https://data-api.polymarket.com/v1/leaderboard"
GAMMA_API = "https://gamma-api.polymarket.com"
REQUESTS_TIMEOUT = 30
TOP_N = 200
PAGE_SIZE = 20
MIN_RATIO = 0.03  # 3% 最小盈亏/交易量比率
MIN_total_RATIO = 0.01  # 3% 最小盈亏/交易量比率


def _fetch_page(
    time_period: str,
    order_by: str = "VOL",
    offset: int = 0,
    user_name: Optional[str] = None,
) -> List[Dict]:
    """获取单页排行榜数据"""
    params = {
        "timePeriod": time_period,
        "orderBy": order_by,
        "limit": PAGE_SIZE,
        "offset": offset,
        "category": "overall",
    }
    if user_name:
        params["userName"] = user_name
    try:
        resp = requests.get(API_BASE, params=params, timeout=REQUESTS_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return data
        return []
    except Exception as e:
        print(f"  [ERROR] 请求失败 timePeriod={time_period} offset={offset}: {e}")
        return []


def _fetch_top_n(time_period: str, n: int = TOP_N) -> List[Dict]:
    """获取排行榜前 N 名（分页）"""
    all_items = []
    pages = (n + PAGE_SIZE - 1) // PAGE_SIZE
    for p in range(pages):
        offset = p * PAGE_SIZE
        print(f"  [分页] {time_period} 第 {p+1}/{pages} 页 offset={offset}")
        items = _fetch_page(time_period, "VOL", offset)
        if not items:
            break
        all_items.extend(items)
        if len(items) < PAGE_SIZE:
            break
    return all_items[:n]


def _calc_ratio(item: Dict) -> float:
    """计算 PNL/VOL 比率"""
    vol = float(item.get("vol", 0) or 0)
    pnl = float(item.get("pnl", 0) or 0)
    if vol <= 0:
        return 0.0
    return abs(pnl) / vol


def _filter_by_ratio(items: List[Dict], min_ratio: float = MIN_RATIO) -> List[Dict]:
    """排除比率低于阈值的用户"""
    result = []
    for item in items:
        ratio = _calc_ratio(item)
        if ratio >= min_ratio:
            item["_ratio"] = ratio
            result.append(item)
    print(f"  [筛选] 输入 {len(items)} 人，比率 >= {min_ratio*100:.0f}% 后剩 {len(result)} 人")
    return result


def _fetch_user_all(user_name: str) -> Optional[Dict]:
    """查询指定用户在全部时间的排行数据"""
    items = _fetch_page("all", "VOL", 0, user_name)
    if not items:
        return None
    # 精确匹配 userName
    for item in items:
        if item.get("userName", "") == user_name:
            return item
    return None


def _fetch_user_profile(proxy_wallet: str, retries: int = 2) -> Dict:
    """通过 Gamma API 获取用户个人资料（加入时间、浏览量等）

    返回: {join_time, profile_views}
    若获取失败则返回默认值。
    """
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                f"{GAMMA_API}/public-profile",
                params={"address": proxy_wallet},
                timeout=REQUESTS_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                join_time = data.get("joinedAt", "") or ""
                # Polymarket 的 profile API 可能返回 profileViews 字段
                profile_views = int(data.get("profileViews", 0) or 0)
                return {"join_time": join_time, "profile_views": profile_views}
            return {"join_time": "", "profile_views": 0}
        except Exception as e:
            if attempt < retries:
                time.sleep(1.0 * attempt)
                continue
            print(f"  [ERROR] 拉取个人资料失败 {proxy_wallet}: {e}")
            return {"join_time": "", "profile_views": 0}
    return {"join_time": "", "profile_views": 0}


POSITIONS_API = "https://data-api.polymarket.com/positions"
TRADED_API = "https://data-api.polymarket.com/traded"


def _fetch_traded_count(proxy_wallet: str, retries: int = 2) -> int:
    """通过 traded 接口获取用户总预测数

    响应示例: {"user":"0x...","traded":20265}
    """
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                TRADED_API,
                params={"user": proxy_wallet},
                timeout=REQUESTS_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                return int(data.get("traded", 0) or 0)
            return 0
        except Exception as e:
            if attempt < retries:
                time.sleep(1.0 * attempt)
                continue
            print(f"  [ERROR] 拉取总预测数失败 {proxy_wallet}: {e}")
            return 0
    return 0


def _fetch_positions(proxy_wallet: str, retries: int = 3) -> List[Dict]:
    """获取用户在 Polymarket 的持仓数据

    返回字段包含: conditionId, title, size, currentValue, cashPnl,
    realizedPnl 等。用于计算总预测数、生效持仓数、最高/总盈利。

    该接口偶尔会 SSL 中断/连接重置，因此加入多次重试。
    """
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                POSITIONS_API,
                params={"user": proxy_wallet, "limit": 500},
                timeout=REQUESTS_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                return data
            return []
        except Exception as e:
            if attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            print(f"  [ERROR] 拉取持仓失败(重试{retries}次) {proxy_wallet}: {e}")
            return []
    return []


def _compute_position_stats(proxy_wallet: str) -> Dict:
    """根据持仓数据计算统计字段

    返回: {total_predictions, active_positions, max_profit, total_profit}
    total_profit 已改为使用 leaderboard 的 pnl 字段，此处保留但不再使用
    """
    positions = _fetch_positions(proxy_wallet)
    total_predictions = len(positions)  # 参与过的预测/市场持仓数
    # 生效中的持仓数: 仍有持仓（size > 0 且未赎回）
    active_positions = sum(
        1 for p in positions
        if (p.get("size") or 0) > 0 and not p.get("redeemable")
    )
    cash_pnls = [float(p.get("cashPnl", 0) or 0) for p in positions]
    total_profit = float(sum(max(cp, 0) for cp in cash_pnls))  # 总盈利为正的部分求和
    max_profit = float(max(cash_pnls)) if cash_pnls else 0.0  # 单市场最高盈亏
    return {
        "total_predictions": total_predictions,
        "active_positions": active_positions,
        "max_profit": max_profit,
        "total_profit": total_profit,
    }


def run_collect(db: Optional[Database] = None, top_n_day: int = 40, top_n_week: int = 100, top_n_all: int = 150) -> Dict:
    """执行采集任务，返回统计信息

    Args:
        db: 数据库实例，为 None 则自动创建
        top_n_day: 日排名查询前多少个用户（默认 40）
        top_n_week: 星期排名查询前多少个用户（默认 100）
        top_n_all: 全部排名查询前多少个用户（默认 150）

    Returns:
        统计字典: {total, inserted, filtered_by_ratio, errors}
    """
    print("=" * 60)
    print(f"Polymarket 跟单账号追踪采集 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    today = date.today().isoformat()

    if db is None:
        db = Database()

    # ── 1. 采集 weekly 和 monthly 排行榜 ──
    print(f"\n[1/4] 采集 weekly 排行榜前 {top_n_week} 人...")
    week_items = _fetch_top_n("week", top_n_week)
    print(f"  → 获取到 {len(week_items)} 条")

    print(f"\n[2/4] 采集 monthly 排行榜前 {top_n_day} 人...")
    month_items = _fetch_top_n("month", top_n_day)
    print(f"  → 获取到 {len(month_items)} 条")

    # ── 2. 按比率筛选 ──
    week_filtered = _filter_by_ratio(week_items)
    month_filtered = _filter_by_ratio(month_items)

    # ── 3. 取并集 ──
    seen_wallets: Set[str] = set()
    candidate_users: List[Dict] = []

    for item in week_filtered + month_filtered:
        wallet = item.get("proxyWallet", "")
        if not wallet or wallet in seen_wallets:
            continue
        seen_wallets.add(wallet)
        # 收集周数据和月数据
        entry = {
            "proxy_wallet": wallet,
            "user_name": item.get("userName", ""),
            "x_username": item.get("xUsername", ""),
            "verified_badge": 1 if item.get("verifiedBadge") else 0,
            "profile_image": item.get("profileImage", ""),
            "week_vol": 0.0,
            "week_pnl": 0.0,
            "week_ratio": 0.0,
            "month_vol": 0.0,
            "month_pnl": 0.0,
            "month_ratio": 0.0,
            "all_vol": 0.0,
            "all_pnl": 0.0,
            "all_ratio": 0.0,
            "data_date": today,
        }
        candidate_users.append(entry)

    print(f"\n  → 去重并集后候选用户: {len(candidate_users)} 人")

    # ── 4. 查每个用户的全量数据 ──
    print(f"\n[3/4] 查询 {len(candidate_users)} 个用户在全部时间的排行数据...")
    final_users = []
    for i, entry in enumerate(candidate_users):
        uname = entry["user_name"]
        print(f"  [{i+1}/{len(candidate_users)}] {uname}...", end=" ")
        all_data = _fetch_user_all(uname)
        if all_data:
            all_ratio = _calc_ratio(all_data)
            entry["all_vol"] = float(all_data.get("vol", 0) or 0)
            entry["all_pnl"] = float(all_data.get("pnl", 0) or 0)
            entry["all_ratio"] = all_ratio
            print(f"vol={entry['all_vol']:.0f} pnl={entry['all_pnl']:.0f} ratio={all_ratio*100:.2f}%")

            # 全量再排除比率 < x 的
            if all_ratio >= MIN_total_RATIO:
                final_users.append(entry)
                print(f"    ✓ 保留")
            else:
                print(f"    ✗ 全量比率 < {MIN_total_RATIO*100:.0f}%，排除")
        else:
            # 找不到全量数据也保留（用已有的周/月数据）
            print(f"无全量数据，保留周/月数据")
            final_users.append(entry)

    # 补全周/月的 pnl 和 ratio
    for entry in final_users:
        # 从 weekly 数据中找
        for item in week_filtered:
            if item.get("proxyWallet", "") == entry["proxy_wallet"]:
                entry["week_vol"] = float(item.get("vol", 0) or 0)
                entry["week_pnl"] = float(item.get("pnl", 0) or 0)
                entry["week_ratio"] = _calc_ratio(item)
                break
        # 从 monthly 数据中找
        for item in month_filtered:
            if item.get("proxyWallet", "") == entry["proxy_wallet"]:
                entry["month_vol"] = float(item.get("vol", 0) or 0)
                entry["month_pnl"] = float(item.get("pnl", 0) or 0)
                entry["month_ratio"] = _calc_ratio(item)
                break

    print(f"\n[4/4] 拉取持仓统计 & 个人资料 & 写入数据库...")

    # 为每个入选用户拉取持仓统计（总预测/生效持仓/最高盈利）+ 个人资料（加入时间/浏览量）
    for entry in final_users:
        stats = _compute_position_stats(entry["proxy_wallet"])
        # 总预测数通过 traded 接口获取（更准确）
        entry["total_predictions"] = _fetch_traded_count(entry["proxy_wallet"])
        entry["active_positions"] = stats["active_positions"]
        # 总盈利直接使用 leaderboard API 返回的 pnl 字段（更准确）
        entry["total_profit"] = entry.get("all_pnl", 0)
        entry["max_profit"] = stats["max_profit"]
        # 拉取个人资料
        profile = _fetch_user_profile(entry["proxy_wallet"])
        entry["join_time"] = profile["join_time"]
        entry["profile_views"] = profile["profile_views"]
        print(f"  {entry['user_name'] or entry['proxy_wallet'][:10]}: "
              f"预测数={entry['total_predictions']} 持仓数={stats['active_positions']} "
              f"最高盈利={stats['max_profit']:.2f} 总盈利={entry['total_profit']:.2f} "
              f"加入时间={profile['join_time']} 浏览量={profile['profile_views']}")

    print(f"  最终入选用户: {len(final_users)} 人")

    # 先删除当天数据
    deleted = db.delete_leaderboard_trackers_by_date(today)
    print(f"  已删除当天({today})旧数据: {deleted}")

    # 批量写入
    if final_users:
        ok = db.insert_leaderboard_trackers(final_users)
        print(f"  写入数据库: {'成功' if ok else '失败'}")
    else:
        print("  无数据写入")
        ok = True

    result = {
        "total_candidates": len(candidate_users),
        "inserted": len(final_users),
        "data_date": today,
        "success": ok,
    }
    print(f"\n✓ 采集完成: {result}")
    print("=" * 60)
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Polymarket 跟单账号追踪采集")
    parser.add_argument("--top-n-day", type=int, default=40, help="日排名查询前多少个用户（默认 40）")
    parser.add_argument("--top-n-week", type=int, default=100, help="星期排名查询前多少个用户（默认 100）")
    parser.add_argument("--top-n-all", type=int, default=150, help="全部排名查询前多少个用户（默认 150）")
    args = parser.parse_args()
    run_collect(top_n_day=args.top_n_day, top_n_week=args.top_n_week, top_n_all=args.top_n_all)