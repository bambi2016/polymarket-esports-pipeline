"""定时任务注册与运行轨迹管理。"""

import threading
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from apscheduler.triggers.cron import CronTrigger
from .contracts import TaskConfig
from zoneinfo import ZoneInfo

from webapp.settings import (
    FOLLOWED_POSITION_MONITOR_INTERVAL_MINS,
    POLYMARKET_CONNECTIVITY_CHECK_INTERVAL_MINS,
    POLYMARKET_MARKET_EVENTS_INTERVAL_MINS,
    POLYMARKET_MARKET_VOLUME_INTERVAL_MINS,
    POLYMARKET_REALTIME_PRICE_MONITOR_INTERVAL_MINS,
    POSITIONS_TRADE_SYNC_INTERVAL_MINS,
)


@dataclass
class ScheduledTask:
    """注册任务的定义和执行入口。"""
    id: str  # 任务唯一标识
    name: str  # 展示名称
    description: str  # 任务说明
    default_cron: str  # 默认调度表达式
    enabled: bool  # 默认启用状态
    runner: Callable[[], Dict[str, Any]]  # 执行入口，返回动态任务指标


def _interval_minutes_to_cron(minutes: int) -> str:
    minutes = max(1, int(minutes or 30))
    if minutes < 60:
        return f"*/{minutes} * * * *"
    if minutes % 1440 == 0:
        return "0 0 * * *"
    if minutes % 60 == 0:
        return f"0 */{max(1, minutes // 60)} * * *"
    return "*/30 * * * *"


