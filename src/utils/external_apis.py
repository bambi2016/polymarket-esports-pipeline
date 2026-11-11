"""集中维护外部服务 URL。"""

from __future__ import annotations

from urllib.parse import urlencode

# Gamma：赛事和市场元数据接口。
# 主要返回事件、市场、标签、公开资料等静态信息。
# 用途：刷新市场列表、拉取事件详情、按 slug 补齐市场数据。
GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
# Data API：账户、持仓、交易、排行榜接口。
# 主要返回排行榜、持仓、历史持仓、交易记录、用户统计等聚合数据。
# 用途：跟单追踪、关注账号、持仓列表、账号评分、事件筛选。
DATA_BASE_URL = "https://data-api.polymarket.com"
# CLOB：盘口、价格、价格历史接口。
# 主要返回订单簿、最新价格、中间价、历史价格曲线。
# 用途：下单预览、实时价格监控、历史曲线采集、盈亏回放。
CLOB_BASE_URL = "https://clob.polymarket.com"
# WebSocket：CLOB 实时行情订阅地址。
# 主要用于推送市场实时变化，不需要轮询。
# 用途：实时价格监控、盘口变动监听。
POLYMARKET_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
# Tachio Sports：补充电竞赛程和实时比分。
# 主要返回比赛日程、实时比赛、队伍信息。
# 用途：补齐 Polymarket 事件无法直接提供的比赛上下文。
TACHIO_BASE_URL = "https://api.tachiosports.com"
# PandaScore：补充电竞赛程和历史比赛数据。
# 主要返回比赛、战队、联赛、历史结果等。
# 用途：历史事件采集、赛程补全、比赛结果校验。
PANDASCORE_BASE_URL = "https://api.pandascore.co"

# 排行榜接口：跟单追踪账号来源。
# 返回按周期排序的交易员排行榜，包含 pnl、vol、用户名、钱包等。
# 用途：跟单追踪定时刷新、筛选候选账号。
# 注意：v1（/v1/leaderboard）已于 2026-10 整体下线（410），现走 v2；
# v2 用游标分页，offset 参数会直接 400，兼容层在 src/utils/polymarket_v2.py。
LEADERBOARD_API = f"{DATA_BASE_URL}/v2/leaderboard"
# 用户累计盈亏接口：账号 PnL 曲线。
# 返回指定钱包在某个 interval/fidelity 下的盈亏时间序列。
# 用途：账号评分、盈亏曲线展示、持仓页图表缓存。
# 注意：旧的 user-pnl-api.polymarket.com 已整体退役（410），现走 data-api /v2/user-pnl。
USER_PNL_API = f"{DATA_BASE_URL}/v2/user-pnl"
# 用户统计接口：交易数、浏览数、加入时间等。
# 返回 trades / views / joinDate / largestWin 等聚合统计。
# 用途：账号评分、账号详情展示、候选账号画像。
USER_STATS_API = f"{DATA_BASE_URL}/v2/user-stats"
# 连通性测试接口：启动时探测 Polymarket 数据接口是否可用。
# 用途：服务启动自检，确认 Data API 至少可正常访问一条已知钱包。
POLYMARKET_CONNECTIVITY_TEST_URL = (
    f"{USER_STATS_API}?{urlencode({'user': '0x204f72f35326db932158cba6adff0b9a1da95e14'})}"
)

# Gamma 事件/市场/标签/用户资料接口。
# 这些接口通常配合使用：
# - events / events/slug：查事件列表和事件详情
# - markets / markets/slug：查单个事件下的市场
# - tags：查可用 tag_slug
# - public-profile：查公开用户资料
GAMMA_EVENTS_API = f"{GAMMA_BASE_URL}/events"
GAMMA_EVENTS_BY_SLUG_API = f"{GAMMA_BASE_URL}/events/slug"
GAMMA_MARKETS_API = f"{GAMMA_BASE_URL}/markets"
GAMMA_MARKETS_BY_SLUG_API = f"{GAMMA_BASE_URL}/markets/slug"
GAMMA_TAGS_API = f"{GAMMA_BASE_URL}/tags"
GAMMA_PUBLIC_PROFILE_API = f"{GAMMA_BASE_URL}/public-profile"

# Data API 持仓/历史持仓/交易记录/成交记录接口（v1 已下线，统一走 v2）。
# - positions：当前持仓（status=OPEN）
# - closed-positions：已结束/已平仓持仓（v2 合并为 /v2/positions?status=CLOSED）
# - activity：交易行为流水
# - traded：成交记录（v2 映射到 /v2/trades）
# - holders：市场 holder 列表（v2 用 condition 参数）
DATA_POSITIONS_API = f"{DATA_BASE_URL}/v2/positions"
DATA_CLOSED_POSITIONS_API = f"{DATA_BASE_URL}/v2/positions?status=CLOSED"
DATA_ACTIVITY_API = f"{DATA_BASE_URL}/v2/activity"
DATA_TRADED_API = f"{DATA_BASE_URL}/v2/trades"
DATA_HOLDERS_API = f"{DATA_BASE_URL}/v2/holders"

# CLOB 盘口 / 价格 / 价格历史接口。
# - book：订单簿
# - price：单侧报价
# - midpoint：中间价
# - prices-history：历史价格序列
CLOB_BOOK_API = f"{CLOB_BASE_URL}/book"
CLOB_PRICE_API = f"{CLOB_BASE_URL}/price"
CLOB_MIDPOINT_API = f"{CLOB_BASE_URL}/midpoint"
CLOB_PRICES_HISTORY_API = f"{CLOB_BASE_URL}/prices-history"

# Polymarket 页面链接模板。
# 用途：前端跳转、邮件里的可点击链接、详情页外链。
PROFILE_PAGE_BASE = "https://polymarket.com/zh/@{}"
POLYMARKET_ZH_PROFILE_URL = "https://polymarket.com/zh/profile/{wallet}"
POLYMARKET_PROFILE_URL = "https://polymarket.com/profile/{wallet}"
POLYMARKET_ZH_EVENT_URL = "https://polymarket.com/zh/event/{slug}"
POLYMARKET_EVENT_URL = "https://polymarket.com/event/{slug}"
# 区块浏览器交易链接模板。
# 用途：查看链上交易哈希和下单记录。
POLYGONSCAN_TX_URL = "https://polygonscan.com/tx/{tx}"

# polynode-trader 用户统计接口（supabase 函数，按钱包地址查询）
POLYNODE_TRADER_API = "https://gzydspfquuaudqeztorw.supabase.co/functions/v1/polynode-trader"
