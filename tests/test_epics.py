"""Epic A/B/C/D 新功能测试。

全部运行在临时数据目录 + mock LLM，绝不调用付费服务、不碰真实库。
覆盖：全文底座（页落库+FTS）、财务事实（口径/来源/审计回写）、
承诺事件化（verified/broken/expired）、履约率口径、引用白名单。
"""
from __future__ import annotations

import json

from app.db.connection import get_materials_conn
from app.db.seed import _apply_schema


def _setup_company(code: str = "000338") -> None:
    """幂等建公司+文档+材料基座。"""
    conn = get_materials_conn()
    _apply_schema(conn, "materials_schema.sql")
    try:
        conn.execute("INSERT OR IGNORE INTO companies VALUES"
                     f" ('{code}','测试公司','TestCo','测试','Test',NULL)")
        conn.execute("INSERT OR IGNORE INTO documents (id, code, title, source,"
                     " pub_date, pages, read_pages, pdf_path, ocr_used) VALUES"
                     f" ('d_t1','{code}','测试年报','periodic_report','2026-03-01',10,NULL,NULL,0)")
        conn.execute("INSERT OR IGNORE INTO materials VALUES"
                     f" ('m_t1','d_t1','done',100,'2026-12-01T10:00:00')")
        conn.commit()
    finally:
        conn.close()


# ---- Epic A：全文底座 ----


def test_a1_pages_foundation():
    """逐页落库 + FTS 检索命中 + snippet 定位。"""
    from app.pipeline import extract

    _setup_company()
    conn = get_materials_conn()
    try:
        conn.execute("DELETE FROM document_pages WHERE doc_id='d_t1'")
        conn.execute("DELETE FROM document_pages_fts WHERE doc_id='d_t1'")
        pages = [
            (1, "本公司主要经营动力机械，营业收入 1858 亿元。"),
            (2, "海外市场拓展计划：目标海外收入占比达到 15%。"),
            (3, "风险提示：原材料价格波动。"),
        ]
        conn.executemany(
            "INSERT INTO document_pages VALUES (?,?,?,?)",
            [("d_t1", p, t, len(t)) for p, t in pages])
        conn.executemany(
            "INSERT INTO document_pages_fts (doc_id, page, text) VALUES (?,?,?)",
            [("d_t1", p, t) for p, t in pages])
        conn.commit()
    finally:
        conn.close()

    hits = extract.search_pages("海外收入占比", "000338")
    assert hits and hits[0]["page"] == 2
    assert "海外" in hits[0]["snippet"]
    # FTS 语法垃圾输入不抛异常、返回空
    assert extract.search_pages('"未闭合', "000338") == []
    assert extract.search_pages("", "000338") == []


def test_a2_page_api(auth_client):
    """页文本 API 返回原文与总页数；无页 404。"""
    _setup_company()
    r = auth_client.get("/api/doc/d_t1/page/1")
    assert r.status_code == 200
    body = r.json()
    assert body["total_pages"] == 3
    assert "动力机械" in body["text"]
    assert auth_client.get("/api/doc/d_t1/page/99").status_code == 404
    # PDF 未落盘 → 404（不假装有文件）
    assert auth_client.get("/api/doc/d_t1/pdf").status_code == 404


# ---- Epic B：财务事实 ----


