"""Polymarket 电竞数据管线 - Web 后台管理系统入口"""
import sys
from pathlib import Path
from contextlib import asynccontextmanager

# 确保项目根目录在 sys.path 中
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

import traceback

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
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
from webapp.services.scheduled_tasks import ScheduledTaskManager
from webapp.jobs.followed_position_monitor import FollowedPositionMonitor

# ── 路由 ────────────────────────────────────────────────────────────────
from webapp.routers import account_score, leaderboard_tracker, market_management, pnl_curves, positions_management, scheduled_tasks, trading, user_diagnostic
from src.utils.database import Database


# ── Jinja2 模板引擎 ─────────────────────────────────────────────────────
def _build_templates() -> Jinja2Templates:
    return Jinja2Templates(directory=str(TEMPLATES_DIR))


# ── 依赖容器 ────────────────────────────────────────────────────────────
class AppContainer:
    """应用级单例容器，在 lifespan 中初始化"""

    def __init__(self):
        self.stats_service: StatsService = None
        self.admin_store: AdminStore = None
        self.followed_position_monitor: FollowedPositionMonitor = None
        self.scheduled_task_manager: ScheduledTaskManager = None
        self.templates: Jinja2Templates = None


container = AppContainer()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭钩子"""
    # ── 启动时 ──
    # 备选：如果 DB_PATH 是空字符串或 None，尝试自动发现
    db_path = DB_PATH or _auto_discover_db()
    Database(db_path=str(db_path))

    container.stats_service = StatsService(db_path=db_path)
    container.admin_store = AdminStore(db_path=ADMIN_DB_PATH)
    container.followed_position_monitor = FollowedPositionMonitor(db_path=db_path)
    container.scheduled_task_manager = ScheduledTaskManager(
        store=container.admin_store,
        followed_position_monitor=container.followed_position_monitor,
    )
    container.followed_position_monitor.set_run_dispatcher(
        lambda: container.scheduled_task_manager.run_task_sync(
            "followed_position_monitor",
            trigger_type="scheduled",
        )
    )
    container.templates = _build_templates()

    # 注入到各路由模块
    leaderboard_tracker.init(
        container.templates,
        container.stats_service,
        container.admin_store,
    )
    market_management.init(container.templates)
    positions_management.init(container.templates)
    scheduled_tasks.init(container.scheduled_task_manager, container.templates)
    user_diagnostic.init(container.templates)
    trading.init()
    container.scheduled_task_manager.start()

    try:
        yield
    finally:
        # ── 关闭时 ──
        if container.scheduled_task_manager:
            container.scheduled_task_manager.stop()
        if container.followed_position_monitor:
            container.followed_position_monitor.stop()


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
    title="Polymarket 数据后台",
    description="跟单追踪、关注账号与定时任务管理",
    version="1.0.0",
    lifespan=lifespan,
)

# 挂载静态文件
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── 全局异常中间件 ─────────────────────────────────────────────────────
# 捕获所有未处理的异常，完整打印堆栈到终端，便于排查 500 错误
@app.middleware("http")
async def catch_exceptions(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception:
        # 打印完整堆栈到终端
        traceback.print_exc()
        # 返回 JSON 错误，带完整堆栈便于接口排查
        return JSONResponse(
            status_code=500,
            content={
                "detail": "Internal Server Error",
                "error": traceback.format_exc(),
            },
        )


# 注册路由
app.include_router(leaderboard_tracker.router)
app.include_router(pnl_curves.router)
app.include_router(account_score.router)
app.include_router(market_management.router)
app.include_router(positions_management.router)
app.include_router(scheduled_tasks.router)
app.include_router(trading.router)
app.include_router(user_diagnostic.router)


# ── 请求体校验异常处理器（捕获 422/400 校验失败）────────────────────
# 请求体校验失败的异常由 FastAPI/Starlette 内部处理，不会经过上面的
# @app.middleware("http") 的 except Exception。这里单独注册处理器，
# 把完整的校验错误（字段、类型、原因）打印到终端，避免"只报 400 无堆栈"。
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    print("\n[request-validation-error] " + request.method + " " + request.url.path)
    traceback.print_exc()
    return JSONResponse(
        status_code=422,
        content={
            "detail": "请求参数校验失败",
            "errors": exc.errors(),
        },
    )


# ── 入口 ────────────────────────────────────────────────────────────────
def main():
    import uvicorn
    # 同步 def 路由在 anyio 默认线程池执行（默认仅 40 线程）。
    # 外部请求慢/代理排队时，40 个挂起请求就能占满线程池，
    # 导致连纯查库接口都排队无响应。这里调大到 200。
    try:
        import anyio
        anyio.to_thread.current_default_thread_limiter().total_tokens = 200
    except Exception:
        pass
    uvicorn.run(
        "webapp.main:app",
        host=HOST,
        port=PORT,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
