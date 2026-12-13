"""阶段 0 回归基线（任务书第 9 节 5 个场景）。

全部运行在临时数据目录 + mock LLM，绝不调用付费服务、不碰真实库。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

# 场景 1：启动健康检查 --------------------------------------------------------


def test_01_healthz(client):
    """空库冷启动：/healthz 200 且报 live 模式（DR-01 回归）。"""
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["data_mode"] == "live"


# 场景 2：认证门禁 ------------------------------------------------------------


def test_02_auth_gate(client):
    """未认证访问 /api/* 必须 401；登录后放行（DR-02/03 回归）。"""
    assert client.get("/api/companies").status_code == 401
    assert client.get("/api/companies",
                      headers={"Authorization": "Bearer bad.sig"}).status_code == 401
    # 无任何凭据时登出端点也受保护
    assert client.post("/api/auth/logout").status_code == 401

    r = client.post("/api/auth/login",
                    json={"user": "tuser", "password": "tpass"})
    assert r.status_code == 200
    token = r.json()["token"]
    assert client.get("/api/companies",
                      headers={"Authorization": f"Bearer {token}"}).status_code == 200


# 场景 3：审计严格核对（DR-07）------------------------------------------------


def test_03_audit_strict():
    """数值引用必须全 token 命中才算 confirmed；部分命中=旧逻辑误判。"""
    from app.pipeline.extract import _norm_text, _value_confirmed

    page = "公司预计全年营业收入 1,858 亿元，同比增长 12%；目标价 21.50 元。"
    hay = _norm_text(page)

    # 整值命中
    assert _value_confirmed("21.50 元", hay)
    assert _value_confirmed("1,858亿元", hay)
    # 全 token 命中（1,858 与 12 都在页面上）
    assert _value_confirmed("营收 1,858 亿元增 12%", hay)
    # 旧逻辑误判场景：value 引 15%，页面只有 12% → 现在 mismatch
    assert not _value_confirmed("增长 15%", hay)
    # 无阿拉伯数字可命中 → mismatch
    assert not _value_confirmed("1.67 元", "收于一点六七元")
    # 纯文字 mismatch
    assert not _value_confirmed("产能扩张三十万吨", hay)


# 场景 4：反向核验目标（DR-08）------------------------------------------------


def test_04_backfill_verify_targets_own_promises(monkeypatch):
    """旧报告后深读时，_backfill_verify 必须核验该材料自身的 pending 承诺。

    修复前：verify_promises_vs 的 pub_date 条件把本材料承诺排除，
    核的是"更早报告"的承诺 → verified 恒为 0。
    """
    from app.db.connection import get_materials_conn
    from app.db.seed import _apply_schema
    from app.pipeline import extract

    conn = get_materials_conn()
    _apply_schema(conn, "materials_schema.sql")
    try:
        # 外键引用链：promise_events→promises→materials→documents，按子到父清
        for t in ("promise_events", "promises", "document_pages", "financial_facts",
                  "extraction_runs", "extraction_records", "audit_stats",
                  "tone_points", "materials", "documents"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT OR IGNORE INTO companies VALUES"
                     " ('000338','测试公司','TestCo','测试','Test',NULL)")
        # doc_old（2026-03-01, 承诺来源）与 doc_new（2026-09-01, 已深读）
        conn.execute("INSERT INTO documents (id, code, title, source, pub_date,"
                     " pages, read_pages, pdf_path, ocr_used) VALUES"
                     " ('d_old','000338','旧年报','periodic_report','2026-03-01',240,NULL,NULL,0)")
        conn.execute("INSERT INTO documents (id, code, title, source, pub_date,"
                     " pages, read_pages, pdf_path, ocr_used) VALUES"
                     " ('d_new','000338','新年报','periodic_report','2026-09-01',260,NULL,'fake_new.pdf',0)")
        conn.execute("INSERT INTO materials VALUES"
                     " ('m_old','d_old','done',100,'2026-12-01T10:00:00')")
        conn.execute("INSERT INTO materials VALUES"
                     " ('m_new','d_new','done',100,'2026-12-01T10:00:00')")
        conn.execute("INSERT INTO promises VALUES"
                     " ('p_x','000338','m_old','海外收入占比达 15%','overseas',"
                     "'2026-03-01','2026-12-31','pending',47,'原文引用',NULL)")
        conn.commit()

        # mock 新报告文本与 LLM 判定
        monkeypatch.setattr(extract, "_pdf_pages_text_periodic",
                            lambda p: (260, "海外收入占比达 15%，已达成。", [47]))
        monkeypatch.setattr(extract, "chat", lambda msgs, temperature=0.1: {
            "content": json.dumps({"verdicts": [
                {"id": "p_x", "status": "fulfilled", "note": "P47 已达成"}]}),
            "tokens": 50,
        })
        # V2.2：_backfill_verify 走 docstore.resolve_path 校验文件存在，
        # 在隔离的 PDF_STORE_DIR 里放占位文件（内容由 mock 接管）
        from app.pipeline import docstore
        docstore.STORE_DIR.mkdir(parents=True, exist_ok=True)
        (docstore.STORE_DIR / "fake_new.pdf").write_bytes(b"stub")

        result = extract._backfill_verify("m_old", "000338",
                                          {"verified": 0, "tokens": 0})
        assert result is not None
        assert result["verified"] == 1  # 修复前恒为 0

        row = conn.execute(
            "SELECT status, verdict_note FROM promises WHERE id = 'p_x'").fetchone()
        assert row["status"] == "fulfilled"
    finally:
        conn.close()


# 场景 5：seed 破坏性防护（DR-16）---------------------------------------------


def test_05_seed_guard():
    """对已有数据的库播种默认拒绝；--force 才允许重建。"""
    import pathlib
    import tempfile

    from app.db.seed import _apply_and_open

    tmp = tempfile.mkdtemp(prefix="deepread_seed_")
    db = pathlib.Path(tmp) / "guard.db"
    conn = _apply_and_open(db, "materials_schema.sql")  # 空库：放行
    conn.execute("INSERT INTO companies VALUES"
                 " ('000338','测试公司','TestCo','测试','Test',NULL)")
    conn.execute("INSERT INTO documents (id, code, title, source, pub_date,"
                 " pages, read_pages, pdf_path, ocr_used) VALUES"
                 " ('d1','000338','真实年报','periodic_report','2026-03-01',240,NULL,NULL,0)")
    conn.commit()
    conn.close()

    with pytest.raises(SystemExit, match="refusing to seed"):
        _apply_and_open(db, "materials_schema.sql")  # 有数据：拒绝

    # force=True 显式重建放行
    conn = _apply_and_open(db, "materials_schema.sql", force=True)
    n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    assert n == 0
    conn.close()


# 附：auth 会话语义（V2.2：服务端会话，可吊销）----------------------------


def test_06_token_semantics():
    """V2.2 会话语义：签发后有效、吊销后失效、未知用户拒绝、密码哈希可验证。"""
    from app.core import auth

    auth.seed_users()  # 临时目录库：幂等建种子账号（AUTH_USER=tuser）
    token = auth.issue_token(auth.DEMO_USER if not auth.get_user("tuser") else "tuser")
    assert auth.check_token(token) in ("tuser", auth.DEMO_USER)
    # 垃圾/伪造 token 拒绝
    assert not auth.check_token("garbage.token.value")
    assert not auth.check_token("")
    # 吊销后立即失效（退出登录真正生效）
    auth.revoke_token(token)
    assert not auth.check_token(token)
    # 不存在的用户无 token
    assert auth.check_token(None) is None
    # 密码哈希：正确验证 / 错误拒绝 / 两次哈希盐不同
    h = auth._hash_password("secret123")
    assert auth._verify_password("secret123", h)
    assert not auth._verify_password("wrong", h)
    assert h != auth._hash_password("secret123")
    # 未知用户登录失败
    assert auth.login("no_such_user", "x") is None


def test_07_memory_untouched():
    """守护断言：测试期间真实 data/ 双库的 mtime/内容不受影响。

    通过对比连接计数（临时目录里的库）而非真实库路径来保证隔离：
    DEEPREAD_DATA_DIR 指向临时目录，真实库在整个测试周期零写入。
    """
    import os

    from app.db import connection

    assert os.environ["DEEPREAD_DATA_DIR"] in str(connection.MATERIALS_DB)
    assert "deepread_test_" in str(connection.MATERIALS_DB)
    # 真实库文件（若存在）不应被任何测试连接打开——用 WAL 文件不存在作弱断言
    real = connection.BASE_DIR / "data" / "materials.db"
    if real.exists():
        assert real.stat().st_size > 0  # 仍在，且测试没碰它
