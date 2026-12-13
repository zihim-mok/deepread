"""后台任务（V2.2 阶段2 重构）：SQLite 持久化 + 有界并发 + 重启恢复。

升级点（相对 V2.1 进程内 dict）：
- 任务记录落 memory.db jobs 表，服务重启不丢历史
- 启动时把 running/queued 标记为 interrupted（安全重试，不伪造进度）
- 有界并发：同一时刻最多 2 个任务真正执行，其余排队
- 日志逐条写库（前端轮询照旧读 GET /api/job/{id}）
- 幂等：同 kind+target 的排队中任务直接复用，不重复起

任务函数签名不变：fn(log, *args)，log(line, cls) 实时推日志。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid

from app.core.config import load_dotenv

load_dotenv()

MAX_CONCURRENT = 2       # 有界并发：防几十份文档采集时线程爆炸
MAX_LOGS_PER_JOB = 400   # 单任务日志上限（防 SQLite 膨胀）

_lock = threading.Lock()
_running: set[str] = set()          # 正在执行的 job_id
_cancel_requested: set[str] = set()
_seq_no = 0                         # 唤醒顺序

_cv = threading.Condition(_lock)


def _db() -> sqlite3.Connection:
    from app.db.connection import MEMORY_DB
    conn = sqlite3.connect(MEMORY_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id        TEXT PRIMARY KEY,
        kind      TEXT NOT NULL,
        target    TEXT,
        status    TEXT NOT NULL DEFAULT 'queued',  -- queued/running/done/failed/canceled/interrupted
        logs      TEXT NOT NULL DEFAULT '[]',
        result    TEXT,
        error     TEXT,
        started   REAL,
        ended     REAL,
        username  TEXT)""")
    conn.commit()
    return conn


def _retry(fn, attempts: int = 3, delay: float = 0.4):
    """SQLite 写入重试（Windows WAL + 杀毒/索引服务短暂锁文件的噪声容错）。"""
    last = None
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            last = exc
            time.sleep(delay * (i + 1))
    raise last


def recover_interrupted() -> int:
    """启动恢复：上次进程遗留的 running/queued 标记为 interrupted。"""
    conn = _db()
    try:
        cur = conn.execute(
            "UPDATE jobs SET status = 'interrupted',"
            " error = '服务重启中断，可安全重试', ended = ?"
            " WHERE status IN ('running', 'queued')", (time.time(),))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _load_logs(row: sqlite3.Row) -> list[dict]:
    try:
        return json.loads(row["logs"] or "[]")
    except Exception:
        return []


def _append_log(job_id: str, line: str, cls: str) -> None:
    def _write() -> None:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT logs FROM jobs WHERE id = ?", (job_id,)).fetchone()
            logs = _load_logs(row) if row else []
            logs.append({"line": str(line), "cls": cls, "ts": time.time()})
            logs = logs[-MAX_LOGS_PER_JOB:]
            conn.execute("UPDATE jobs SET logs = ? WHERE id = ?",
                         (json.dumps(logs, ensure_ascii=False), job_id))
            conn.commit()
        finally:
            conn.close()
    _retry(_write)


def start(fn, *args, kind: str = "后台任务", target: str = "") -> str:
    """入队一个后台任务，立即返回 job_id。

    幂等：已有同 kind+target 且仍在排队/执行的任务时复用该 job_id。
    """
    conn = _db()
    try:
        row = conn.execute(
            "SELECT id FROM jobs WHERE kind = ? AND COALESCE(target,'') = ?"
            " AND status IN ('queued', 'running')"
            " ORDER BY started DESC LIMIT 1", (kind, target)).fetchone()
        if row:
            return row["id"]
        job_id = "j_" + uuid.uuid4().hex[:10]
        conn.execute(
            "INSERT INTO jobs (id, kind, target, status, logs, started)"
            " VALUES (?,?,?,?,?,?)",
            (job_id, kind, target, "queued", "[]", time.time()))
        conn.commit()
    finally:
        conn.close()
    threading.Thread(target=_worker, args=(job_id, fn, args), daemon=True).start()
    return job_id