def test_b1_financial_facts_store_and_audit():
    """字段归一落库（带口径/报告期/来源）+ 审计回写三态。"""
    from app.pipeline import extract

    _setup_company()
    fields = [
        {"field": "revenue", "value": "1,858 亿元", "page": 1},
        {"field": "归母净利润", "value": "105.1 亿元", "page": 2},
        {"field": "unknown_metric", "value": "99", "page": 3},  # 非标准字段被忽略
        {"field": "roe", "value": None, "page": 4},             # 空值被忽略
    ]
    n = extract.store_financial_facts("000338", "m_t1", "2025-12-31", fields)
    assert n == 2  # 只有归一命中的两个字段落库

    conn = get_materials_conn()
    try:
        rows = {r["metric"]: dict(r) for r in conn.execute(
            "SELECT * FROM financial_facts WHERE source_material='m_t1'")}
    finally:
        conn.close()
    assert set(rows) == {"revenue", "net_profit"}
    assert rows["revenue"]["period"] == "2025-12-31"
    assert rows["revenue"]["period_type"] == "annual"
    assert rows["revenue"]["caliber_zh"]  # 口径快照非空
    assert rows["revenue"]["value_num"] == 1858.0
    assert rows["revenue"]["status"] == "not_found"  # 初始诚实态

    # 审计：页 1 原文含 1858 → confirmed；页 2 找不到 105.1 → mismatch
    page_text = {1: extract._norm_text("营业收入 1,858 亿元。"),
                 2: extract._norm_text("这里没有净利润数字。")}
    extract.audit_financial_facts("m_t1", page_text)
    conn = get_materials_conn()
    try:
        st = {r["metric"]: r["status"] for r in conn.execute(
            "SELECT metric, status FROM financial_facts WHERE source_material='m_t1'")}
    finally:
        conn.close()
    assert st["revenue"] == "confirmed"
    assert st["net_profit"] == "mismatch"

    # 指标口径种子幂等
    extract.seed_metric_definitions()
    extract.seed_metric_definitions()
    conn = get_materials_conn()
    try:
        n_defs = conn.execute(
            "SELECT COUNT(*) AS n FROM metric_definitions").fetchone()["n"]
    finally:
        conn.close()
    assert n_defs >= len(extract.METRIC_DEFS)


def test_b2_facts_api(auth_client):
    """facts API 带来源材料标题与口径。"""
    _setup_company()
    r = auth_client.get("/api/company/000338/facts")
    assert r.status_code == 200
    rows = r.json()
    assert rows and rows[0]["caliber_zh"]
    assert rows[0]["source_title"] == "测试年报"


# ---- Epic C：承诺事件化 ----


def test_c1_verify_events_and_broken():
    """核验产生事件；fulfilled→unfulfilled 记 broken（再度违背追踪）。"""
    from app.pipeline import extract

    _setup_company()
    conn = get_materials_conn()
    try:
        conn.execute("DELETE FROM promise_events")
        conn.execute("DELETE FROM promises WHERE code='000338'")
        conn.execute("INSERT INTO promises VALUES"
                     " ('p_a','000338','m_t1','海外占比 15%','overseas',"
                     "'2026-03-01','2026-12-31','pending',5,'引用',NULL)")
        conn.execute("INSERT INTO promises VALUES"
                     " ('p_b','000338','m_t1','产能扩张 30%','capacity',"
                     "'2026-03-01','2026-06-30','fulfilled',6,'引用',NULL)")
        conn.commit()
    finally:
        conn.close()

    monkey_verdicts = {
        "p_a": ("fulfilled", "新报告 P2 达成"),
        "p_b": ("unfulfilled", "新报告 P7 明确终止"),
    }
    import app.pipeline.extract as ex

    def fake_chat(msgs, temperature=0.1):
        verdicts = [{"id": pid, "status": st, "note": note}
                    for pid, (st, note) in monkey_verdicts.items()]
        return {"content": json.dumps({"verdicts": verdicts}), "tokens": 42}

    old_chat = ex.chat
    ex.chat = fake_chat
    try:
        rows = [dict(id="p_a", content_zh="海外占比 15%", due_date="2026-12-31",
                     status="pending", promised_on="2026-03-01"),
                dict(id="p_b", content_zh="产能扩张 30%", due_date="2026-06-30",
                     status="fulfilled", promised_on="2026-03-01")]
        result = ex._run_verify("000338", rows, "新报告文本", "m_t1")
    finally:
        ex.chat = old_chat

    assert result["verified"] == 2
    conn = get_materials_conn()
    try:
        events = {r["promise_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM promise_events")}
    finally:
        conn.close()
    assert events["p_a"]["event_type"] == "verified"
    assert events["p_b"]["event_type"] == "broken"  # 再度违背
    assert "pending → fulfilled" in events["p_a"]["note"]

    # 履约率口径：1 已兑现 + 0 部分 + 1 未兑现 = (1+0)/2 = 50%
    ex._performance_snapshot("000338")
    from app.core import memory
    hist = memory.get_credit_history("000338")
    assert hist and hist[-1]["score"] == 50.0
    assert "非信用评级" in hist[-1]["reason"]


