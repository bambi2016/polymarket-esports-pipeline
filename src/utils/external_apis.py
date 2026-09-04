"""集中维护外部服务 URL。"""

from __future__ import annotations

from urllib.parse import urlencode

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
DATA_BASE_URL = "https://data-api.polymarket.com"
CLOB_BASE_URL = "https://clob.polymarket.com"
POLYMARKET_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
TACHIO_BASE_URL = "https://api.tachiosports.com"
PANDASCORE_BASE_URL = "https://api.pandascore.co"

LEADERBOARD_API = f"{DATA_BASE_URL}/v1/leaderboard"
USER_PNL_API = "https://user-pnl-api.polymarket.com/user-pnl"
USER_STATS_API = f"{DATA_BASE_URL}/v1/user-stats"
POLYMARKET_CONNECTIVITY_TEST_URL = (
    f"{USER_STATS_API}?{urlencode({'proxyAddress': '0x204f72f35326db932158cba6adff0b9a1da95e14'})}"
)

GAMMA_EVENTS_API = f"{GAMMA_BASE_URL}/events"
GAMMA_EVENTS_BY_SLUG_API = f"{GAMMA_BASE_URL}/events/slug"
GAMMA_MARKETS_API = f"{GAMMA_BASE_URL}/markets"
GAMMA_MARKETS_BY_SLUG_API = f"{GAMMA_BASE_URL}/markets/slug"
GAMMA_TAGS_API = f"{GAMMA_BASE_URL}/tags"
GAMMA_PUBLIC_PROFILE_API = f"{GAMMA_BASE_URL}/public-profile"

DATA_POSITIONS_API = f"{DATA_BASE_URL}/positions"
DATA_CLOSED_POSITIONS_API = f"{DATA_BASE_URL}/closed-positions"
DATA_ACTIVITY_API = f"{DATA_BASE_URL}/activity"
DATA_TRADED_API = f"{DATA_BASE_URL}/traded"
DATA_HOLDERS_API = f"{DATA_BASE_URL}/holders"

CLOB_BOOK_API = f"{CLOB_BASE_URL}/book"
CLOB_PRICE_API = f"{CLOB_BASE_URL}/price"
CLOB_MIDPOINT_API = f"{CLOB_BASE_URL}/midpoint"
CLOB_PRICES_HISTORY_API = f"{CLOB_BASE_URL}/prices-history"

PROFILE_PAGE_BASE = "https://polymarket.com/zh/@{}"
POLYMARKET_ZH_PROFILE_URL = "https://polymarket.com/zh/profile/{wallet}"
POLYMARKET_PROFILE_URL = "https://polymarket.com/profile/{wallet}"
POLYMARKET_ZH_EVENT_URL = "https://polymarket.com/zh/event/{slug}"
POLYMARKET_EVENT_URL = "https://polymarket.com/event/{slug}"
POLYGONSCAN_TX_URL = "https://polygonscan.com/tx/{tx}"
