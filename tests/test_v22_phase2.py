"""V2.2 阶段2 测试：持久化任务队列 + 覆盖矩阵 + 知识库统计。"""
from __future__ import annotations

import time

from app.pipeline import jobs, research


def test_01_jobs_persist_and_recover():
    """任务落库：完成后 list_jobs 可见；遗留 running 被 recover_interrupted 清理。"""
    jid = jobs.start(lambda log: (log("step1"), log("step2"), {"ok": True})[2],
                     kind="测试任务", target="t1")
    deadline = time.time() + 10
    while time.time() < deadline:
        j = jobs.get(jid)
        if j and j["done"]:
            break
        time.sleep(0.2)
    j = jobs.get(jid)
    assert j and j["status"] == "done"
    assert j["result"] == {"ok": True}
    assert any("step1" in l["line"] for l in j["logs"])
    listed = jobs.list_jobs(5)
    assert any(x["id"] == jid for x in listed)
    # 幂等：同 kind+target 排队中的任务复用（done 后重新 start 得新 id）
    jid2 = jobs.start(lambda log: None, kind="测试任务", target="t1")
    assert jid2 != jid
    # 模拟服务重启遗留
    from app.db.connection import MEMORY_DB
    import sqlite3
    for attempt in range(5):
        try:
            conn = sqlite3.connect(MEMORY_DB, timeout=30)
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("INSERT OR REPLACE INTO jobs (id, kind, target, status, logs, started)"
                         " VALUES ('j_legacy', '遗留任务', '', 'running', '[]', ?)",
                         (time.time(),))
            conn.commit()
            conn.close()
            break
        except sqlite3.OperationalError:
            time.sleep(0.5 * (attempt + 1))
    n = jobs.recover_interrupted()
    assert n >= 1
    assert jobs.get("j_legacy")["status"] == "interrupted"


def test_02_jobs_cancel_queued():
    """取消排队中的任务 → canceled 终态。"""
    from app.pipeline import jobs as J
    # 占满并发槽位
    blocker = J.start(lambda log: time.sleep(3), kind="占位阻塞", target="b1")
    blocker2 = J.start(lambda log: time.sleep(3), kind="占位阻塞", target="b2")
    jid = J.start(lambda log: None, kind="待取消任务", target="c1")
    assert J.cancel(jid) is True
    assert J.get(jid)["status"] == "canceled"
    J.cancel(blocker)
    J.cancel(blocker2)  # 协作式：执行中标记，线程自然退出


def test_03_coverage_matrix_empty():
    """空库覆盖矩阵返回合法结构，不崩溃。"""
    from app.db.connection import get_materials_conn
    conn = get_materials_conn()
    try:
        conn.execute("DELETE FROM documents WHERE code = '000000'")
        conn.execute("DELETE FROM companies WHERE code = '000000'")
        conn.commit()
    finally:
        conn.close()
    r = research.coverage_matrix("000000")
    assert r["code"] == "000000" and r["matrix"] == {}


def test_04_knowledge_stats_shape():
    """知识库统计返回完整结构（真实库或空库均可）。"""
    r = research.knowledge_stats()
    for key in ("companies", "documents", "pages", "tokens", "by_source",
                "storage", "pending_download", "pending_deepread"):
        assert key in r
