"""后台采集任务执行器

通过 subprocess 以独立子进程调用 scripts/collect_data.py CLI，
实现进程隔离 + 单例互斥 + 状态/历史写库。

设计要点：
- 同一时刻最多一个采集子进程（模块级单例互斥）
- 采集子进程崩溃/卡死不会拖垮 Web 服务
- Web 端可通过 stop_job 安全中断（terminate -> kill）
"""
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from webapp.services.admin_store import AdminStore

# 项目根目录
ROOT = Path(__file__).resolve().parents[2]

# 常用游戏/source 校验集合（与 collect_data.py 保持一致）
VALID_SOURCES = {"tachio", "pandascore", "gamma", "clob"}
VALID_GAMES = {"lol", "dota2", "cs2"}


class CollectorBusyError(Exception):
    """已有采集任务在运行"""
    pass


def _build_env() -> Dict[str, str]:
    """构建采集子进程环境：继承系统环境并确保 Key 可用"""
    env = dict(os.environ)
    # 若 Key 未设置，给出空值占位（采集脚本会报 401，而非崩溃）
    env.setdefault("TACHIO_API_KEY", "")
    env.setdefault("PANDASCORE_API_KEY", "")
    # 清理可能干扰子进程的沙箱 PATH 前缀，保证使用系统 python
    return env


class Collector:
    """采集任务控制器（进程级单例）"""

    def __init__(self, store: AdminStore, log=print):
        self.store = store
        self._log = log or (lambda *a, **k: None)
        # 后台探活线程（进程结束后回收状态）
        self._threads: dict = {}
        self._lock = threading.Lock()

    # ---- 状态查询 ----
    def status(self) -> Optional[Dict]:
        """返回当前正在运行的采集任务，无则返回 None"""
        running = self.store.get_running()
        if not running.get("job_id"):
            return None
        proc = running.get("proc")
        # 探活更新
        if proc is not None and proc.poll() is not None:
            self._finalize(running["job_id"], proc)
            return None
        return {
            "job_id": running["job_id"],
            "pid": running["pid"],
            "sources": running["sources"],
            "games": running["games"],
            "started_at": running["started_at"],
            "status": "running",
        }

    def is_busy(self) -> bool:
        return self.status() is not None

    # ---- 触发 ----
    def start_job(self, sources: List[str], games: List[str], dry_run: bool = False) -> str:
        for s in sources:
            if s not in VALID_SOURCES:
                raise ValueError(f"未知数据源: {s}")
        for g in games:
            if g not in VALID_GAMES:
                raise ValueError(f"未知游戏: {g}")

        if self.is_busy():
            cur = self.store.get_running()
            raise CollectorBusyError(f"已有采集任务在进行 (job={cur['job_id']})")

        # 落库
        job_id = self.store.create_job(sources, games, dry_run)

        # 构造 CLI 命令
        cmd = [sys.executable, "-m", "scripts.collect_data"]
        if len(sources) == len(VALID_SOURCES):
            cmd.append("--all")
        else:
            cmd += ["--sources"] + sources
        if len(games) != len(VALID_GAMES):
            cmd += ["--games"] + games
        if dry_run:
            cmd.append("--dry-run")

        self._log(f"[collector] start job {job_id}: {' '.join(cmd)}")
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=_build_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        # 更新内存 + DB（置 running）
        self.store.set_running(job_id, proc.pid, proc, sources, games)
        self.store.update_job(job_id, status="running", pid=proc.pid)

        # 后台探活线程
        t = threading.Thread(
            target=self._watch, args=(job_id, proc), daemon=True
        )
        self._threads[job_id] = t
        t.start()

        return job_id

    # ---- 停止 ----
    def stop_job(self, job_id: str) -> Optional[bool]:
        """中断采集子进程。成功返回 True，未找到返回 None"""
        running = self.store.get_running()
        if running.get("job_id") != job_id:
            return None
        proc = running.get("proc")
        if proc is None:
            return None
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            return True
        except Exception:
            return False

    # ---- 内部轮询回收 ----
    def _watch(self, job_id: str, proc: subprocess.Popen):
        output_lines = []
        for line in proc.stdout:
            output_lines.append(line.rstrip())
        retcode = proc.poll()  # stdout 读完 = 进程已结束
        self._finalize(job_id, proc, output_lines, retcode)
        self._threads.pop(job_id, None)

    def _finalize(self, job_id, proc, output_lines=None, retcode=None):
        if retcode is None:
            retcode = proc.poll()
        stdout_summary = None
        result_summary = None
        if output_lines:
            text = "\n".join(output_lines[-200:])
            stdout_summary = self._parse_stdout(text)
            result_summary = stdout_summary.get("results")
        status = "success" if retcode == 0 else "failed"
        self.store.update_job(
            job_id,
            status=status,
            exit_code=retcode,
            finished_at=datetime.now().isoformat(timespec="seconds"),
            stdout_summary=json_dumps(stdout_summary),
            result_summary=json_dumps(result_summary),
        )
        # 清空单例（仅当当前单例仍指向该 job）
        running = self.store.get_running()
        if running.get("job_id") == job_id:
            self.store.clear_running()
        self._log(f"[collector] job {job_id} finished: {status} (rc={retcode})")

    @staticmethod
    def _parse_stdout(text: str):
        """从采集脚本输出解析摘要 JSON"""
        m = re.search(r"采集摘要\s*(\{.*?\})\s*={2,}", text, re.DOTALL)
        if not m:
            return {"raw": text[-2000:]}
        try:
            import json
            return {"results": json.loads(m.group(1)), "raw": text[-1000:]}
        except (json.JSONDecodeError, Exception):
            return {"raw": text[-2000:]}


def json_dumps(obj) -> Optional[str]:
    if obj is None:
        return None
    try:
        import json
        return json.dumps(obj, ensure_ascii=False, default=str)
    except (TypeError, Exception):
        return None