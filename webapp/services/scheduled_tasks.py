"""定时任务注册与运行轨迹管理。"""

import threading
import traceback
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from webapp.settings import FOLLOWED_POSITION_MONITOR_INTERVAL_MINS


@dataclass
class ScheduledTask:
    id: str
    name: str
    description: str
    interval_label: str
    enabled: bool
    runner: Callable[[], Dict[str, Any]]


class ScheduledTaskManager:
    """轻量定时任务 registry，统一处理手动执行与运行历史。"""

    def __init__(self, store, followed_position_monitor=None):
        self.store = store
        self.followed_position_monitor = followed_position_monitor
        self._tasks: Dict[str, ScheduledTask] = {}
        self._running: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._register_defaults()

    def _register_defaults(self):
        if self.followed_position_monitor:
            self.register(ScheduledTask(
                id="followed_position_monitor",
                name="关注账号持仓异常监控",
                description="每次遍历启用的关注账号，刷新持仓价值并判断是否需要发送异常变动邮件。",
                interval_label=f"每 {FOLLOWED_POSITION_MONITOR_INTERVAL_MINS} 分钟",
                enabled=bool(self.followed_position_monitor.enabled),
                runner=self.followed_position_monitor.run_once,
            ))

    def register(self, task: ScheduledTask):
        self._tasks[task.id] = task

    def list_tasks(self) -> List[Dict[str, Any]]:
        rows = []
        for task in self._tasks.values():
            latest = self.store.get_latest_scheduled_task_run(task.id)
            rows.append({
                "id": task.id,
                "name": task.name,
                "description": task.description,
                "interval_label": task.interval_label,
                "enabled": task.enabled,
                "running": task.id in self._running,
                "running_run_id": self._running.get(task.id),
                "last_run": latest,
            })
        return rows

    def get_task(self, task_id: str) -> Optional[ScheduledTask]:
        return self._tasks.get(task_id)

    def run_task_async(self, task_id: str, trigger_type: str = "manual") -> str:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("定时任务不存在")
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
