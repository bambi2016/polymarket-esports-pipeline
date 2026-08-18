"""后台管理系统 - 采集任务历史存储

独立 SQLite 库 (data/admin.db)，与管线主库解耦，仅保存 Web 后台的
采集任务执行历史，避免与采集子进程写同一文件造成锁竞争。
"""
import sqlite3
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# 模块级当前任务状态（内存态）
_running = {
    "job_id": None,
    "pid": None,
    "proc": None,
    "sources": None,
    "games": None,
    "started_at": None,
}


class AdminStore:
    """采集任务历史表管理"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _get_conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self):
        conn = self._get_conn()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS collect_jobs (
                    id TEXT PRIMARY KEY,
                    sources TEXT,
                    games TEXT,
                    params_json TEXT,
                    status TEXT DEFAULT 'pending',
                    pid INTEGER,
                    exit_code INTEGER,
                    started_at TEXT,
                    finished_at TEXT,
                    stdout_summary TEXT,
                    result_summary TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_task_runs (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    task_name TEXT,
                    trigger_type TEXT,
                    status TEXT DEFAULT 'running',
                    started_at TEXT,
                    finished_at TEXT,
                    duration_ms INTEGER,
                    result_json TEXT,
                    error_msg TEXT,
                    trace_text TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_scheduled_task_runs_task_time
                ON scheduled_task_runs(task_id, created_at DESC)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_task_configs (
                    task_id TEXT PRIMARY KEY,
                    cron_expr TEXT NOT NULL,
                    enabled INTEGER DEFAULT 1,
                    updated_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT
                )
            """)
            conn.commit()
        finally:
            conn.close()

    # ---- 任务记录操作 ----
    def create_job(self, sources: List[str], games: List[str], dry_run: bool,
                   extra: Optional[Dict[str, Any]] = None) -> str:
        job_id = uuid.uuid4().hex[:12]
        params = {"dry_run": dry_run}
        if extra:
            params.update(extra)
        row = (
            job_id,
            json.dumps(sources, ensure_ascii=False),
            json.dumps(games, ensure_ascii=False),
            json.dumps(params, ensure_ascii=False),
            "pending", None, None,
            datetime.now().isoformat(timespec="seconds"),
            None, None, None,
        )
        conn = self._get_conn()
        try:
            conn.execute(
                "INSERT INTO collect_jobs (id, sources, games, params_json, status,"
                " pid, exit_code, started_at, finished_at, stdout_summary, result_summary)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            conn.commit()
        finally:
            conn.close()
        return job_id

    def update_job(self, job_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        conn = self._get_conn()
        try:
            conn.execute(f"UPDATE collect_jobs SET {cols} WHERE id = ?", vals)
            conn.commit()
        finally:
            conn.close()

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.execute("SELECT * FROM collect_jobs WHERE id = ?", (job_id,))
            row = cur.fetchone()
            return self._decode(row) if row else None
        finally:
            conn.close()

    def list_jobs(self, limit: int = 20, offset: int = 0) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT * FROM collect_jobs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
            return [self._decode(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def count_by_status(self) -> Dict[str, int]:
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT status, COUNT(*) AS c FROM collect_jobs GROUP BY status"
            )
            out = {}
            for r in cur.fetchall():
                out[r["status"]] = r["c"]
            return out
        finally:
            conn.close()

    def total_jobs(self) -> int:
        conn = self._get_conn()
        try:
            cur = conn.execute("SELECT COUNT(*) AS c FROM collect_jobs")
            row = cur.fetchone()
            return row["c"] if row else 0
        finally:
            conn.close()

    # ---- 定时任务运行轨迹 ----
    def create_scheduled_task_run(self, task_id: str, task_name: str,
                                  trigger_type: str = "manual") -> str:
        run_id = uuid.uuid4().hex[:12]
        now = datetime.now().isoformat(timespec="seconds")
        conn = self._get_conn()
        try:
            conn.execute(
                "INSERT INTO scheduled_task_runs "
                "(id, task_id, task_name, trigger_type, status, started_at, trace_text) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    task_id,
                    task_name,
                    trigger_type,
                    "running",
                    now,
                    f"[{now}] 任务开始，触发方式：{trigger_type}",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return run_id

    def finish_scheduled_task_run(self, run_id: str, status: str,
                                  result: Optional[Dict[str, Any]] = None,
                                  error_msg: str = "",
                                  trace_lines: Optional[List[str]] = None) -> None:
        finished_at = datetime.now().isoformat(timespec="seconds")
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT started_at, trace_text FROM scheduled_task_runs WHERE id = ?",
                (run_id,),
            )
            row = cur.fetchone()
            started_at = row["started_at"] if row else finished_at
            duration_ms = None
            try:
                start_dt = datetime.fromisoformat(started_at)
                finish_dt = datetime.fromisoformat(finished_at)
                duration_ms = int((finish_dt - start_dt).total_seconds() * 1000)
            except (TypeError, ValueError):
                pass

            trace = row["trace_text"] if row and row["trace_text"] else ""
            extra_lines = trace_lines or []
            extra_lines.append(f"[{finished_at}] 任务结束，状态：{status}")
            if error_msg:
                extra_lines.append(f"[{finished_at}] 错误：{error_msg}")
            if result:
                extra_lines.append(
                    f"[{finished_at}] 结果："
                    + json.dumps(result, ensure_ascii=False)
                )
            if extra_lines:
                trace = (trace + "\n" if trace else "") + "\n".join(extra_lines)

            conn.execute(
                "UPDATE scheduled_task_runs SET status = ?, finished_at = ?, "
                "duration_ms = ?, result_json = ?, error_msg = ?, trace_text = ? "
                "WHERE id = ?",
                (
                    status,
                    finished_at,
                    duration_ms,
                    json.dumps(result or {}, ensure_ascii=False),
                    error_msg,
                    trace,
                    run_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def get_scheduled_task_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT * FROM scheduled_task_runs WHERE id = ?",
                (run_id,),
            )
            row = cur.fetchone()
            return self._decode_scheduled_task_run(row) if row else None
        finally:
            conn.close()

    def list_scheduled_task_runs(self, task_id: str = "", limit: int = 20,
                                 offset: int = 0, result_keyword: str = "") -> List[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            limit = max(1, min(int(limit or 20), 300))
            offset = max(0, int(offset or 0))
            conditions = []
            params: list = []
            if task_id:
                conditions.append("task_id = ?")
                params.append(task_id)
            if result_keyword:
                conditions.append("COALESCE(result_json, '') LIKE ?")
                params.append(f"%{result_keyword}%")
            where_sql = " WHERE " + " AND ".join(conditions) if conditions else ""
            params.extend([limit, offset])
            cur = conn.execute(
                "SELECT * FROM scheduled_task_runs"
                f"{where_sql} "
                "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(params),
            )
            return [self._decode_scheduled_task_run(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def total_scheduled_task_runs(self, task_id: str = "", result_keyword: str = "") -> int:
        conn = self._get_conn()
        try:
            conditions = []
            params: list = []
            if task_id:
                conditions.append("task_id = ?")
                params.append(task_id)
            if result_keyword:
                conditions.append("COALESCE(result_json, '') LIKE ?")
                params.append(f"%{result_keyword}%")
            where_sql = " WHERE " + " AND ".join(conditions) if conditions else ""
            cur = conn.execute(
                f"SELECT COUNT(*) AS c FROM scheduled_task_runs{where_sql}",
                tuple(params),
            )
            row = cur.fetchone()
            return row["c"] if row else 0
        finally:
            conn.close()

    def get_latest_scheduled_task_run(self, task_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT * FROM scheduled_task_runs WHERE task_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            )
            row = cur.fetchone()
            return self._decode_scheduled_task_run(row) if row else None
        finally:
            conn.close()

    # ---- 定时任务配置 ----
    def ensure_scheduled_task_config(self, task_id: str, cron_expr: str,
                                     enabled: bool = True) -> Dict[str, Any]:
        conn = self._get_conn()
        now = datetime.now().isoformat(timespec="seconds")
        try:
            conn.execute(
                "INSERT OR IGNORE INTO scheduled_task_configs "
                "(task_id, cron_expr, enabled, updated_at) VALUES (?,?,?,?)",
                (task_id, cron_expr, 1 if enabled else 0, now),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_scheduled_task_config(task_id) or {
            "task_id": task_id,
            "cron_expr": cron_expr,
            "enabled": bool(enabled),
            "updated_at": now,
        }

    def update_scheduled_task_config(self, task_id: str, cron_expr: str,
                                     enabled: bool) -> Dict[str, Any]:
        now = datetime.now().isoformat(timespec="seconds")
        conn = self._get_conn()
        try:
            conn.execute(
                "INSERT INTO scheduled_task_configs "
                "(task_id, cron_expr, enabled, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "cron_expr = excluded.cron_expr, "
                "enabled = excluded.enabled, "
                "updated_at = excluded.updated_at",
                (task_id, cron_expr, 1 if enabled else 0, now),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_scheduled_task_config(task_id)

    def get_scheduled_task_config(self, task_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        try:
            cur = conn.execute(
                "SELECT * FROM scheduled_task_configs WHERE task_id = ?",
                (task_id,),
            )
            row = cur.fetchone()
            return self._decode_scheduled_task_config(row) if row else None
        finally:
            conn.close()

    def get_app_setting(self, key: str, default: str = "") -> str:
        conn = self._get_conn()
        try:
            cur = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,))
            row = cur.fetchone()
            return str(row["value"]) if row and row["value"] is not None else default
        finally:
            conn.close()

    def set_app_setting(self, key: str, value: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        conn = self._get_conn()
        try:
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value = excluded.value, updated_at = excluded.updated_at",
                (key, value, now),
            )
            conn.commit()
        finally:
            conn.close()

    def get_scheduled_tasks_global_enabled(self) -> bool:
        return self.get_app_setting("scheduled_tasks.global_enabled", "1") != "0"

    def set_scheduled_tasks_global_enabled(self, enabled: bool) -> bool:
        self.set_app_setting("scheduled_tasks.global_enabled", "1" if enabled else "0")
        return bool(enabled)

    @staticmethod
    def _decode(row: sqlite3.Row) -> Dict[str, Any]:
        if row is None:
            return None
        d = dict(row)
        for key in ("sources", "games"):
            try:
                if d.get(key):
                    d[key] = json.loads(d[key])
            except (json.JSONDecodeError, TypeError):
                pass
        for key in ("result_summary", "stdout_summary"):
            try:
                if d.get(key) and d[key] not in ("None", None):
                    d[key] = json.loads(d[key])
            except (json.JSONDecodeError, TypeError):
                pass
        try:
            if d.get("params_json"):
                d["params"] = json.loads(d["params_json"])
        except (json.JSONDecodeError, TypeError):
            d["params"] = {}
        return d

    @staticmethod
    def _decode_scheduled_task_run(row: sqlite3.Row) -> Dict[str, Any]:
        if row is None:
            return None
        d = dict(row)
        try:
            if d.get("result_json"):
                d["result"] = json.loads(d["result_json"])
            else:
                d["result"] = {}
        except (json.JSONDecodeError, TypeError):
            d["result"] = {}
        return d

    @staticmethod
    def _decode_scheduled_task_config(row: sqlite3.Row) -> Dict[str, Any]:
        if row is None:
            return None
        d = dict(row)
        d["enabled"] = bool(d.get("enabled"))
        return d

    # ---- 内存单例状态操作（用于当前正在运行的任务）----
    @staticmethod
    def set_running(job_id: Optional[str], pid: Optional[int],
                    proc: Any = None, sources: Optional[list] = None,
                    games: Optional[list] = None) -> None:
        _running["job_id"] = job_id
        _running["pid"] = pid
        _running["proc"] = proc
        _running["sources"] = sources
        _running["games"] = games
        _running["started_at"] = datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def get_running() -> Dict[str, Any]:
        return {
            "job_id": _running["job_id"],
            "pid": _running["pid"],
            "proc": _running["proc"],
            "sources": _running["sources"],
            "games": _running["games"],
            "started_at": _running["started_at"],
        }

    @staticmethod
    def clear_running() -> None:
        for k in _running:
            _running[k] = None
