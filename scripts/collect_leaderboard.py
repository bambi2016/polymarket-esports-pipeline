"""
Polymarket 热门跟单账号追踪 数据采集脚本

核心逻辑（2026-08 重构版）：
1. 分别查询日排名（day）、周排名（week）、月排名（month）和可选的全部（all）排行榜
   - 每个周期取前 N 名（分页，每页 20 条，orderBy=VOL）
   - 过滤掉 pnl < 0 的用户
   - 同步本地 Activity 后，按小时现金流 ROI 过滤用户
2. 将三个周期的筛选结果以 proxyWallet 去重聚合
3. 对每个候选用户，通过带 user 参数的 leaderboard 接口补全其他周期的数据
   - 即：日排名筛选出的用户，补全周/月/全部ROI；周筛选出的补全日/月/全部ROI，等
4. 拉取 user-stats、positions（持仓统计）接口数据
5. 写入数据库时对已有账号更新、对新增账号插入，并标记入选来源/最新插入标签
"""

import argparse
import html
import re
import smtplib
import time
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from src.utils.external_apis import (
    DATA_ACTIVITY_API,
    DATA_POSITIONS_API,
    LEADERBOARD_API,
    PROFILE_PAGE_BASE,
    POLYMARKET_ZH_PROFILE_URL,
    USER_STATS_API,
)

REQUESTS_TIMEOUT = 30
PAGE_SIZE = 20
MIN_ROI = 0.03  # 最小 ROI 3%
ACTIVE_POSITIONS_LIMIT = 50  # 生效持仓最大查询条数
PERIOD_TAG_LABELS = {
    "day": "日排行",
    "week": "周排行",
    "month": "月排行",
    "all": "全部排行",
}
LATEST_INSERT_ALERT_SUBJECT = "polymarket热门追踪账号，请跟进"
BEIJING_TZ = ZoneInfo("Asia/Shanghai")


def beijing_today() -> str:
    """返回严格按北京时间计算的日期 YYYY-MM-DD。"""
    return datetime.now(BEIJING_TZ).date().isoformat()


# ── 基础 API 调用 ────────────────────────────────────────────────