class ScheduledTaskManager:
    """轻量定时任务 registry，统一处理手动执行与运行历史。"""

    def __init__(self, store, followed_position_monitor=None):
        self.store = store
        self.followed_position_monitor = followed_position_monitor
        self._tasks: Dict[str, ScheduledTask] = {}
        self._running: Dict[str, str] = {}
        self._next_fire_at: Dict[str, datetime] = {}
        self._scheduler_thread = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._register_defaults()

    def _register_defaults(self):
        self.register(ScheduledTask(
            id="leaderboard_tracker_daily_refresh",
            name="热门跟单账号追踪每日刷新",
            description="每天 08:00 北京时间执行跟单账号追踪数据采集，先删除当天数据再重新写入（日排名前40/周排名前100/月排名前150），确保每日数据完整准确。",
            default_cron="0 8 * * *",
            enabled=True,
            runner=self._run_leaderboard_tracker_daily_refresh,
        ))
        self.register(ScheduledTask(
            id="leaderboard_user_history_sync",
            name="跟单追踪账号历史activity数据同步",
            description="每天 09:00 使用 10 个线程同步排行榜用户；Activity 同时更新仓位与小时现金流聚合并生成本地 ROI 快照，历史最多处理10万条，结束持仓最多保留2万条。",
            default_cron="0 9 * * *",
            enabled=True,
            runner=self._run_leaderboard_user_history_sync,
        ))
        self.register(ScheduledTask(
            id="polymarket_connectivity_check",
            name="Polymarket 网络联通性检查",
            description="定时请求 Polymarket user-stats 接口，检查当前服务与 Polymarket 数据接口的网络联通性。",
            default_cron=f"*/{POLYMARKET_CONNECTIVITY_CHECK_INTERVAL_MINS} * * * *",
            enabled=True,
            runner=self._run_polymarket_connectivity_check,
        ))
        self.register(ScheduledTask(
            id="followed_accounts_refresh",
            name="关注账号每日刷新",
            description="每天 18 点遍历所有关注账号，逐个执行关注账号刷新接口，更新账号展示信息与刷新时间。",
            default_cron="0 18 * * *",
            enabled=True,
            runner=self._run_followed_accounts_refresh,
        ))
        self.register(ScheduledTask(
            id="leaderboard_pnl_sync",
            name="排行榜用户盈亏曲线同步",
            description="每 5 天（每月 1/6/11/16/21/26/31 日 08:00 北京时间）从 Polymarket 月榜按交易量拉取前 10000 个用户，批量更新其盈亏曲线与画像指标（10 线程并发）。",
            default_cron="0 8 */5 * *",
            enabled=True,
            runner=self._run_leaderboard_pnl_sync,
        ))
        self.register(ScheduledTask(
            id="positions_trade_sync",
            name="持仓交易历史同步",
            description="每小时同步当前钱包的 Polymarket 成交历史，去重后校准本地交易历史和我的持仓。",
            default_cron=f"0 */{max(1, POSITIONS_TRADE_SYNC_INTERVAL_MINS // 60)} * * *" if POSITIONS_TRADE_SYNC_INTERVAL_MINS >= 60 else f"*/{POSITIONS_TRADE_SYNC_INTERVAL_MINS} * * * *",
            enabled=True,
            runner=self._run_positions_trade_sync,
        ))
        self.register(ScheduledTask(
            id="market_events_refresh",
            name="市场事件刷新",
            description="按配置的 Polymarket 体育/电竞 tag_slug 定时抓取事件核心信息，去重保存到市场管理。",
            default_cron=_interval_minutes_to_cron(POLYMARKET_MARKET_EVENTS_INTERVAL_MINS),
            enabled=True,
            runner=self._run_market_events_refresh,
        ))
        self.register(ScheduledTask(
            id="market_event_volume_refresh",
            name="未开始事件交易量刷新",
            description="每小时更新市场管理中未开始事件的累计交易量、24小时交易量、流动性等字段。",
            default_cron=_interval_minutes_to_cron(POLYMARKET_MARKET_VOLUME_INTERVAL_MINS),
            enabled=True,
            runner=self._run_market_event_volume_refresh,
        ))
        self.register(ScheduledTask(
            id="realtime_price_monitor",
            name="实时价格曲线监控",
            description="按配置的电竞 tag 定时抓取即将开始/正在进行的赛事，监控热门 conditionId 的分钟级价格变化并发送邮件告警。",
            default_cron=_interval_minutes_to_cron(POLYMARKET_REALTIME_PRICE_MONITOR_INTERVAL_MINS),
            enabled=True,
            runner=self._run_realtime_price_monitor,
        ))
        if self.followed_position_monitor:
            self.register(ScheduledTask(
                id="followed_position_monitor",
                name="关注账号持仓异常监控",
                description="每次遍历启用的关注账号，刷新持仓价值并判断是否需要发送异常变动邮件。",
                default_cron=f"*/{FOLLOWED_POSITION_MONITOR_INTERVAL_MINS} * * * *",
                enabled=bool(self.followed_position_monitor.enabled),
                runner=self.followed_position_monitor.run_once,
            ))

    @staticmethod
    def _run_leaderboard_tracker_refresh() -> Dict[str, Any]:
        from webapp.routers.leaderboard_tracker import run_leaderboard_tracker_refresh_once

        result = run_leaderboard_tracker_refresh_once(
            top_n_day=40,
            top_n_week=100,
            top_n_month=150,
        )
        if result.get("status") == "busy":
            return result
        output = {**result}
        output["status"] = "ok" if result.get("success") else "error"
        return output

    @staticmethod
    def _run_leaderboard_tracker_daily_refresh() -> Dict[str, Any]:
        from webapp.routers.leaderboard_tracker import run_leaderboard_tracker_daily_refresh

        result = run_leaderboard_tracker_daily_refresh()
        if result.get("status") == "busy":
            return result
        output = {**result}
        if int(result.get("total_candidates", 0)) == 0:
            # 采集到 0 个候选 = 数据源异常（API 不可达/限流/全被过滤），
            # 标记 warning 而非 success，便于在任务列表第一时间发现，避免静默失败。
            output["status"] = "warning"
        else:
            output["status"] = "ok" if result.get("success") else "error"
        return output

    @staticmethod
    def _run_leaderboard_user_history_sync() -> Dict[str, Any]:
        from webapp.jobs.leaderboard_user_history_sync import sync_leaderboard_user_histories

        return sync_leaderboard_user_histories()

    @staticmethod
    def _run_polymarket_connectivity_check() -> Dict[str, Any]:
        from webapp.jobs.polymarket_connectivity import check_polymarket_connectivity

        return check_polymarket_connectivity()

    @staticmethod
    def _run_positions_trade_sync() -> Dict[str, Any]:
        from webapp.jobs.positions_trade_sync import sync_positions_trade_history

        return sync_positions_trade_history()

    @staticmethod
    def _run_leaderboard_pnl_sync() -> Dict[str, Any]:
        from webapp.jobs.leaderboard_pnl_sync import sync_leaderboard_pnl

        return sync_leaderboard_pnl()

    @staticmethod
    def _run_followed_accounts_refresh() -> Dict[str, Any]:
        from webapp.jobs.followed_accounts_refresh import refresh_all_followed_accounts

        return refresh_all_followed_accounts()

    @staticmethod
    def _run_market_events_refresh() -> Dict[str, Any]:
        from webapp.jobs.market_events import refresh_market_events

        return refresh_market_events()

    @staticmethod
    def _run_market_event_volume_refresh() -> Dict[str, Any]:
        from webapp.jobs.market_events import refresh_not_started_event_volumes

        return refresh_not_started_event_volumes()

    @staticmethod
    def _run_realtime_price_monitor() -> Dict[str, Any]:
        from webapp.jobs.realtime_price_monitor import run_realtime_price_monitor_once

        return run_realtime_price_monitor_once()

    def register(self, task: ScheduledTask):
        self._tasks[task.id] = task
        self.store.ensure_scheduled_task_config(
            task_id=task.id,
            cron_expr=task.default_cron,
            enabled=task.enabled,
        )
        self._reset_next_fire(task.id)

    def start(self):
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._stop_event.clear()
        self._scheduler_thread = threading.Thread(target=self._scheduler_loop, daemon=True)
        self._scheduler_thread.start()

    def stop(self):
        self._stop_event.set()
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=5)

    def list_tasks(self) -> List[Dict[str, Any]]:
        rows = []
        global_enabled = self.global_enabled
        for task in self._tasks.values():
            config = self.get_task_config(task.id)
            latest = self.store.get_latest_scheduled_task_run(task.id)
            cron_error = self.validate_cron(config.cron_expr)
            next_run_at = None
            if global_enabled and config.enabled and not cron_error:
                next_dt = self._next_fire_at.get(task.id) or self._compute_next_fire(config.cron_expr)
                next_run_at = next_dt.isoformat(timespec="seconds") if next_dt else None
            rows.append({
                "id": task.id,
                "name": task.name,
                "description": task.description,
                "cron_expr": config.cron_expr,
                "enabled": config.enabled,
                "global_enabled": global_enabled,
                "cron_error": cron_error,
                "next_run_at": next_run_at,
                "running": task.id in self._running,
                "running_run_id": self._running.get(task.id),
                "last_run": latest,
            })
        return rows

    def get_task(self, task_id: str) -> Optional[ScheduledTask]:
        return self._tasks.get(task_id)

    @property
    def global_enabled(self) -> bool:
        return self.store.get_scheduled_tasks_global_enabled()

    def set_global_enabled(self, enabled: bool) -> bool:
        value = self.store.set_scheduled_tasks_global_enabled(enabled)
        self._reset_all_next_fire()
        return value

    def get_task_config(self, task_id: str) -> TaskConfig:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
        return TaskConfig(**self.store.ensure_scheduled_task_config(
            task_id=task.id,
            cron_expr=task.default_cron,
            enabled=task.enabled,
        ))

    def update_task_config(self, task_id: str, cron_expr: str, enabled: bool) -> TaskConfig:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
        cron_expr = " ".join(str(cron_expr or "").split())
        error = self.validate_cron(cron_expr)
        if error:
            raise ValueError(error)
        config = self.store.update_scheduled_task_config(
            task_id=task_id,
            cron_expr=cron_expr,
            enabled=enabled,
        )
        self._reset_next_fire(task_id)
        return TaskConfig(**config)

    @staticmethod
    def validate_cron(cron_expr: str) -> str:
        cron_expr = " ".join(str(cron_expr or "").split())
        if not cron_expr:
            return "cron 表达式不能为空"
        try:
            CronTrigger.from_crontab(cron_expr)
            return ""
        except Exception as exc:
            return f"cron 表达式无效：{exc}"

    def run_task_async(self, task_id: str, trigger_type: str = "manual") -> str:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
        self._assert_can_run(task_id)
        with self._lock:
            if task_id in self._running:
                raise RuntimeError("该定时任务正在运行中")
            run_id = self.store.create_scheduled_task_run(
                task_id=task.id,
                task_name=task.name,
                trigger_type=trigger_type,
            )
            self._running[task_id] = run_id

        thread = threading.Thread(
            target=self._execute_run,
            args=(task, run_id),
            daemon=True,
        )
        thread.start()
        return run_id

    def run_task_sync(self, task_id: str, trigger_type: str = "scheduled") -> Dict[str, Any]:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
        self._assert_can_run(task_id)
        with self._lock:
            if task_id in self._running:
                return {"status": "busy", "run_id": self._running[task_id]}
            run_id = self.store.create_scheduled_task_run(
                task_id=task.id,
                task_name=task.name,
                trigger_type=trigger_type,
            )
            self._running[task_id] = run_id
        self._execute_run(task, run_id)
        return self.store.get_scheduled_task_run(run_id) or {"id": run_id}

    def _execute_run(self, task: ScheduledTask, run_id: str):
        trace_lines = [
            f"[{datetime.now().isoformat(timespec='seconds')}] 执行器已启动",
        ]
        status = "success"
        result: Dict[str, Any] = {}
        error_msg = ""
        try:
            result = task.runner() or {}
            if result.get("status") == "busy":
                status = "skipped"
            elif result.get("status") not in (None, "ok"):
                status = "warning"
            trace_lines.append(
                f"[{datetime.now().isoformat(timespec='seconds')}] "
                f"任务返回：{result}"
            )
        except Exception as exc:
            status = "failed"
            error_msg = str(exc)
            trace_lines.append(traceback.format_exc())
        finally:
            self.store.finish_scheduled_task_run(
                run_id=run_id,
                status=status,
                result=result,
                error_msg=error_msg,
                trace_lines=trace_lines,
            )
            with self._lock:
                if self._running.get(task.id) == run_id:
                    self._running.pop(task.id, None)

    def _assert_can_run(self, task_id: str):
        if not self.global_enabled:
            raise RuntimeError("全局定时任务开关已关闭")
        config = self.get_task_config(task_id)
        if not config.enabled:
            raise RuntimeError("该定时任务已停用")
        error = self.validate_cron(config.cron_expr)
        if error:
            raise ValueError(error)

    def _scheduler_loop(self):
        while not self._stop_event.is_set():
            try:
                self._tick_scheduler()
            except Exception:
                traceback.print_exc()
            self._stop_event.wait(10)

    def _tick_scheduler(self):
        if not self.global_enabled:
            return
        for task_id in list(self._tasks.keys()):
            task = self.get_task(task_id)
            config = self.get_task_config(task_id)
            if not task or not config.enabled or self.validate_cron(config.cron_expr):
                continue
            next_fire = self._next_fire_at.get(task_id)
            now = datetime.now(next_fire.tzinfo) if next_fire and next_fire.tzinfo else datetime.now()
            if next_fire is None:
                next_fire = self._compute_next_fire(config.cron_expr, now)
                if next_fire:
                    self._next_fire_at[task_id] = next_fire
            if next_fire and now >= next_fire:
                self.run_task_async(task_id=task_id, trigger_type="scheduled")
                self._next_fire_at[task_id] = self._compute_next_fire(
                    config.cron_expr,
                    now + timedelta(seconds=1),
                )

    def _reset_all_next_fire(self):
        for task_id in self._tasks:
            self._reset_next_fire(task_id)

    def _reset_next_fire(self, task_id: str):
        try:
            config = self.get_task_config(task_id)
            next_fire = self._compute_next_fire(config.cron_expr)
            if next_fire:
                self._next_fire_at[task_id] = next_fire
            else:
                self._next_fire_at.pop(task_id, None)
        except Exception:
            self._next_fire_at.pop(task_id, None)

    @staticmethod
    def _compute_next_fire(cron_expr: str, now: Optional[datetime] = None) -> Optional[datetime]:
        # 所有业务 cron 以北京时间解释，避免服务器时区影响 08:00 触发。
        trigger = CronTrigger.from_crontab(cron_expr, timezone=ZoneInfo("Asia/Shanghai"))
        if now is None:
            now = datetime.now(trigger.timezone)
        elif trigger.timezone and now.tzinfo is None:
            now = now.astimezone(trigger.timezone)
        return trigger.get_next_fire_time(None, now)
