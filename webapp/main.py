"""Polymarket 电竞数据管线 - Web 后台管理系统入口"""
import sys
import os
from pathlib import Path
from contextlib import asynccontextmanager

# 确保项目根目录在 sys.path 中
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

# ── 配置 ────────────────────────────────────────────────────────────────
from webapp.settings import (
    HOST,
    PORT,
    DB_PATH,
    ADMIN_DB_PATH,
    STATIC_DIR,
    TEMPLATES_DIR,
)

# ── 服务层 ──────────────────────────────────────────────────────────────
from webapp.services.stats import StatsService
from webapp.services.admin_store import AdminStore
from webapp.jobs.collector import Collector

# ── 路由 ────────────────────────────────────────────────────────────────
from webapp.routers import dashboard, collect, hotdata


# ── Jinja2 模板引擎 ─────────────────────────────────────────────────────
def _build_templates() -> Jinja2Templates:
    return Jinja2Templates(directory=str(TEMPLATES_DIR))


# ── 依赖容器 ────────────────────────────────────────────────────────────
class AppContainer:
    """应用级单例容器，在 lifespan 中初始化"""

    def __init__(self):
        self.stats_service: StatsService = None
        self.admin_store: AdminStore = None
        self.collector: Collector = None
        self.templates: Jinja2Templates = None


container = AppContainer()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭钩子"""
    # ── 启动时 ──
    # 备选：如果 DB_PATH 是空字符串或 None，尝试自动发现
    db_path = DB_PATH or _auto_discover_db()

    container.stats_service = StatsService(db_path=db_path)
    container.admin_store = AdminStore(db_path=ADMIN_DB_PATH)
    container.collector = Collector(store=container.admin_store)
    container.templates = _build_templates()

    # 注入到各路由模块
    # dashboard.init 签名: (stats, store, collector, templates)
    dashboard.init(container.stats_service, container.admin_store, container.collector, container.templates)
    collect.init(container.templates, container.admin_store, container.collector)
    hotdata.init(container.templates, container.stats_service)

    yield
    # ── 关闭时 ──
    # 如果有关联连接，在这里关闭


def _auto_discover_db() -> str:
    """自动发现管线主库"""
    candidates = [
        _project_root / "data" / "polymarket_esports.db",
        _project_root / "polymarket_esports.db",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    # 默认路径
    return str(candidates[0])


# ── FastAPI 应用 ────────────────────────────────────────────────────────
app = FastAPI(
    title="Polymarket 电竞数据后台",
    description="采集任务管理 & 数据统计仪表盘",
    version="1.0.0",
    lifespan=lifespan,
)

# 挂载静态文件
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# 注册路由
app.include_router(dashboard.router)
app.include_router(collect.router)
app.include_router(hotdata.router)


# ── 入口 ────────────────────────────────────────────────────────────────
def main():
    import uvicorn
    uvicorn.run(
        "webapp.main:app",
        host=HOST,
        port=PORT,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()