def _fetch_page(
    time_period: str,
    order_by: str = "VOL",
    offset: int = 0,
    user_name: str = "",
    user: str = "",
    retries: int = 3,
    none_on_error: bool = False,
) -> Optional[List[Dict]]:
    """获取一页排行榜数据"""
    params: Dict = {
        "timePeriod": time_period,
        "orderBy": order_by,
        "limit": PAGE_SIZE,
        "offset": offset,
        "category": "overall",
    }
    if user_name:
        params["userName"] = user_name
    if user:
        params["user"] = user
    for attempt in range(1, max(1, retries) + 1):
        try:
            resp = requests.get(LEADERBOARD_API, params=params, timeout=REQUESTS_TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                return data
            return []
        except Exception as e:
            if attempt < max(1, retries):
                print(
                    f"  [WARN] _fetch_page({time_period}, offset={offset}) "
                    f"第 {attempt}/{retries} 次失败，准备重试: {e}"
                )
                time.sleep(min(2 * attempt, 8))
                continue
            print(f"  [ERROR] _fetch_page({time_period}, offset={offset}) 重试失败: {e}")
            return None if none_on_error else []
    return None if none_on_error else []


def _fetch_top_n(time_period: str, top_n: int, order_by: str = "VOL") -> List[Dict]:
    """分页取前 N 名"""
    if top_n <= 0:
        return []
    results: List[Dict] = []
    failed_offsets: List[int] = []
    for offset in range(0, top_n, PAGE_SIZE):
        page = _fetch_page(
            time_period=time_period,
            order_by=order_by,
            offset=offset,
            none_on_error=True,
        )
        if page is None:
            failed_offsets.append(offset)
            print(f"  [WARN] {time_period} offset={offset} 重试后仍失败，已跳过并继续后续分页")
            continue
        if not page:
            break
        results.extend(page)
        if len(results) >= top_n:
            break
    if failed_offsets:
        preview = ", ".join(str(offset) for offset in failed_offsets[:10])
        suffix = "..." if len(failed_offsets) > 10 else ""
        print(
            f"  [WARN] {time_period} 分页采集存在 {len(failed_offsets)} 个失败页，"
            f"已跳过 offset: {preview}{suffix}"
        )
    return results[:top_n]


def _fetch_user_by_wallet(time_period: str, wallet: str) -> Optional[Dict]:
    """通过 wallet 地址查询指定用户在某个周期的排行数据"""
    items = _fetch_page(time_period=time_period, user=wallet)
    if not items:
        return None
    for item in items:
        if item.get("proxyWallet", "").lower() == wallet.lower():
            return item
    return items[0] if items else None


def resolve_wallet_from_identifier(identifier: str) -> Optional[str]:
    """通过钱包地址或 Polymarket 用户名解析 proxyWallet。"""
    identifier = (identifier or "").strip()
    if not identifier:
        return None
    if identifier.lower().startswith("0x"):
        return identifier.lower()
    for period in ("all", "day", "week", "month"):
        items = _fetch_page(time_period=period, user_name=identifier)
        for item in items:
            wallet = (item.get("proxyWallet") or "").lower()
            user_name = item.get("userName") or ""
            if wallet and user_name.lower() == identifier.lower():
                return wallet
        if items:
            wallet = (items[0].get("proxyWallet") or "").lower()
            if wallet:
                return wallet
    return None


def _format_tracker_tags(
    periods: List[str],
    is_new: bool,
    period_ranks: Optional[Dict[str, object]] = None,
) -> str:
    """生成前端展示的标签：日/周/月入选来源及排名 + 本次最新插入。"""
    period_ranks = period_ranks or {}
    period_set = set(periods)
    tags = []
    for period in ("day", "week", "month", "all"):
        if period not in period_set:
            continue
        rank = str(period_ranks.get(period) or "").strip()
        tags.append(f"{PERIOD_TAG_LABELS[period]}:{rank}" if rank else PERIOD_TAG_LABELS[period])
    if is_new:
        tags.append("最新插入")
    return "，".join(tags)


def _is_latest_insert_alert_candidate(entry: Dict) -> bool:
    tags = str(entry.get("tracker_tags") or "")
    return (
        "最新插入" in tags
        and all(
            entry.get(f"{period}_roi_complete")
            and entry.get(f"{period}_roi_calculable")
            for period in ("day", "week", "month", "all")
        )
        and int(entry.get("active_positions") or 0) < 6
        and int(entry.get("profile_views") or 0) < 8000
        and float(entry.get("day_roi") or 0) > 0.05
        and float(entry.get("week_roi") or 0) > 0.02
        and float(entry.get("month_roi") or 0) > 0.02
        and float(entry.get("all_roi") or 0) > 0.05
        and float(entry.get("position_value") or 0) > 8000
    )


def _send_latest_insert_alert_email(entries: List[Dict]) -> bool:
    if not entries:
        return False
    try:
        from webapp.settings import (
            EMAIL_AUTH_CODE,
            EMAIL_RECIPIENTS,
            EMAIL_SENDER,
            EMAIL_SMTP_HOST,
            EMAIL_SMTP_PORT,
            EMAIL_USE_SSL,
        )
    except Exception as exc:
        print(f"  [WARN] 邮件配置加载失败，跳过最新插入账号提醒: {exc}")
        return False

    if not (EMAIL_SMTP_HOST and EMAIL_SENDER and EMAIL_AUTH_CODE and EMAIL_RECIPIENTS):
        print("  [WARN] 邮件配置不完整，跳过最新插入账号提醒")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = LATEST_INSERT_ALERT_SUBJECT
    msg["From"] = EMAIL_SENDER
    msg["To"] = ", ".join(EMAIL_RECIPIENTS)
    msg.attach(MIMEText(_build_latest_insert_alert_html(entries), "html", "utf-8"))

    if EMAIL_USE_SSL:
        smtp = smtplib.SMTP_SSL(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
    else:
        smtp = smtplib.SMTP(EMAIL_SMTP_HOST, EMAIL_SMTP_PORT, timeout=20)
        smtp.starttls()
    try:
        smtp.login(EMAIL_SENDER, EMAIL_AUTH_CODE)
        smtp.sendmail(EMAIL_SENDER, EMAIL_RECIPIENTS, msg.as_string())
        return True
    finally:
        smtp.quit()


def _build_latest_insert_alert_html(entries: List[Dict]) -> str:
    rows = []
    for entry in entries:
        user_name = html.escape(str(entry.get("user_name") or ""))
        wallet = str(entry.get("proxy_wallet") or "").lower()
        profile_url = html.escape(POLYMARKET_ZH_PROFILE_URL.format(wallet=wallet))
        rows.append(
            "<tr>"
            f"<td>{user_name}</td>"
            f"<td>{int(entry.get('active_positions') or 0)}</td>"
            f"<td>{int(entry.get('profile_views') or 0):,}</td>"
            f"<td>{_format_email_percent(float(entry.get('day_roi') or 0))}</td>"
            f"<td>{_format_email_percent(float(entry.get('week_roi') or 0))}</td>"
            f"<td>{_format_email_percent(float(entry.get('month_roi') or 0))}</td>"
            f"<td>{_format_email_percent(float(entry.get('all_roi') or 0))}</td>"
            f"<td>{float(entry.get('position_value') or 0):,.2f}</td>"
            f'<td><a href="{profile_url}">{profile_url}</a></td>'
            f"<td>{html.escape(str(entry.get('tracker_tags') or ''))}</td>"
            "</tr>"
        )
    return (
        "<html><body>"
        "<p>以下“最新插入”的跟单追踪账号符合关注条件，请跟进：</p>"
        "<table border='1' cellpadding='6' cellspacing='0' "
        "style='border-collapse:collapse;font-family:Arial,sans-serif;font-size:14px;'>"
        "<thead><tr>"
        "<th>账号名</th><th>生效持仓</th><th>总浏览量</th>"
        "<th>日ROI</th><th>周ROI</th><th>月ROI</th><th>全部ROI</th>"
        "<th>持仓价值</th><th>账号地址</th><th>标签</th>"
        "</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table>"
        "</body></html>"
    )


def _format_email_percent(value: float) -> str:
    return f"{value * 100:.2f}%"


def _build_entry(item: Dict, time_period: str) -> Dict:
    """从 leaderboard API 条目构建基础 entry 字典"""
    vol = float(item.get("vol", 0) or 0)
    pnl = float(item.get("pnl", 0) or 0)
    return {
        "proxy_wallet": (item.get("proxyWallet", "") or "").lower(),
        "user_name": item.get("userName", ""),
        "x_username": item.get("xUsername", ""),
        "verified_badge": bool(item.get("verifiedBadge", False)),
        "profile_image": item.get("profileImage", ""),
        f"{time_period}_vol": vol,
        f"{time_period}_pnl": pnl,
        f"{time_period}_roi": None,
        "_source_periods": [time_period],
        "_period_ranks": {
            time_period: str(item.get("rank") or "").strip(),
        },
    }


def _merge_entry(base: Dict, item: Dict, time_period: str) -> Dict:
    """将某个周期的数据合并到 entry 中"""
    vol = float(item.get("vol", 0) or 0)
    pnl = float(item.get("pnl", 0) or 0)
    base[f"{time_period}_vol"] = vol
    base[f"{time_period}_pnl"] = pnl
    base.setdefault("_period_ranks", {})[time_period] = str(item.get("rank") or "").strip()
    # 补全基础信息
    if not base.get("user_name"):
        base["user_name"] = item.get("userName", "")
    if not base.get("profile_image"):
        base["profile_image"] = item.get("profileImage", "")
    return base


def _fetch_positions(proxy_wallet: str, retries: int = 3, **extra_params) -> List[Dict]:
    """获取用户在 Polymarket 的持仓数据（通用，可附加筛选参数）"""
    for attempt in range(1, retries + 1):
        try:
            params = {"user": proxy_wallet}
            if extra_params:
                params.update(extra_params)
            resp = requests.get(
                DATA_POSITIONS_API,
                params=params,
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


def _position_buy_value(position: Dict) -> float:
    """计算持仓买入价值：持仓数量 × 平均买入价。"""
    try:
        size = float(
            position.get("size")
            or position.get("quantity")
            or position.get("amount")
            or position.get("shares")
            or 0
        )
        avg_price = float(
            position.get("avgPrice")
            or position.get("avg_price")
            or position.get("averagePrice")
            or position.get("average_price")
            or 0
        )
        return size * avg_price
    except (TypeError, ValueError):
        return 0.0


def _fetch_active_positions(proxy_wallet: str) -> List[Dict]:
    """获取生效持仓，并按买入价值从高到低排序。"""
    positions = _fetch_positions(
        proxy_wallet,
        sortBy="CURRENT",
        sortDirection="DESC",
        sizeThreshold=0.1,
        limit=ACTIVE_POSITIONS_LIMIT,
        redeemable="false",  # 传字符串，避免 requests 编码为 True/False
    )
    return sorted(positions, key=_position_buy_value, reverse=True)


def _fetch_position_stats(proxy_wallet: str) -> Dict[str, float]:
    """通过 positions 接口获取持仓数量与当前总价值。"""
    positions = _fetch_active_positions(proxy_wallet)
    total_value = 0.0
    for position in positions:
        try:
            total_value += float(
                position.get("currentValue")
                or position.get("current_value")
                or position.get("value")
                or 0
            )
        except (TypeError, ValueError):
            continue
    return {"active_positions": len(positions), "position_value": round(total_value, 2)}


def _compute_active_positions(proxy_wallet: str) -> int:
    """计算生效持仓数（==50 表示被 limit 截断，实际 >=50）。"""
    return int(_fetch_position_stats(proxy_wallet)["active_positions"])


def _parse_usd_amount(amount: str, suffix: str = "") -> float:
    """解析 Polymarket 页面美元金额，支持 $2,832.24 / $13.6K / $10.0M。"""
    try:
        value = float((amount or "0").replace(",", ""))
    except ValueError:
        return 0.0
    suffix = (suffix or "").strip().upper()
    if suffix == "K":
        value *= 1_000
    elif suffix == "M":
        value *= 1_000_000
    return value


def _fetch_position_value(user_name: str, retries: int = 2) -> float:
    """从用户页提取“持仓价值”金额（仅用户名场景，走旧 HTML 解析）。"""
    stats = _fetch_profile_stats_legacy(user_name, retries=retries)
    return float(stats.get("position_value") or 0.0)


# profile 页面五个统计指标的标签 → 字段名 映射（Polymarket 中文用户页）
PROFILE_STATS_LABEL_MAP = {
    "持仓价值": "position_value",
    "盈亏": "total_pnl",
    "交易量": "total_volume",
    "最高赢利": "max_win",
    "预测": "total_predictions",
    "浏览量": "profile_views",
}


def _last_amount_before(text_before: str) -> float:
    """在 label 前的片段中取最后一个金额。

    同时匹配 $ 前缀金额（支持 +$45.6K / $0.00 / $136.0K）与纯数字（“预测”这类指标），
    取所有候选里位置最后的一个；纯数字匹配会排除落在 $ 金额内部的片段。
    """
    dollar_matches = list(re.finditer(r"([+-]?)\$\s*([0-9][0-9,]*(?:\.\d+)?)\s*([KkMm]?)", text_before))
    candidates: list = []
    for match in dollar_matches:
        value = _parse_usd_amount(match.group(2), match.group(3))
        if match.group(1) == "-":
            value = -value
        candidates.append((match.start(), value))
    occupied = [(match.start(), match.end()) for match in dollar_matches]

    def inside_dollar(pos: int) -> bool:
        return any(start <= pos < end for start, end in occupied)

    for match in re.finditer(r"([+-]?[0-9][0-9,]*(?:\.\d+)?)", text_before):
        if not inside_dollar(match.start()):
            candidates.append((match.start(), float(match.group(1).replace(",", ""))))
    if not candidates:
        return 0.0
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


def _parse_amount_text(amount_text: str) -> Optional[float]:
    """解析指标金额文本：支持 $0.00 / +$45.6K / $1.1M / 47 / 5179 / 341K。失败返回 None。"""
    text = re.sub(r"<!--.*?-->", "", amount_text or "", flags=re.DOTALL).strip()
    if not text:
        return None

    # 带 $ 符号（可有可无后缀）
    dollar = re.match(r"^([+-]?)\$\s*([0-9][0-9,]*(?:\.\d+)?)\s*([KkMm]?)$", text)
    if dollar:
        value = _parse_usd_amount(dollar.group(2), dollar.group(3))
        return -value if dollar.group(1) == "-" else value

    # 不带 $，但可能带 K/M 后缀
    plain = re.match(r"^([+-]?[0-9][0-9,]*(?:\.\d+)?)\s*([KkMm]?)$", text)
    if plain:
        value = _parse_usd_amount(plain.group(1), plain.group(2))
        return value

    return None


# 结构化配对：金额 <p class="text-lg..."> 与其后紧跟的标签 <p class="text-xs..."> 成对
# (?:<!--.*?-->\s*)* 嵌套重复在文本不匹配时可能灾难性回溯（秒级卡死），
# 用原子组 (?>...) 包裹：匹配一次后不再回溯，复杂度降为线性。
_STAT_PAIR_RE = re.compile(
    r'<p[^>]*class="[^"]*text-lg[^"]*"[^>]*>(.*?)</p>(?>\s*(?:<!--.*?-->\s*)*)'
    r'<p[^>]*class="[^"]*text-xs[^"]*"[^>]*>(.*?)</p>',
    re.IGNORECASE | re.DOTALL,
)
# 浏览量：header 里的 <span>51<!-- --> <!-- -->浏览量</span>
_VIEWS_RE = re.compile(r"([0-9][0-9,]*)\s*(?>(?:<!--.*?-->\s*)*)\s*浏览量")


def parse_profile_stats(html_text: str) -> Dict[str, float]:
    """从 Polymarket 中文用户页 HTML 解析五个统计指标 + 浏览量（纯函数，可复用）。

    返回：{"position_value", "total_pnl", "total_volume", "max_win",
          "total_predictions", "profile_views"}
    解析规则：按「金额 <p class=text-lg> + 标签 <p class=text-xs>」相邻 DOM 结构配对，
    不受页面其他位置同名文字干扰；金额支持 $0.00 / +$45.6K / $1.1M / 纯数字。
    浏览量解析 header 中「N 浏览量」文本。解析失败或缺失的指标返回 0。
    """
    result = {
        "position_value": 0.0,
        "total_pnl": 0.0,
        "total_volume": 0.0,
        "max_win": 0.0,
        "total_predictions": 0,
        "profile_views": 0,
    }
    # 截断超大文本（>1.5MB 才截断，正常页面不受影响）：
    # 防超大页面 + 正则灾难性回溯（回溯复杂度随文本长度爆炸）。
    # 1.5MB 已覆盖正常 polymarket 用户页（实测约 0.6MB）。
    text = html.unescape(str(html_text or ""))[:1500000]
    for amount_html, label_html in _STAT_PAIR_RE.findall(text):
        label = html.unescape(re.sub(r"<[^>]+>", "", label_html)).strip()
        key = PROFILE_STATS_LABEL_MAP.get(label)
        if not key:
            continue
        value = _parse_amount_text(amount_html)
        if value is None:
            continue
        if key == "total_predictions" or key == "profile_views":
            result[key] = int(value)
        else:
            result[key] = value
    # header 浏览量兜底（span 结构）：取第一个「N 浏览量」匹配
    if result.get("profile_views", 0) == 0:
        views_match = _VIEWS_RE.search(text)
        if views_match:
            try:
                result["profile_views"] = int(views_match.group(1).replace(",", ""))
            except (TypeError, ValueError):
                pass
    return result

if __name__ == '__main__':
    strin ="/Users/bambi/Documents/ChatGPT/赚钱/polymarket-esports-pipeline/scripts/a.html"
    with open(strin, "r", encoding="utf-8") as f:
        content = f.read()
    stats = parse_profile_stats(content)
    print(stats)


def _parse_avatar_url(html: str) -> str:
    """从用户页 HTML 提取头像 URL：优先 og:image，其次 class 含 avatar 的 img。"""
    if not html:
        return ""
    # og:image 在 <head>，截断前部即可，防超大页面拖慢正则
    html = html[:100000]
    match = re.search(
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            html,
            re.IGNORECASE,
        )
    if match and match.group(1).startswith("http"):
        return match.group(1)
    img_match = re.search(
        r'<img[^>]+src=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*avatar[^"\']*["\']',
        html,
        re.IGNORECASE,
    )
    if not img_match:
        img_match = re.search(
            r'<img[^>]+class=["\'][^"\']*avatar[^"\']*["\'][^>]*src=["\']([^"\']+)["\']',
            html,
            re.IGNORECASE,
        )
    if img_match and img_match.group(1).startswith("http"):
        return img_match.group(1)
    return ""


def _fetch_profile_stats_legacy(user_name: str, retries: int = 1) -> Dict[str, float]:
    """【旧实现，保留】拉取 Polymarket 中文用户页 HTML 并解析统计指标。

    仅用于只有用户名（无钱包地址）的场景（如部分采集入口、按名字查询）。
    失败时返回全 0 字典，不抛异常。
    """
    empty = {
        "position_value": 0.0,
        "total_pnl": 0.0,
        "total_volume": 0.0,
        "max_win": 0.0,
        "total_predictions": 0,
        "profile_views": 0,
        "avatar_url": "",
    }
    user_name = (user_name or "").strip().lstrip("@")
    if not user_name:
        return empty
    url = PROFILE_PAGE_BASE.format(quote(user_name))
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=(10.0, 15.0))
            resp.raise_for_status()
            stats = parse_profile_stats(resp.text)
            stats["avatar_url"] = _parse_avatar_url(resp.text)
            return stats
        except Exception as e:
            if attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            print(f"  [ERROR] 拉取用户统计失败 {user_name}: {e}")
            return empty
    return empty


# polynode-trader 用户统计接口（supabase 函数，按钱包地址查询）
POLYNODE_TRADER_API = "https://gzydspfquuaudqeztorw.supabase.co/functions/v1/polynode-trader"


def fetch_profile_stats(address: str, retries: int = 1) -> Dict[str, float]:
    """从 polynode-trader 接口获取用户统计（按钱包地址，替代旧 HTML 页面解析）。

    响应字段映射：
      position_value     <- positionValue（生效持仓）
      total_pnl          <- realizedPnl（总盈亏）
      total_volume       <- totalVolume（总交易量）
      max_win            <- largestWin（最大盈利）
      total_predictions  <- trades（总预测数）
      profile_views      <- views（浏览量）
      avatar_url         <- profileImage
      user_name          <- name
    默认不重试：失败即返回全 0 默认值（接口路径要快速响应）。不抛异常。
    """
    empty = {
        "position_value": 0.0,
        "total_pnl": 0.0,
        "total_volume": 0.0,
        "max_win": 0.0,
        "total_predictions": 0,
        "profile_views": 0,
        "avatar_url": "",
        "user_name": "",
    }
    address = (address or "").strip().lower()
    if not address:
        return empty
    url = f"{POLYNODE_TRADER_API}?address={quote(address)}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=(5.0, 8.0))
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                return empty
            return {
                "position_value": float(data.get("positionValue") or 0.0),
                "total_pnl": float(data.get("realizedPnl") or 0.0),
                "total_volume": float(data.get("totalVolume") or 0.0),
                "max_win": float(data.get("largestWin") or 0.0),
                "total_predictions": int(float(data.get("trades") or 0) or 0),
                "profile_views": int(float(data.get("views") or 0) or 0),
                "avatar_url": str(data.get("profileImage") or "").strip(),
                "user_name": str(data.get("name") or "").strip().lstrip("@"),
            }
        except Exception as e:
            if attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            print(f"  [ERROR] 拉取用户统计失败 {address}: {e}")
            return empty
    return empty
def _fetch_user_stats(proxy_wallet: str, retries: int = 2) -> Dict:
    """调用 user-stats，返回总预测数、最高盈利、浏览量和加入时间。"""
    result = {"trades": 0, "largest_win": 0.0, "profile_views": 0, "join_time": ""}
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                USER_STATS_API,
                params={"proxyAddress": proxy_wallet},
                timeout=REQUESTS_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                result["trades"] = int(data.get("trades", 0) or 0)
                result["largest_win"] = float(data.get("largestWin", 0) or 0)
                result["profile_views"] = int(data.get("views", 0) or 0)
                result["join_time"] = data.get("joinDate", "") or ""
            break
        except Exception as e:
            if attempt < retries:
                time.sleep(1.0 * attempt)
            else:
                print(f"  [ERROR] 拉取 user-stats 失败 {proxy_wallet}: {e}")
    return result


def _fetch_activity_data(proxy_wallet: str, retries: int = 2) -> List[Dict]:
    """获取用户最近 100 笔 BUY 交易活动数据"""
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(
                DATA_ACTIVITY_API,
                params={
                    "user": proxy_wallet,
                    "type": "TRADE",
                    "limit": 100,
                    "offset": 0,
                    "sortBy": "TIMESTAMP",
                    "sortDirection": "DESC",
                },
                timeout=REQUESTS_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                return data
            return []
        except Exception as e:
            if attempt < retries:
                time.sleep(1.0 * attempt)
                continue
            print(f"  [ERROR] 拉取活动数据失败 {proxy_wallet}: {e}")
            return []
    return []


def _compute_max_trade_amount(activities: List[Dict]) -> float:
    """从活动数据中计算最近 100 笔 BUY 交易的最大 usdcSize"""
    amounts = [float(a.get("usdcSize", 0) or 0) for a in activities
               if a.get("side", "").upper() == "BUY"]
    if not amounts:
        return 0.0
    return max(amounts)


def _compute_core_median_amount(activities: List[Dict]) -> float:
    """计算核心中位数金额

    算法：
    1. 取活动的 usdcSize 列表（仅 BUY），从大到小排序
    2. 累加至覆盖总金额的 80%
    3. 若不足 10 笔则取前 10 笔（总金额不足 10 笔则全量）
    4. 取该列表的中位数
    """
    amounts = [float(a.get("usdcSize", 0) or 0) for a in activities
               if a.get("side", "").upper() == "BUY"]
    if not amounts:
        return 0.0

    sorted_amounts = sorted(amounts, reverse=True)
    total = sum(sorted_amounts)
    cumulative = 0.0
    core_list = []

    for amt in sorted_amounts:
        core_list.append(amt)
        cumulative += amt
        if cumulative >= total * 0.8:
            break

    # 至少取 10 笔
    if len(core_list) < 10 and len(sorted_amounts) >= 10:
        core_list = sorted_amounts[:10]
    elif len(core_list) < 10 and len(sorted_amounts) < 10:
        core_list = sorted_amounts

    # 计算中位数
    n = len(core_list)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2 == 1:
        return core_list[mid]
    else:
        return (core_list[mid - 1] + core_list[mid]) / 2.0


# ── 主流程 ────────────────────────────────────────────────────────

def collect_single_account(wallet: str) -> Optional[Dict]:
    """查询单个账号的完整数据（数据库中不存在时调用）

    流程：拉取日/周/月/全部四个周期的排行数据 → traded/public-profile → 生效持仓 → 活动数据

    返回：完整的 entry 字典（含 data_date），失败返回 None
    """
    wallet = (wallet or "").strip().lower()
    if not wallet.startswith("0x"):
        return None

    today = beijing_today()
    print(f"=== 单账号查询采集 [{wallet}] ===")

    # 1. 拉取四个周期的排行数据
    entry: Dict = {
        "proxy_wallet": wallet,
        "user_name": "",
        "x_username": "",
        "verified_badge": False,
        "profile_image": "",
    }
    for p in ["day", "week", "month", "all"]:
        entry[f"{p}_vol"] = 0.0
        entry[f"{p}_pnl"] = 0.0
        entry[f"{p}_roi"] = None

    found_any = False
    for period in ["day", "week", "month", "all"]:
        data = _fetch_user_by_wallet(period, wallet)
        if data:
            _merge_entry(entry, data, period)
            found_any = True
            print(f"  {period}: vol={entry[f'{period}_vol']:.2f} pnl={entry[f'{period}_pnl']:.2f}")
        else:
            print(f"  {period}: 无数据")

    entry["data_date"] = today

    # 2. 用户统计（user-stats）
    stats = _fetch_user_stats(wallet)
    entry["total_predictions"] = stats["trades"]
    entry["max_profit"] = stats["largest_win"]
    entry["profile_views"] = stats["profile_views"]
    entry["join_time"] = stats["join_time"]

    # 2.1 用户统计（polynode-trader 接口，按钱包地址）
    profile_stats = fetch_profile_stats(wallet)
    entry["profile_position_value"] = profile_stats["position_value"]
    entry["profile_total_pnl"] = profile_stats["total_pnl"]
    entry["profile_total_volume"] = profile_stats["total_volume"]
    entry["profile_max_win"] = profile_stats["max_win"]
    entry["profile_total_predictions"] = profile_stats["total_predictions"]
    print(f"  主页统计: 持仓价值={profile_stats['position_value']:.2f} "
          f"总盈亏={profile_stats['total_pnl']:.2f} 交易量={profile_stats['total_volume']:.2f} "
          f"最高赢利={profile_stats['max_win']:.2f} 预测数={profile_stats['total_predictions']}")

    # 3. 生效持仓
    position_stats = _fetch_position_stats(wallet)
    entry["active_positions"] = position_stats["active_positions"]
    entry["position_value"] = position_stats["position_value"]

    # 总盈利在写库前由 user-pnl 曲线最后一个点覆盖。
    entry["total_profit"] = 0.0

    # 5. 活动数据（最近 100 笔 BUY 交易）
    activities = _fetch_activity_data(wallet)
    entry["max_trade_amount"] = _compute_max_trade_amount(activities)
    entry["core_median_amount"] = _compute_core_median_amount(activities)

    print(f"  完成: 预测数={entry['total_predictions']} 持仓={entry['active_positions']} "
          f"持仓价值={entry['position_value']:.2f} "
          f"最高盈利={entry['max_profit']:.2f} 总盈利={entry['total_profit']:.2f} "
          f"加入时间={stats['join_time'][:10] if stats['join_time'] else '-'}")
    return entry


def apply_local_activity_and_pnl_metrics(db, entry: Dict) -> Dict:
    """用本地 activity 成交量和 user-pnl 最新值覆盖账号指标。"""
    if not db or not entry:
        return entry
    wallet = str(entry.get("proxy_wallet") or "").strip().lower()
    if not wallet:
        return entry

    from webapp.services.account_activity_roi import apply_activity_volumes_to_metrics
    from webapp.services.account_pnl import get_or_fetch_account_pnl

    updated = apply_activity_volumes_to_metrics(
        db,
        entry,
        as_of_timestamp=entry.get("roi_as_of"),
    )
    try:
        pnl_record = get_or_fetch_account_pnl(
            wallet,
            interval="all",
            fidelity="1d",
            prefer_cached=False,
            db=db,
        )
        points = pnl_record.get("points") or []
        if points:
            latest_pnl = float(points[-1].get("p") or 0)
        else:
            latest_pnl = float(pnl_record.get("latest_pnl") or 0)
        updated["all_pnl"] = latest_pnl
        updated["total_profit"] = latest_pnl
        updated["_pnl_curve_updated"] = True
    except Exception as exc:
        print(f"  [WARN] 拉取 user-pnl 最新总盈利失败 {wallet}: {exc}")
    entry.update(updated)
    return entry


def _refresh_pnl_and_score_entries(db, entries: List[Dict]) -> Dict[str, int]:
    """更新账号 PnL 缓存并基于本地指标计算评分。"""
    if not db or not entries:
        return {"pnl_updated": 0, "score_updated": 0, "failed": 0}
    try:
        from webapp.routers.account_score import score_wallet_from_metrics
        from webapp.services.account_pnl import get_or_fetch_account_pnl
    except Exception as exc:
        print(f"  [WARN] 加载评分/盈亏服务失败: {exc}")
        return {"pnl_updated": 0, "score_updated": 0, "failed": len(entries)}

    pnl_updated = 0
    score_updated = 0
    failed = 0
    for entry in entries:
        wallet = str(entry.get("proxy_wallet") or "").strip().lower()
        if not wallet:
            failed += 1
            continue
        try:
            if not entry.get("_pnl_curve_updated"):
                get_or_fetch_account_pnl(
                    wallet,
                    interval="all",
                    fidelity="1d",
                    prefer_cached=False,
                    db=db,
                )
            pnl_updated += 1
        except Exception as exc:
            failed += 1
            print(f"  [WARN] 更新盈亏曲线失败 {wallet}: {exc}")
        try:
            score_wallet_from_metrics(wallet, entry)
            score_updated += 1
        except Exception as exc:
            failed += 1
            print(f"  [WARN] 自动评分失败 {wallet}: {exc}")
    return {"pnl_updated": pnl_updated, "score_updated": score_updated, "failed": failed}


def run_collect(
    db=None,
    top_n_day: int = 40,
    top_n_week: int = 100,
    top_n_month: int = 150,
    top_n_all: int = 0,
) -> Dict:
    """汇总各周期排行榜账号及其持仓、活动和本地 ROI 指标，写入跟单追踪数据供页面筛选和评分使用。"""
    today = beijing_today()
    print(f"=== 热门跟单账号追踪 数据采集 [{today}] ===")
    print(
        f"    日排名前 {top_n_day}  → 周排名前 {top_n_week}  → "
        f"月排名前 {top_n_month}  → 全部排名前 {top_n_all}"
    )

    # ── 1. 分别查已启用周期排行榜 ──
    all_candidates: Dict[str, Dict] = {}  # proxy_wallet -> entry

    periods = [
        item for item in [
            ("day", "日排名", top_n_day),
            ("week", "星期排名", top_n_week),
            ("month", "月排名", top_n_month),
            ("all", "全部排名", top_n_all),
        ]
        if int(item[2] or 0) > 0
    ]
    enabled_period_names = [period for period, _, _ in periods]

    for period, label, top_n in periods:
        print(f"\n[1/3] 查询 {label}（前 {top_n} 人）...")
        raw = _fetch_top_n(period, top_n)
        print(f"  → API 返回 {len(raw)} 条原始数据")

        valid = [item for item in raw if float(item.get("pnl", 0) or 0) >= 0]
        print(f"  → 非负盈利候选（pnl>=0）: {len(valid)} 人")

        for item in valid:
            wallet = (item.get("proxyWallet", "") or "").lower()
            if not wallet:
                continue
            if wallet in all_candidates:
                # 已存在，合并该周期数据
                _merge_entry(all_candidates[wallet], item, period)
                source_periods = all_candidates[wallet].setdefault("_source_periods", [])
                if period not in source_periods:
                    source_periods.append(period)
            else:
                entry = _build_entry(item, period)
                # 初始化其他周期为 0
                for p in ["day", "week", "month", "all"]:
                    if p != period:
                        entry[f"{p}_vol"] = 0.0
                        entry[f"{p}_pnl"] = 0.0
                        entry[f"{p}_roi"] = None
                all_candidates[wallet] = entry

    print(f"\n  → 去重后候选用户: {len(all_candidates)} 人")

    # ── 2. 补全各周期数据 ──
    print(f"\n[2/3] 补全各周期数据...")
    for i, (wallet, entry) in enumerate(all_candidates.items()):
        uname = entry.get("user_name", wallet[:10])
        # 检查哪些周期缺失（vol=0 表示缺失）
        missing_periods = [p for p in enabled_period_names
                           if entry.get(f"{p}_vol", 0) == 0]
        if missing_periods:
            print(f"  [{i+1}/{len(all_candidates)}] {uname}: 补全 {missing_periods}...", end=" ")
            for period in missing_periods:
                data = _fetch_user_by_wallet(period, wallet)
                if data:
                    _merge_entry(entry, data, period)
                    print(f"{period}OK ", end=" ")
                else:
                    print(f"{period}无数据 ", end=" ")
            print()
        else:
            print(f"  [{i+1}/{len(all_candidates)}] {uname}: 数据完整")

    # ── 3. 同步本地 Activity，并使用本地 ROI 做最终筛选 ──
    if all_candidates:
        if db is None:
            from src.utils.database import Database

            db = Database()
        from webapp.jobs.leaderboard_user_history_sync import sync_leaderboard_user_histories

        print("\n[3/4] 10 线程同步候选账号 Activity，并计算本地现金流 ROI...")
        sync_result = sync_leaderboard_user_histories(
            db=db,
            wallets=list(all_candidates),
        )
        if sync_result.get("status") == "paused":
            raise RuntimeError(sync_result.get("msg") or "Activity 历史同步已暂停")

        failed_sync_wallets = {
            str(item.get("wallet") or "").strip().lower()
            for item in (sync_result.get("errors") or [])
        }
        locally_filtered: Dict[str, Dict] = {}
        for wallet, entry in all_candidates.items():
            if wallet in failed_sync_wallets:
                continue
            snapshot = db.get_leaderboard_user_roi_snapshot(wallet, today)
            qualifying_periods = []
            for period in entry.get("_source_periods", []):
                if (
                    snapshot
                    and snapshot.get(f"{period}_complete")
                    and snapshot.get(f"{period}_calculable")
                    and snapshot.get(f"{period}_roi") is not None
                    and float(snapshot[f"{period}_roi"]) >= MIN_ROI
                ):
                    qualifying_periods.append(period)
            if not qualifying_periods:
                continue
            entry["_source_periods"] = qualifying_periods
            for period in ("day", "week", "month", "all"):
                entry[f"{period}_roi"] = snapshot.get(f"{period}_roi")
                entry[f"{period}_roi_complete"] = bool(snapshot.get(f"{period}_complete"))
                entry[f"{period}_roi_calculable"] = bool(snapshot.get(f"{period}_calculable"))
            entry["roi_data_source"] = snapshot.get("roi_data_source")
            entry["roi_as_of"] = snapshot.get("as_of_timestamp")
            locally_filtered[wallet] = entry
        all_candidates = locally_filtered
        print(
            f"  → 本地完整且可计算 ROI>={MIN_ROI*100:.0f}% 的最终候选: "
            f"{len(all_candidates)} 人"
        )

    # ── 4. 标记数据日期 ──
    existing_wallets = db.get_leaderboard_tracker_wallets() if db else set()
    latest_insert_wallets = db.get_leaderboard_tracker_latest_insert_wallets() if db else set()
    final_users = list(all_candidates.values())
    for entry in final_users:
        entry["data_date"] = today
        wallet = (entry.get("proxy_wallet") or "").lower()
        entry["proxy_wallet"] = wallet
        source_periods = entry.pop("_source_periods", [])
        period_ranks = entry.pop("_period_ranks", {})
        keep_latest_insert_tag = wallet not in existing_wallets or wallet in latest_insert_wallets
        entry["tracker_tags"] = _format_tracker_tags(
            source_periods,
            keep_latest_insert_tag,
            period_ranks,
        )

    # ── 5. 拉取持仓统计 & 个人资料 & 写入数据库 ──
    print(f"\n[4/4] 拉取用户统计、持仓、活动数据 & 写入数据库...")
    for entry in final_users:
        wallet = entry["proxy_wallet"]
        # traded + public-profile：拉取总预测数、加入时间和浏览量
        stats = _fetch_user_stats(wallet)
        entry["total_predictions"] = stats["trades"]
        entry["max_profit"] = stats["largest_win"]
        entry["profile_views"] = stats["profile_views"]
        entry["join_time"] = stats["join_time"]
        # 持仓统计（positions 接口，API 原生过滤，limit=50）
        position_stats = _fetch_position_stats(wallet)
        entry["active_positions"] = position_stats["active_positions"]
        entry["position_value"] = position_stats["position_value"]
        entry = apply_local_activity_and_pnl_metrics(db, entry)
        # 活动数据（最近 100 笔 BUY 交易）
        activities = _fetch_activity_data(wallet)
        entry["max_trade_amount"] = _compute_max_trade_amount(activities)
        entry["core_median_amount"] = _compute_core_median_amount(activities)
        def display_roi(period: str) -> str:
            value = entry.get(f"{period}_roi")
            return "--" if value is None else f"{float(value) * 100:.2f}%"

        print(f"  {entry['user_name'] or wallet[:10]}: "
              f"预测数={entry['total_predictions']} 持仓={entry['active_positions']} "
              f"持仓价值={entry['position_value']:.2f} "
              f"最高盈利={entry['max_profit']:.2f} 总盈利={entry['total_profit']:.2f} "
              f"最大单笔={entry['max_trade_amount']:.2f} 核心中位={entry['core_median_amount']:.2f} "
              f"日ROI={display_roi('day')} 周ROI={display_roi('week')} "
              f"月ROI={display_roi('month')} 全部ROI={display_roi('all')} "
              f"加入时间={stats['join_time'][:10] if stats['join_time'] else '-'}")

    # 写入数据库
    latest_insert_alert_candidates = [
        entry for entry in final_users if _is_latest_insert_alert_candidate(entry)
    ]
    latest_insert_alert_email_sent = False
    if latest_insert_alert_candidates:
        print(
            "\n  → 最新插入账号提醒候选: "
            f"{len(latest_insert_alert_candidates)} 人，准备发送邮件..."
        )
        try:
            latest_insert_alert_email_sent = _send_latest_insert_alert_email(
                latest_insert_alert_candidates
            )
            print("  → 最新插入账号提醒邮件: " + ("已发送" if latest_insert_alert_email_sent else "未发送"))
        except Exception as e:
            print(f"  [WARN] 最新插入账号提醒邮件发送失败: {e}")

    inserted = 0
    updated = 0
    pnl_score_result = {"pnl_updated": 0, "score_updated": 0, "failed": 0}
    if db:
        write_result = db.upsert_leaderboard_trackers(final_users)
        inserted = write_result.get("inserted", 0)
        updated = write_result.get("updated", 0)
        print(f"\n  ✅ 数据库写入完成，新增 {inserted} 条，更新 {updated} 条")
        print("  → 更新本地盈亏曲线并计算评分...")
        pnl_score_result = _refresh_pnl_and_score_entries(db, final_users)
        print(
            "  → 盈亏/评分完成："
            f"盈亏 {pnl_score_result['pnl_updated']} 个，"
            f"评分 {pnl_score_result['score_updated']} 个，"
            f"失败 {pnl_score_result['failed']} 个"
        )

    result = {
        "total_candidates": len(final_users),
        "inserted": inserted,
        "updated": updated,
        "pnl_updated": pnl_score_result.get("pnl_updated", 0),
        "score_updated": pnl_score_result.get("score_updated", 0),
        "pnl_score_failed": pnl_score_result.get("failed", 0),
        "data_date": today,
        "latest_insert_alert_candidates": len(latest_insert_alert_candidates),
        "latest_insert_alert_email_sent": latest_insert_alert_email_sent,
        "success": True,
    }
    print(f"\n=== 采集完成: {result} ===")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Polymarket 跟单账号追踪数据采集")
    parser.add_argument("--top-n-day", type=int, default=40, help="日排名查询前多少个用户")
    parser.add_argument("--top-n-week", type=int, default=100, help="星期排名查询前多少个用户")
    parser.add_argument("--top-n-month", type=int, default=150, help="月排名查询前多少个用户")
    parser.add_argument(
        "--top-n-all",
        type=int,
        default=0,
        help="全部排名查询前多少个用户，0 表示不查询，最大 5000",
    )
    parser.add_argument(
        "--replace-today",
        action="store_true",
        help="写入前删除北京时间当天的 leaderboard_trackers 数据",
    )
    args = parser.parse_args()

    from src.utils.database import Database

    db = Database()
    if args.replace_today:
        today = beijing_today()
        if not db.delete_leaderboard_trackers_by_date(today):
            raise SystemExit(f"删除北京时间当天数据失败: {today}")
    run_collect(
        db=db,
        top_n_day=args.top_n_day,
        top_n_week=args.top_n_week,
        top_n_month=args.top_n_month,
        top_n_all=args.top_n_all,
    )
