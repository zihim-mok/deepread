"""后台任务：研究与批量深读是分钟级操作，同步 HTTP 会让前端干等到超时。

线程执行 + 进程内 job 表，前端轮询 GET /api/job/{id} 拿实时日志。
日志由任务函数通过 log 回调逐条写入，失败也作为最后一条日志如实呈现。
"""
from __future__ import annotations

import threading
import time
import uuid

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_MAX_JOBS = 60  # 进程内保留的任务数上限，超过时清掉最早结束的


def _prune_locked() -> None:
    if len(_jobs) < _MAX_JOBS:
        return
    done_ids = [j["id"] for j, job in _jobs.items() if job["done"]]
    done_ids.sort(key=lambda j: _jobs[j].get("ended") or 0)
    for j in done_ids[: len(done_ids) // 2]:
        _jobs.pop(j, None)
    # 全都没结束就任由增长（罕见，任务本身有限速，不会爆炸）


def start(fn, *args) -> str:
    """起一个后台任务，立即返回 job_id。fn 第一个参数是 log(line, cls) 回调。"""
    job_id = "j_" + uuid.uuid4().hex[:10]
    with _lock:
        _prune_locked()
        _jobs[job_id] = {
            "id": job_id, "logs": [], "done": False,
            "result": None, "error": None, "ended": None,
        }

    def log(line: str, cls: str = "") -> None:
        with _lock:
            _jobs[job_id]["logs"].append(
                {"line": str(line), "cls": cls, "ts": time.time()})

    def run() -> None:
        try:
            result = fn(log, *args)
            with _lock:
                _jobs[job_id]["result"] = result
        except Exception as exc:
            log(f"✗ 任务失败: {str(exc)[:200]}", "err")
            with _lock:
                _jobs[job_id]["error"] = str(exc)[:300]
        finally:
            with _lock:
                _jobs[job_id]["done"] = True
                _jobs[job_id]["ended"] = time.time()

    threading.Thread(target=run, daemon=True).start()
    return job_id


def get(job_id: str) -> dict | None:
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        return {
            "id": job["id"],
            "logs": list(job["logs"]),
            "done": job["done"],
            "result": job["result"],
            "error": job["error"],
        }
