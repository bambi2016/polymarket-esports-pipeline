"""Web 后台管理系统配置"""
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