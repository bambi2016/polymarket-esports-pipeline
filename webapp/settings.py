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

# 是否启用定时采集（复用 apscheduler）
ENABLE_SCHEDULED_COLLECT = False
# 定时采集间隔（分钟），仅在 ENABLE_SCHEDULED_COLLECT=True 时生效
SCHEDULED_COLLECT_INTERVAL_MINS = 60
# 定时采集的数据源与游戏
SCHEDULED_COLLECT_SOURCES = ["tachio", "pandascore"]
SCHEDULED_COLLECT_GAMES = ["lol", "dota2", "cs2"]

# 关注账号持仓价值异常监控
ENABLE_FOLLOWED_POSITION_MONITOR = True
FOLLOWED_POSITION_MONITOR_INTERVAL_MINS = 30
# 触发阈值：abs(本次持仓价值 - 上次持仓价值) >= max_profit * 0.1
FOLLOWED_POSITION_ALERT_RATIO = 0.0000001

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