def test_c2_expire_pending():
    """到期 pending 承诺记 expired_unjudged 事件（不下结论，事件化）。"""
    from app.pipeline import extract

    _setup_company()
    conn = get_materials_conn()
    try:
        conn.execute("DELETE FROM promise_events")
        conn.execute(
            "INSERT OR REPLACE INTO promises VALUES"
            " ('p_c','000338','m_t1','已到期承诺','revenue',"
            "'2025-03-01','2026-01-01','pending',7,'引用',NULL)")
        conn.commit()
    finally:
        conn.close()
    n = extract.expire_pending_promises("000338")
    assert n >= 1
    conn = get_materials_conn()
    try:
        ev = conn.execute(
            "SELECT event_type FROM promise_events WHERE promise_id='p_c'"
            " AND event_type='expired_unjudged'").fetchone()
        # 承诺状态不被改动（文本无依据不下结论）
        st = conn.execute(
            "SELECT status FROM promises WHERE id='p_c'").fetchone()["status"]
    finally:
        conn.close()
    assert ev is not None
    assert st == "pending"


# ---- Epic D：可追溯问答 ----


def test_d1_citations_and_whitelist():
    """引用解析带页码；白名单过滤库外材料编号。"""
    from app.core import agent

    refs = agent._parse_refs("营收 1858 亿元 [m_t1 第1页]，海外占比 15% [m_t1，第2页；m_ghost]")
    by_id = {r["material_id"]: r for r in refs}
    assert by_id["m_t1"]["pages"] == [1, 2]
    assert "m_ghost" in by_id

    mats = {"m_t1": {"doc_id": "d_t1", "title": "测试年报",
                     "pub_date": "2026-03-01", "source": "periodic_report"}}
    cites = agent._citations(refs, mats)
    assert len(cites) == 1  # m_ghost 不在库内 → 白名单过滤
    assert cites[0]["doc_id"] == "d_t1"
    assert cites[0]["pages"] == [1, 2]


def test_d2_rule_answer_with_citations(client, monkeypatch):
    """规则模式回答带材料编号 → citations 可解析；强制关闭 LLM（测试不调付费服务）。"""
    from app.core import agent
    import app.llm as llm

    # V2.2 BYOK 后解析链在 llm.resolve_config；mock 为未配置
    monkeypatch.setattr(
        llm, "resolve_config",
        lambda username=None, task="chat": {"source": "system",
                                            "provider": "deepseek",
                                            "base_url": "", "model": "",
                                            "api_key": "", "configured": False})

    _setup_company()
    conn = get_materials_conn()
    try:
        conn.execute("INSERT OR REPLACE INTO promises VALUES"
                     " ('p_d','000338','m_t1','海外占比 15%','overseas',"
                     "'2026-03-01','2026-12-31','pending',5,'原文引用',NULL)")
        conn.commit()
    finally:
        conn.close()
    out = agent.chat_answer("000338", "有哪些承诺还没兑现？")
    assert out["meta"]["mode"] == "rule"
    assert out["answer"] and "p_d" in out["answer"].lower() or "m_t1" in out["answer"]
    mids = [c["material_id"] for c in out["citations"]]
    assert "m_t1" in mids
    # 收尾：清掉会话对 memory 库的写入污染（无碍，测试库本就隔离）


def test_e1_run_ledger():
    """extraction_runs 台账：开始/结束留痕，失败也有记录。"""
    from app.pipeline.extract import _run_finish, _run_start

    _setup_company()
    _run_start("r_test_1", "m_t1", "extract")
    _run_finish("r_test_1", "done", 123, {"promises": 1})
    conn = get_materials_conn()
    try:
        row = dict(conn.execute(
            "SELECT * FROM extraction_runs WHERE id='r_test_1'").fetchone())
    finally:
        conn.close()
    assert row["status"] == "done"
    assert row["tokens"] == 123
    assert json.loads(row["detail"])["promises"] == 1