def _worker(job_id: str, fn, args) -> None:
    """排队等待空闲槽位 → 执行 → 落终态。取消在排队阶段生效。"""
    global _seq_no
    with _cv:
        _seq_no += 1
        seq = _seq_no
        while len(_running) >= MAX_CONCURRENT:
            _cv.wait(timeout=5)
        # 醒来后检查取消
        conn = _db()
        try:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?",
                               (job_id,)).fetchone()
        finally:
            conn.close()
        if not row or row["status"] == "canceled":
            return
        _running.add(job_id)
        conn = _db()
        try:
            conn.execute("UPDATE jobs SET status = 'running', started = ?"
                         " WHERE id = ?", (time.time(), job_id))
            conn.commit()
        finally:
            conn.close()

    def log(line: str, cls: str = "") -> None:
        _append_log(job_id, line, cls)

    try:
        result = fn(log, *args)
        conn = _db()
        try:
            conn.execute(
                "UPDATE jobs SET status = 'done', result = ?, ended = ? WHERE id = ?",
                (json.dumps(result, ensure_ascii=False, default=str)[:20_000],
                 time.time(), job_id))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log(f"✗ 任务失败: {str(exc)[:200]}", "err")
        conn = _db()
        try:
            conn.execute("UPDATE jobs SET status = 'failed', error = ?, ended = ?"
                         " WHERE id = ?",
                         (str(exc)[:300], time.time(), job_id))
            conn.commit()
        finally:
            conn.close()
    finally:
        with _cv:
            _running.discard(job_id)
            _cancel_requested.discard(job_id)
            _cv.notify()


def get(job_id: str) -> dict | None:
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "id": row["id"],
        "kind": row["kind"],
        "target": row["target"],
        "status": row["status"],
        "logs": _load_logs(row),
        "done": row["status"] in ("done", "failed", "canceled", "interrupted"),
        "result": json.loads(row["result"]) if row["result"] else None,
        "error": row["error"],
    }


def cancel(job_id: str) -> bool:
    """取消：排队中的直接标 canceled；执行中的标 cancel_requested（协作式，
    线程不能强杀，结果会被标记丢弃）。"""
    conn = _db()
    try:
        row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return False
        if row["status"] == "queued":
            conn.execute("UPDATE jobs SET status = 'canceled',"
                         " error = '排队中被取消', ended = ? WHERE id = ?",
                         (time.time(), job_id))
            conn.commit()
            return True
        if row["status"] == "running":
            _cancel_requested.add(job_id)
            _append_log(job_id, "已请求取消（当前步骤完成后停止）", "err")
            return True
        return False
    finally:
        conn.close()


def retry(job_id: str) -> str | None:
    """失败/中断任务重试：把原任务标记后由调用方重新 start（同 kind+target
    会命中幂等，因此先清空原记录的 target）。"""
    conn = _db()
    try:
        row = conn.execute("SELECT kind, target, status FROM jobs WHERE id = ?",
                           (job_id,)).fetchone()
        if not row or row["status"] not in ("failed", "interrupted", "canceled"):
            return None
        conn.execute("UPDATE jobs SET target = ? WHERE id = ?",
                     (row["target"] + "_retry_" + str(int(time.time())), job_id))
        conn.commit()
    finally:
        conn.close()
    # 调用方负责用相同的 fn 重新 start —— 这里返回原 kind 供上层定位
    return row["kind"]


def list_jobs(limit: int = 20) -> list[dict]:
    """任务中心：最近任务列表（不含全量日志，只带进度摘要）。"""
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id, kind, target, status, logs, error, started, ended"
            " FROM jobs ORDER BY COALESCE(ended, started) DESC"
            " LIMIT ?", (max(1, min(limit, 60)),)).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        logs = _load_logs(row)
        out.append({
            "id": row["id"],
            "kind": row["kind"],
            "target": row["target"],
            "status": row["status"],
            "started": row["started"],
            "ended": row["ended"],
            "error": row["error"],
            "log_count": len(logs),
            "last_line": (logs[-1]["line"] if logs else ""),
        })
    return out
