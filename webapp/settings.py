"""Web 后台管理系统配置"""
import os
from pathlib import Path

# 项目根目录（webapp/ 的父目录）
PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 服务监听
HOST = "127.0.0.1"
PORT = 8000

# 数据文件
DB_PATH = PROJECT_ROOT / "data" / "polymarket_esports.db"
ADMIN_DB_PATH = PROJECT_ROOT / "data" / "admin.db"
LOG_FILE = PROJECT_ROOT / "data" / "web.log"

# 静态文件与模板目录
STATIC_DIR = PROJECT_ROOT / "webapp" / "static"
TEMPLATES_DIR = PROJECT_ROOT / "webapp" / "templates"

# 关注账号持仓价值异常监控
ENABLE_FOLLOWED_POSITION_MONITOR = True
FOLLOWED_POSITION_MONITOR_INTERVAL_MINS = 30
# 触发阈值：abs(本次持仓价值 - 上次持仓价值) >= max_profit * 0.1
FOLLOWED_POSITION_ALERT_RATIO = 0.1

# Polymarket 联通性检查
POLYMARKET_CONNECTIVITY_CHECK_INTERVAL_MINS = 5
POLYMARKET_CONNECTIVITY_TEST_URL = (
    "https://data-api.polymarket.com/v1/user-stats?proxyAddress="
    "0x204f72f35326db932158cba6adff0b9a1da95e14"
)

# 持仓管理交易历史同步
POSITIONS_TRADE_SYNC_INTERVAL_MINS = int(os.getenv("POLY_POSITIONS_TRADE_SYNC_INTERVAL_MINS", "60"))

# 市场管理：定时采集 Polymarket 事件
POLYMARKET_MARKET_EVENTS_INTERVAL_MINS = int(os.getenv("POLY_MARKET_EVENTS_INTERVAL_MINS", "30"))
POLYMARKET_MARKET_EVENT_TAG_SLUGS = [
    item.strip()
    for item in os.getenv(
        "POLY_MARKET_EVENT_TAG_SLUGS",
        "league-of-legends,dota-2,counter-strike,valorant,nba,nfl,mlb,nhl,ufc,tennis,soccer",
    ).split(",")
    if item.strip()
]
POLYMARKET_MARKET_EVENTS_PAGE_LIMIT = int(os.getenv("POLY_MARKET_EVENTS_PAGE_LIMIT", "100"))
POLYMARKET_MARKET_EVENTS_MAX_PAGES = int(os.getenv("POLY_MARKET_EVENTS_MAX_PAGES", "1"))
POLYMARKET_MARKET_EVENTS_REQUEST_TIMEOUT = float(os.getenv("POLY_MARKET_EVENTS_REQUEST_TIMEOUT", "6"))
POLYMARKET_MARKET_EVENTS_RUN_TIMEOUT = float(os.getenv("POLY_MARKET_EVENTS_RUN_TIMEOUT", "60"))
POLYMARKET_MARKET_EVENTS_FETCH_CLOSED = os.getenv("POLY_MARKET_EVENTS_FETCH_CLOSED", "1") != "0"
POLYMARKET_MARKET_VOLUME_INTERVAL_MINS = int(os.getenv("POLY_MARKET_VOLUME_INTERVAL_MINS", "60"))
POLYMARKET_MARKET_VOLUME_RUN_TIMEOUT = float(os.getenv("POLY_MARKET_VOLUME_RUN_TIMEOUT", "120"))
POLYMARKET_MARKET_VOLUME_MAX_EVENTS = int(os.getenv("POLY_MARKET_VOLUME_MAX_EVENTS", "500"))

# 市场管理：历史高交易量电竞事件价格曲线手动采集
POLYMARKET_HISTORY_PRICE_TAG_SLUGS = [
    item.strip()
    for item in os.getenv("POLY_HISTORY_PRICE_TAG_SLUGS", "league-of-legends,dota-2").split(",")
    if item.strip()
]
POLYMARKET_HISTORY_PRICE_DAYS = int(os.getenv("POLY_HISTORY_PRICE_DAYS", "90"))
POLYMARKET_HISTORY_PRICE_EVENT_VOLUME_MIN = float(os.getenv("POLY_HISTORY_PRICE_EVENT_VOLUME_MIN", "50000"))
POLYMARKET_HISTORY_PRICE_CONDITION_VOLUME_MIN = float(os.getenv("POLY_HISTORY_PRICE_CONDITION_VOLUME_MIN", "10000"))
POLYMARKET_HISTORY_PRICE_FIDELITY = int(os.getenv("POLY_HISTORY_PRICE_FIDELITY", "1"))
POLYMARKET_HISTORY_PRICE_WINDOW_BEFORE_MINS = int(os.getenv("POLY_HISTORY_PRICE_WINDOW_BEFORE_MINS", "60"))
POLYMARKET_HISTORY_PRICE_WINDOW_AFTER_MINS = int(os.getenv("POLY_HISTORY_PRICE_WINDOW_AFTER_MINS", "60"))
POLYMARKET_HISTORY_PRICE_PAGE_LIMIT = int(os.getenv("POLY_HISTORY_PRICE_PAGE_LIMIT", "100"))
POLYMARKET_HISTORY_PRICE_MAX_PAGES = int(os.getenv("POLY_HISTORY_PRICE_MAX_PAGES", "20"))
POLYMARKET_HISTORY_PRICE_REQUEST_TIMEOUT = float(os.getenv("POLY_HISTORY_PRICE_REQUEST_TIMEOUT", "15"))
POLYMARKET_HISTORY_PRICE_TASK_RUN_TIMEOUT = float(os.getenv("POLY_HISTORY_PRICE_TASK_RUN_TIMEOUT", "900"))

# Polymarket 交易配置：默认关闭，避免误触真实下单
POLYMARKET_TRADING_ENABLED = os.getenv("POLYMARKET_TRADING_ENABLED", "0") == "1"
POLYMARKET_PRIVATE_KEY = os.getenv("POLYMARKET_PRIVATE_KEY", "")
POLYMARKET_WALLET_ADDRESS = os.getenv("POLYMARKET_WALLET_ADDRESS", "")
POLYMARKET_CHAIN_ID = int(os.getenv("POLYMARKET_CHAIN_ID", "137"))
# 你的 Polymarket Deposit Wallet / POLY_1271 账户需要签名类型 3
POLYMARKET_SIGNATURE_TYPE = int(os.getenv("POLYMARKET_SIGNATURE_TYPE", "3"))

# 邮箱配置：也可通过环境变量覆盖，多个收件人用英文逗号分隔
EMAIL_SMTP_HOST = os.getenv("POLY_EMAIL_SMTP_HOST", "smtp.qq.com")
EMAIL_SMTP_PORT = int(os.getenv("POLY_EMAIL_SMTP_PORT", "465"))
EMAIL_USE_SSL = os.getenv("POLY_EMAIL_USE_SSL", "1") != "0"
EMAIL_SENDER = os.getenv("POLY_EMAIL_SENDER", "310686540@qq.com")
EMAIL_AUTH_CODE = os.getenv("POLY_EMAIL_AUTH_CODE", "wzdoblkronsscajg")
EMAIL_RECIPIENTS = [
    item.strip()
    for item in os.getenv("POLY_EMAIL_RECIPIENTS", "310686540@qq.com").split(",")
    if item.strip()
]
