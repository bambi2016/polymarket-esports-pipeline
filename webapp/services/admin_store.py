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