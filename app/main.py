"""deepread API 入口（FastAPI）。

数据分两库：材料库（真实管道产物）与记忆库（L2/L3/L4 长期状态）。
全部数据来自真实管道（东财公开接口 + DeepSeek 抽取），无演示数据。
"""
from __future__ import annotations

import json
import pathlib
import sqlite3

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from app.core import agent, auth, memory
from app.db.connection import MEMORY_DB, ensure_data_dir, get_materials_conn
from app.db.seed import _apply_schema
from app.llm import get_provider_config
from app.pipeline import jobs, research

FRONTEND_DIR = pathlib.Path(__file__).resolve().parents[1] / "frontend" / "web"
FRONTEND = FRONTEND_DIR / "index.html"
LANDING = FRONTEND_DIR / "landing.html"

app = FastAPI(title="deepread", version="0.3.0")
auth.apply_auth(app)

# 确保双库 schema 存在（空库也能启动，数据全部来自真实管道）
ensure_data_dir()
_apply_schema(get_materials_conn(), "materials_schema.sql")
_apply_schema(sqlite3.connect(MEMORY_DB), "memory_schema.sql")

# V2.2 阶段1：种子用户（demo + 可选 admin）
auth.seed_users()

# V2.2 阶段2：任务持久化 —— 重启后把遗留 running/queued 标记为 interrupted
from app.pipeline import jobs as jobs_mod

_recovered_jobs = jobs_mod.recover_interrupted()


def _migrate_fts_tokenizer() -> None:
    """FTS5 tokenizer 迁移：旧 unicode61 对中文整句是单 token，检索不可用；
    trigram 支持中文子串。检测到旧表则重建（document_pages 正文表不受影响，
    空索引由下一次深读 store_pages 双写回填）。"""
    conn = get_materials_conn()
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'document_pages_fts'"
        ).fetchone()
        if row and "trigram" not in (row["sql"] or ""):
            conn.execute("DROP TABLE IF EXISTS document_pages_fts")
            conn.execute(
                "CREATE VIRTUAL TABLE document_pages_fts USING fts5("
                "doc_id UNINDEXED, page UNINDEXED, text, tokenize='trigram')")
            # 尽力回填：document_pages 已有正文则重建索引
            n = conn.execute("SELECT COUNT(*) AS n FROM document_pages").fetchone()["n"]
            if n:
                conn.execute(
                    "INSERT INTO document_pages_fts (doc_id, page, text)"
                    " SELECT doc_id, page, text FROM document_pages WHERE text != ''")
            conn.commit()
    finally:
        conn.close()


_migrate_fts_tokenizer()

# V2.1/V2.2 列迁移（幂等）：来源信息贯穿 + 文档状态机列 + 会话体系列
from app.db.migrate import migrate_memory, migrate_sources

_migrated_cols = migrate_sources()
_migrated_mem = migrate_memory()

# 存量修复：旧绝对路径 → 相对路径，doc_status 按真实文件/索引/分析状态推导
import threading as _th

def _fix_legacy_paths_async():
    try:
        from app.pipeline import docstore
        docstore.migrate_legacy_paths()
    except Exception:
        pass  # 失败下次启动重试（幂等）

_th.Thread(target=_fix_legacy_paths_async, daemon=True).start()


def _sources_need_backfill() -> bool:
    conn = get_materials_conn()
    try:
        return bool(conn.execute(
            "SELECT 1 FROM documents WHERE (source = 'broker_report' AND broker IS NULL)"
            " OR (source = 'periodic_report' AND platform IS NULL) LIMIT 1"
        ).fetchone())
    finally:
        conn.close()


if _migrated_cols or _sources_need_backfill():
    import threading

    def _backfill_async():
        try:
            research.backfill_sources()
        except Exception:
            pass  # 失败下次启动重试（回填幂等，只填空列）

    threading.Thread(target=_backfill_async, daemon=True).start()


class AuthBody(BaseModel):
    user: str
    password: str = ""


@app.post("/api/auth/login")
def api_login(body: dict, request: Request, response: Response):
    user = str(body.get("user") or "")
    password = str(body.get("pass") or body.get("password") or "")
    token = auth.login(user, password, ip=auth._client_ip(request))
    if not token:
        raise HTTPException(401, "账号或密码错误")
    # Cookie 属性按部署环境设置：HTTPS（含网关转发）下加 Secure
    response.set_cookie(
        "deepread_token", token, max_age=14 * 86400,
        httponly=True, samesite="lax", secure=auth.cookie_secure(request),
        path="/")
    return {"token": token, "user": user,
            "role": auth.get_user(user)["role"] if auth.get_user(user) else "user"}


@app.post("/api/auth/register")
def api_register(body: dict, request: Request, response: Response):
    """开放注册：校验通过即建号并直接登录（返回与 login 相同的会话 Cookie），
    注册完无需再手动登录一次。"""
    user = str(body.get("user") or body.get("username") or "").strip()
    password = str(body.get("pass") or body.get("password") or "")
    err = auth.register_user(user, password)
    if err:
        raise HTTPException(422, err)
    token = auth.issue_token(user)
    response.set_cookie(
        "deepread_token", token, max_age=14 * 86400,
        httponly=True, samesite="lax", secure=auth.cookie_secure(request),
        path="/")
    return {"ok": True, "token": token, "user": user, "role": "user"}


@app.post("/api/auth/logout")
def api_logout(request: Request, response: Response):
    """退出登录：吊销服务端会话 + 清除 Cookie（客户端 localStorage 由前端清）。"""
    token = auth.extract_token(request)
    if token:
        auth.revoke_token(token)
    response.delete_cookie("deepread_token", path="/")
    return {"ok": True}


@app.get("/api/auth/check")
def api_auth_check(request: Request):
    """真实校验（V2.2 修复：不再无条件 ok:true）。无效返回 401。"""
    token = auth.extract_token(request)
    username = auth.check_token(token or "")
    if not username:
        raise HTTPException(401, "authentication required")
    u = auth.get_user(username)
    return {"ok": True, "user": username, "role": u["role"] if u else "user"}


class ChatBody(BaseModel):
    question: str
    session_id: int | None = None
    doc_id: str | None = None      # V2.2: Reader 单文档范围提问
    mode: str | None = None        # V2.2+: library(默认)/open 开放对话
    web: bool = False              # V2.2+: 开放模式下联网检索（GLM/千问）


class GlobalChatBody(BaseModel):
    question: str
    session_id: int | None = None  # V2.2: 全局助手连续会话
    mode: str | None = None        # V2.2+: library(默认)/open 开放对话
    web: bool = False              # V2.2+: 开放模式下联网检索


class ResearchBody(BaseModel):
    query: str
    max_reports: int = 2
    mode: str | None = None  # V2.2: quick/standard/deep（优先于 max_reports 推断）


def _rows(conn, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


@app.get("/healthz")
def healthz():
    cfg = get_provider_config()
    return {
        "status": "ok",
        "version": "0.2.0",
        "data_mode": "live",
        "llm": {"provider": cfg["provider"], "configured": cfg["configured"]},
    }


@app.get("/api/search")
def search_stock(q: str):
    """股票名称/代码模糊搜索（东财 suggest，真实接口）。"""
    from app.pipeline import eastmoney

    return eastmoney.suggest(q)


@app.post("/api/research")
def start_research(body: ResearchBody):
    """输入股票名/代码 → 后台研究任务（抓真实研报 → DeepSeek 抽取 → 落库）。

    分钟级任务，立即返回 job_id，前端轮询 GET /api/job/{id} 拿实时进度。
    V2.2：支持研究模式（quick/standard/deep），max_reports 语义保留为
    深读预算上限（老前端兼容）。
    """
    q = body.query.strip()
    if not q:
        raise HTTPException(422, "query is empty")
    mr = max(1, min(body.max_reports, 4))
    mode = getattr(body, "mode", None) or ("quick" if mr <= 2 else "standard")
    job_id = jobs.start(lambda log: research.run_research(q, mr, log),
                        kind=f"研究 {q}", target=q)
    return {"job_id": job_id}


class CollectBody(BaseModel):
    query: str
    mode: str = "standard"          # quick / standard / deep
    years: int | None = None        # 覆盖模式默认年限
    deepread: int | None = None     # 覆盖 L2 深读预算
    doc_types: list[str] | None = None  # 公告子类型筛选


@app.post("/api/collect")
def start_collect(body: CollectBody):
    """V2.2 分层采集：L0 登记 → L1 下载+全文索引 → L2 预算深读。零硬编码数量。"""
    q = body.query.strip()
    if not q:
        raise HTTPException(422, "query is empty")
    if body.mode not in research.MODES:
        raise HTTPException(422, f"mode 必须是 {list(research.MODES)}")
    types = tuple(body.doc_types) if body.doc_types else research.EXTRA_DOC_TYPES
    job_id = jobs.start(
        lambda log: research.run_collection(q, body.mode, log,
                                            years=body.years, deepread=body.deepread,
                                            doc_types=types),
        kind=f"采集 {q}（{body.mode}）", target=f"{q}:{body.mode}")
    return {"job_id": job_id}


@app.post("/api/company/{code}/batch_download")
def batch_download(code: str):
    """L1 批量下载 + 全文索引（零 LLM）。"""
    _check_company(code)
    job_id = jobs.start(lambda log: research.collect_l1(code, log),
                        kind=f"批量下载 {code}", target=code)
    return {"job_id": job_id}


@app.get("/api/job/{job_id}")
def job_status(job_id: str):
    """后台任务进度：实时日志 + 完成状态 + 结果。"""
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job


@app.get("/api/companies")
def list_companies():
    """主界面总表：每家公司一次性带回全部聚合指标（兑现率/语气/回避/核实率/token）。"""
    conn = get_materials_conn()
    try:
        comps = [dict(r) for r in conn.execute("SELECT * FROM companies ORDER BY code")]
        out = []
        for row in comps:
            code = row["code"]
            hist = memory.get_credit_history(code)
            row["credit_score"] = hist[-1]["score"] if hist else None
            row["score_delta"] = (
                hist[-1]["score"] - hist[-2]["score"]) if len(hist) >= 2 else None
            row["materials_count"] = conn.execute(
                "SELECT COUNT(*) AS n FROM documents WHERE code = ?", (code,)
            ).fetchone()["n"]
            prom = conn.execute(
                "SELECT COUNT(*) AS n,"
                " COALESCE(SUM(CASE WHEN status='fulfilled' THEN 1 ELSE 0 END),0) AS ful,"
                " COALESCE(SUM(CASE WHEN status='partial' THEN 1 ELSE 0 END),0) AS part,"
                " COALESCE(SUM(CASE WHEN status='unfulfilled' THEN 1 ELSE 0 END),0) AS unf"
                " FROM promises WHERE code = ?", (code,)).fetchone()
            row["promises_count"] = prom["n"]
            # Epic C 履约率口径：（已兑现 + 0.5×部分兑现）/ 可判定数 ×100，
            # 无可判定承诺时不给数（不编造）。
            judged = prom["ful"] + prom["part"] + prom["unf"]
            row["promises_judged"] = judged
            row["promises_pending"] = prom["n"] - judged
            row["fulfilled_rate"] = (
                round((prom["ful"] + 0.5 * prom["part"]) * 100 / judged)
                if judged else None)
            row["promise_broken"] = conn.execute(
                "SELECT COUNT(*) AS n FROM promise_events pe"
                " JOIN promises p ON p.id = pe.promise_id"
                " WHERE p.code = ? AND pe.event_type = 'broken'", (code,)).fetchone()["n"]
            tone = conn.execute(
                "SELECT tone_score FROM tone_points WHERE code = ?"
                " ORDER BY date DESC LIMIT 1", (code,)).fetchone()
            row["latest_tone"] = tone["tone_score"] if tone else None
            row["evasion_count"] = conn.execute(
                "SELECT COUNT(*) AS n FROM qa_pairs WHERE code = ? AND flagged = 1",
                (code,)).fetchone()["n"]
            aud = conn.execute(
                "SELECT COALESCE(SUM(confirmed),0) AS c,"
                " COALESCE(SUM(mismatch),0) AS m,"
                " COALESCE(SUM(not_found),0) AS nf"
                " FROM audit_stats WHERE material_id IN"
                " (SELECT id FROM materials WHERE doc_id IN"
                "  (SELECT id FROM documents WHERE code = ?))", (code,)).fetchone()
            # 核实率口径：可核对记录（有值且页码有效）中与原文一致的比例；
            # 无法核对的（null 值/无页码）单列展示，不进分母扣分。
            row["audit_rate"] = (
                round(aud["c"] * 100 / (aud["c"] + aud["m"]))
                if (aud["c"] + aud["m"]) else None)
            row["audit_mismatch"] = aud["m"]
            row["tokens"] = conn.execute(
                "SELECT COALESCE(SUM(m.tokens),0) AS t FROM materials m"
                " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?",
                (code,)).fetchone()["t"]
            out.append(row)
        return out
    finally:
        conn.close()


def _check_company(code: str) -> None:
    conn = get_materials_conn()
    try:
        if not conn.execute("SELECT 1 FROM companies WHERE code = ?", (code,)).fetchone():
            raise HTTPException(404, f"company {code} not found")
    finally:
        conn.close()


@app.get("/api/company/{code}/overview")
def company_overview(code: str):
    _check_company(code)
    conn = get_materials_conn()
    try:
        comp = conn.execute("SELECT * FROM companies WHERE code = ?", (code,)).fetchone()
        if comp is None:
            raise HTTPException(404)
        audit = conn.execute(
            "SELECT COALESCE(SUM(confirmed),0) AS confirmed,"
            " COALESCE(SUM(mismatch),0) AS mismatch,"
            " COALESCE(SUM(not_found),0) AS not_found"
            " FROM audit_stats WHERE material_id IN"
            " (SELECT id FROM materials WHERE doc_id IN (SELECT id FROM documents WHERE code = ?))",
            (code,),
        ).fetchone()
        counts = {}
        for table, key in [
            ("promises", "promises"), ("tone_points", "tone_points"),
            ("qa_pairs", "qa_pairs"), ("documents", "materials"),
        ]:
            n = conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE code = ?", (code,)
            ).fetchone()
            counts[key] = n["n"]
        evasion = conn.execute(
            "SELECT COUNT(*) AS n FROM qa_pairs WHERE code = ? AND flagged = 1", (code,)
        ).fetchone()
        hist = memory.get_credit_history(code)
        facts = memory.get_valid_facts(code)
        return {
            "company": dict(comp),
            # Epic C：credit_history 存履约率快照（口径见记录 reason），非信用评级
            "performance": hist[-1]["score"] if hist else None,
            "performance_note": hist[-1]["reason"] if hist else None,
            "credit_score": hist[-1]["score"] if hist else None,  # 兼容旧前端键
            "credit_history": [dict(r) for r in hist],
            "archive_facts": [dict(r) for r in facts],
            "counts": counts,
            "evasion_flagged": evasion["n"],
            "audit": {k: audit[k] for k in ("confirmed", "mismatch", "not_found")},
        }
    finally:
        conn.close()


@app.get("/api/company/{code}/promises")
def company_promises(code: str):
    _check_company(code)
    conn = get_materials_conn()
    try:
        return _rows(conn, "SELECT * FROM promises WHERE code = ? ORDER BY pub_date", (code,))
    finally:
        conn.close()


@app.get("/api/company/{code}/tone")
def company_tone(code: str):
    _check_company(code)
    conn = get_materials_conn()
    try:
        return _rows(conn, "SELECT * FROM tone_points WHERE code = ? ORDER BY date", (code,))
    finally:
        conn.close()


@app.get("/api/company/{code}/evasion")
def company_evasion(code: str):
    _check_company(code)
    conn = get_materials_conn()
    try:
        return _rows(conn, "SELECT * FROM qa_pairs WHERE code = ? ORDER BY similarity", (code,))
    finally:
        conn.close()


@app.get("/api/company/{code}/materials")
def company_materials(code: str):
    _check_company(code)
    conn = get_materials_conn()
    try:
        rows = _rows(
            conn,
            "SELECT m.id AS material_id, d.id AS doc_id, d.title, d.source,"
            " d.pub_date, d.pages, d.read_pages, m.status, m.tokens,"
            " d.broker, d.platform, d.source_url, d.pdf_url, d.author,"
            " d.report_period, d.doc_status, d.pdf_size, d.downloaded_at"
            " FROM documents d LEFT JOIN materials m ON m.doc_id = d.id"
            " WHERE d.code = ? ORDER BY d.pub_date DESC",
            (code,),
        )
    finally:
        conn.close()
    import json as _json
    for r in rows:
        try:
            r["read_count"] = len(_json.loads(r.pop("read_pages") or "[]"))
        except Exception:
            r["read_count"] = None
    return rows


@app.get("/api/material/{material_id}")
def material_detail(material_id: str):
    conn = get_materials_conn()
    try:
        doc = conn.execute(
            "SELECT d.*, m.tokens FROM documents d JOIN materials m ON m.doc_id = d.id"
            " WHERE m.id = ?",
            (material_id,),
        ).fetchone()
        if doc is None:
            raise HTTPException(404, "material not found")
        audit = conn.execute(
            "SELECT * FROM audit_stats WHERE material_id = ?", (material_id,)
        ).fetchone()
        ext = _rows(
            conn,
            "SELECT field, value, page, status FROM extraction_records WHERE material_id = ?"
            " ORDER BY rowid",
            (material_id,),
        )
        return {
            "material": dict(doc),
            "audit": dict(audit) if audit else None,
            "extraction": ext,
        }
    finally:
        conn.close()


@app.get("/api/doc/{doc_id}/page/{page_no}")
def doc_page(doc_id: str, page_no: int):
    """Epic A：单页原文文本（阅读器侧栏对照）。"""
    conn = get_materials_conn()
    try:
        row = conn.execute(
            "SELECT page, text, chars FROM document_pages"
            " WHERE doc_id = ? AND page = ?", (doc_id, page_no)).fetchone()
        total = conn.execute(
            "SELECT COALESCE(MAX(page),0) AS n FROM document_pages WHERE doc_id = ?",
            (doc_id,)).fetchone()["n"]
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, "page not found")
    return {"doc_id": doc_id, "page": row["page"], "text": row["text"],
            "chars": row["chars"], "total_pages": total}


@app.get("/api/doc/{doc_id}/pdf")
def doc_pdf(doc_id: str):
    """PDF 原文流（前端阅读器内嵌）。路径由 docstore 统一解析（相对路径 +
    旧绝对路径恢复），只允许 PDF_STORE_DIR 下的文件。"""
    from app.pipeline import docstore
    conn = get_materials_conn()
    try:
        row = conn.execute(
            "SELECT title, pdf_path FROM documents WHERE id = ?", (doc_id,)).fetchone()
    finally:
        conn.close()
    if row is None or not row["pdf_path"]:
        raise HTTPException(404, "pdf not downloaded yet")
    path = docstore.resolve_path(row["pdf_path"])
    if path is None:
        raise HTTPException(
            404, "pdf file missing on disk（缓存丢失，点获取原文可自动恢复）")
    try:
        path.resolve().relative_to(docstore.STORE_DIR.resolve())
    except ValueError:
        raise HTTPException(403, "pdf path not allowed")
    # inline：不带 filename（那会触发 attachment 响应导致 iframe 下载而非内嵌）
    return FileResponse(str(path), media_type="application/pdf",
                        headers={"Content-Disposition": "inline"})


@app.get("/api/doc/{doc_id}/pages")
def doc_pages(doc_id: str):
    """阅读器右侧文本层：全部页文本（每页不截断）+ 元信息。"""
    conn = get_materials_conn()
    try:
        doc = conn.execute(
            "SELECT id, title, code, pub_date, pages, broker, platform,"
            " source_url, report_period FROM documents WHERE id = ?",
            (doc_id,)).fetchone()
        rows = conn.execute(
            "SELECT page, text, chars FROM document_pages WHERE doc_id = ?"
            " ORDER BY page", (doc_id,)).fetchall()
    finally:
        conn.close()
    if doc is None:
        raise HTTPException(404, "doc not found")
    return {"doc": dict(doc), "pages": [dict(r) for r in rows]}


@app.post("/api/doc/{doc_id}/ensure_pages")
def doc_ensure_pages(doc_id: str):
    """免 LLM 全文索引补建：已缓存 PDF 的文档提取页文本 + 建 FTS。"""
    from app.pipeline import extract as extract_pipeline
    result = extract_pipeline.ensure_pages(doc_id)
    if not result.get("indexed"):
        raise HTTPException(422, result.get("reason", "无法建立索引"))
    return result


@app.post("/api/doc/{doc_id}/fetch")
def doc_fetch(doc_id: str):
    """下载原文（不消耗 AI 额度）：docstore 统一入口——缓存校验/旧路径
    恢复/重新下载，成功即登记（pdf_ready，带大小/页数/哈希），并顺手
    免 LLM 建全文索引。AI 分析与原文可读彻底解耦。"""
    from app.pipeline import docstore, extract as extract_pipeline
    conn = get_materials_conn()
    try:
        row = conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, "doc not found")
    result = docstore.ensure_pdf(doc_id)
    if result["status"] != "ok":
        raise HTTPException(502, {
            "error_type": result.get("error_type", "upstream_error"),
            "detail": f"下载失败: {result.get('reason', '')[:160]}"})
    # 全文索引免 LLM 补建（失败不影响阅读）
    try:
        idx = extract_pipeline.ensure_pages(doc_id)
        result["indexed"] = idx.get("indexed", False)
        result["index_pages"] = idx.get("pages")
    except Exception:
        result["indexed"] = False
    result["doc_id"] = doc_id
    return result


@app.get("/api/doc/{doc_id}/search")
def doc_search(doc_id: str, q: str):
    """单文档内 FTS 全文检索（doc_id 直接过筛，不先公司后过滤）。"""
    from app.pipeline import extract as extract_pipeline
    conn = get_materials_conn()
    try:
        exists = conn.execute(
            "SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone()
    finally:
        conn.close()
    if exists is None:
        raise HTTPException(404, "doc not found")
    return extract_pipeline.search_pages(q, doc_id=doc_id, limit=12)


@app.get("/api/company/{code}/pages/search")
def company_pages_search(code: str, q: str):
    """Epic A：公司范围内逐页全文检索（FTS5）。"""
    _check_company(code)
    from app.pipeline import extract as extract_pipeline
    return extract_pipeline.search_pages(q, code, limit=15)


@app.get("/api/metrics")
def list_metrics():
    """Epic B：指标口径定义（Dashboard 计算规则提示的数据源）。"""
    from app.pipeline import extract as extract_pipeline
    extract_pipeline.seed_metric_definitions()
    conn = get_materials_conn()
    try:
        return _rows(conn, "SELECT * FROM metric_definitions ORDER BY metric")
    finally:
        conn.close()


@app.get("/api/company/{code}/facts")
def company_facts(code: str):
    """Epic B：财务事实（每条带原文值/口径/报告期/来源/审计状态）。

    只返回审计状态非 mismatch 的？不——如实全返回，status 由前端标注。
    """
    _check_company(code)
    conn = get_materials_conn()
    try:
        return _rows(conn, """
            SELECT f.*, d.title AS source_title, d.pub_date AS source_pub_date
            FROM financial_facts f
            LEFT JOIN materials m ON m.id = f.source_material
            LEFT JOIN documents d ON d.id = m.doc_id
            WHERE f.code = ?
            ORDER BY f.metric, f.period, f.collected_at""", (code,))
    finally:
        conn.close()


@app.get("/api/company/{code}/promise_events")
def company_promise_events(code: str):
    """Epic C：承诺事件时间线（made/verified/broken/expired_unjudged）。"""
    _check_company(code)
    conn = get_materials_conn()
    try:
        return _rows(conn, """
            SELECT pe.*, p.content_zh, p.category, p.due_date, p.status
            FROM promise_events pe JOIN promises p ON p.id = pe.promise_id
            WHERE p.code = ?
            ORDER BY pe.event_date DESC, pe.id DESC""", (code,))
    finally:
        conn.close()


@app.post("/api/material/{material_id}/process")
def process_material(material_id: str, force: bool = False):
    """深读单份材料：下载 PDF → 智能选页 → DeepSeek 抽取 → 落库。

    force=true 时对已 done 的材料强制重读（管道升级后刷新旧抽取结果）。
    """
    from app.pipeline import extract as extract_pipeline

    conn = get_materials_conn()
    try:
        row = conn.execute(
            "SELECT m.id, m.status, d.title, d.source FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE m.id = ?",
            (material_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(404, "material not found")
    if row["status"] == "done" and not force:
        return {"material_id": material_id, "status": "done", "already": True}
    try:
        result = extract_pipeline.process_material(
            material_id, material_id[2:], row["title"], row["source"] or "broker_report")
    except Exception as exc:
        raise HTTPException(502, f"深读失败: {str(exc)[:200]}")
    if result["status"] != "done":
        raise HTTPException(422, result.get("reason", "抽取失败"))
    return result


@app.get("/api/company/{code}/extractions")
def company_extractions(code: str):
    """全公司抽取记录（评级/目标价/现价等字段 + 报告日期），供可视化聚合。"""
    _check_company(code)
    conn = get_materials_conn()
    try:
        return _rows(
            conn,
            "SELECT e.field, e.value, e.page, d.pub_date, d.title"
            " FROM extraction_records e JOIN materials m ON m.id = e.material_id"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE d.code = ? ORDER BY d.pub_date",
            (code,),
        )
    finally:
        conn.close()


@app.post("/api/company/{code}/verify_promises")
def verify_promises(code: str):
    """手动触发承诺核验：用最新已深读定期报告对照全部 pending 承诺。"""
    _check_company(code)
    from app.pipeline import extract as extract_pipeline

    result = extract_pipeline.verify_promises(code)
    # Epic C：手动核验顺带做到期扫描（expired_unjudged 事件化）
    try:
        result["expired"] = extract_pipeline.expire_pending_promises(code)
    except Exception:
        pass
    if result.get("verified", 0) == 0 and result.get("reason"):
        raise HTTPException(422, result["reason"])
    return result


@app.post("/api/company/{code}/process_all")
def start_process_all(code: str):
    """一键分析：后台深读该公司全部 pending 材料（上限 8 份控制成本）。"""
    _check_company(code)
    conn = get_materials_conn()
    try:
        rows = conn.execute(
            "SELECT m.id, d.title, d.source FROM materials m"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE d.code = ? AND m.status = 'pending'"
            " ORDER BY d.pub_date DESC LIMIT 8", (code,)).fetchall()
    finally:
        conn.close()
    if not rows:
        raise HTTPException(422, "没有待深读的材料")
    todo = [(r["id"], r["id"][2:], r["title"], r["source"] or "broker_report")
            for r in rows]

    def run(log) -> dict:
        from app.pipeline import extract as extract_pipeline
        results = []
        for i, (mid, info_code, title, source) in enumerate(todo, 1):
            log(f"[{i}/{len(todo)}] 深读 《{title[:40]}》…")
            try:
                result = extract_pipeline.process_material(mid, info_code, title, source)
                results.append(result)
                if result["status"] == "done":
                    log(f"  ✓ tone={result.get('tone') or '—'}"
                        f" tokens={result.get('tokens') or 0}", "ok")
                else:
                    log(f"  ✗ {result.get('reason', '抽取失败')}", "err")
            except Exception as exc:
                results.append({"material_id": mid, "status": "failed",
                                "reason": str(exc)[:200]})
                log(f"  ✗ {str(exc)[:120]}", "err")
        log(f"完成：{sum(1 for r in results if r['status'] == 'done')}/{len(results)} 份成功", "ok")
        return {"code": code, "processed": results}

    job_id = jobs.start(run, kind=f"批量深读 {code}")
    return {"job_id": job_id, "total": len(todo)}


@app.post("/api/company/{code}/audit_all")
def audit_all(code: str):
    """审计 Agent：对公司全部已深读材料的抽取记录做三态引用核验（存量回填入口）。"""
    _check_company(code)
    from app.pipeline import extract as extract_pipeline

    conn = get_materials_conn()
    try:
        mids = [r["id"] for r in conn.execute(
            "SELECT m.id FROM materials m JOIN documents d ON d.id = m.doc_id"
            " WHERE d.code = ? AND m.status = 'done'", (code,)).fetchall()]
    finally:
        conn.close()
    total = {"audited": 0, "confirmed": 0, "mismatch": 0, "not_found": 0}
    for mid in mids:
        try:
            r = extract_pipeline.audit_material(mid)
            for k in total:
                total[k] += r.get(k, 0)
        except Exception:
            continue
    return {"code": code, "materials": len(mids), **total}


@app.post("/api/company/{code}/chat")
def company_chat(code: str, body: ChatBody, request: Request):
    _check_company(code)
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "question is empty")
    return agent.chat_answer(code, question, body.session_id,
                             username=getattr(request.state, "username", None),
                             doc_id=body.doc_id,
                             mode=body.mode or "library", web=body.web)


@app.get("/api/company/{code}/chat/history")
def company_chat_history(code: str):
    _check_company(code)
    return agent.get_history(code)


# ---- V2.2 会话管理 ----------------------------------------------------------

def _require_user(request: Request) -> str:
    username = getattr(request.state, "username", None)
    if not username:
        raise HTTPException(401, "authentication required")
    return username


@app.get("/api/sessions")
def api_sessions(request: Request, code: str | None = None,
                 include_archived: bool = False):
    """当前用户会话列表（置顶/归档/标题/范围/更新时间）。"""
    return agent.list_sessions(_require_user(request), code, include_archived)


@app.post("/api/sessions")
def api_session_create(body: dict, request: Request):
    username = _require_user(request)
    code = body.get("code") or ""
    doc_id = body.get("doc_id")
    title = (body.get("title") or "").strip() or None
    if code:
        _check_company(code)
    sid = agent._get_or_create_session(code, None, username, doc_id, title)
    return {"session_id": sid}


@app.get("/api/sessions/{session_id}")
def api_session_detail(session_id: int, request: Request):
    data = agent.session_messages(_require_user(request), session_id)
    if data is None:
        raise HTTPException(404, "session not found")
    return data


@app.patch("/api/sessions/{session_id}")
def api_session_update(session_id: int, body: dict, request: Request):
    if not agent.update_session(_require_user(request), session_id, body):
        raise HTTPException(404, "session not found")
    return {"ok": True}


@app.delete("/api/sessions/{session_id}")
def api_session_delete(session_id: int, request: Request):
    if not agent.delete_session(_require_user(request), session_id):
        raise HTTPException(404, "session not found")
    return {"ok": True}


# ---- V2.2 BYOK 模型配置 ------------------------------------------------------

@app.get("/api/llm/profiles")
def llm_profiles(request: Request):
    from app import llm as llm_mod
    username = _require_user(request)
    syscfg = llm_mod.get_provider_config()
    return {"profiles": llm_mod.list_profiles(username),
            "assignments": llm_mod.get_assignments(username),
            "system": {"configured": syscfg["configured"],
                       "provider": syscfg["provider"], "model": syscfg["model"]}}


@app.post("/api/llm/profiles")
def llm_profile_save(body: dict, request: Request):
    from app import llm as llm_mod
    username = _require_user(request)
    pid = body.get("id")
    result = llm_mod.upsert_profile(username, body, int(pid) if pid else None)
    if not result.get("ok"):
        raise HTTPException(422, result.get("error", "保存失败"))
    return result


@app.delete("/api/llm/profiles/{profile_id}")
def llm_profile_delete(profile_id: int, request: Request):
    from app import llm as llm_mod
    if not llm_mod.delete_profile(_require_user(request), profile_id):
        raise HTTPException(404, "profile not found")
    return {"ok": True}


@app.post("/api/llm/profiles/{profile_id}/test")
def llm_profile_test(profile_id: int, request: Request):
    from app import llm as llm_mod
    username = _require_user(request)
    profiles = {p["id"]: p for p in llm_mod.list_profiles(username)}
    row = profiles.get(profile_id)
    if not row:
        raise HTTPException(404, "profile not found")
    # 从加密存储解出该 profile 的 key 做真实连通性测试（不回显明文）
    conn = llm_mod._db()
    try:
        r = conn.execute("SELECT api_key_enc FROM llm_profiles WHERE id = ?",
                         (profile_id,)).fetchone()
    finally:
        conn.close()
    key = llm_mod.decrypt_secret(r["api_key_enc"]) if r else ""
    cfg = {"base_url": row["base_url"], "model": row["model"], "api_key": key}
    return llm_mod.test_connection(cfg)


@app.post("/api/llm/assign")
def llm_assign(body: dict, request: Request):
    from app import llm as llm_mod
    username = _require_user(request)
    task = body.get("task") or "chat"
    pid = body.get("profile_id")
    result = llm_mod.set_assignment(username, task,
                                    int(pid) if pid not in (None, "") else None)
    if not result.get("ok"):
        raise HTTPException(422, result.get("error", "设置失败"))
    return result


@app.get("/api/llm/current")
def llm_current(request: Request, task: str = "chat"):
    """当前生效模型（对话输入框旁的模型选择器用；不回显 key）。"""
    from app import llm as llm_mod
    username = _require_user(request)
    cfg = llm_mod.resolve_config(username, task)
    profiles = llm_mod.list_profiles(username)
    return {"source": cfg["source"], "model": cfg.get("model"),
            "provider": cfg.get("provider"), "configured": cfg["configured"],
            "profile_id": cfg.get("profile_id"),
            "profiles": [{"id": p["id"], "name": p["name"], "model": p["model"],
                          "provider": p["provider"]} for p in profiles],
            "assignments": llm_mod.get_assignments(username)}


def _match_companies(q: str, comps: list[dict]) -> list[dict]:
    """把问题匹配到已覆盖公司：全名/代码 > 银行类缩写（建行/工行/招行式）> 前两字简称。

    简称只在唯一命中时采纳，避免"新华"这类歧义误路由。
    """
    full = [c for c in comps
            if (c["name_zh"] and c["name_zh"] in q) or c["code"] in q]
    if full:
        return full
    bank = [c for c in comps
            if len(c["name_zh"] or "") >= 4 and c["name_zh"].endswith("银行")
            and (c["name_zh"][0] + "行") in q]
    if bank:
        return bank
    short = [c for c in comps
             if c["name_zh"] and len(c["name_zh"]) >= 4 and c["name_zh"][:2] in q]
    if short and len({c["code"] for c in short}) == 1:
        return short
    return []


@app.post("/api/chat/global")
def global_chat(body: GlobalChatBody, request: Request):
    """主页全局对话入口：问题里带了已覆盖公司 → 直接交给该公司 Agent 回答；
    看起来像股票名/代码 → 返回 research 指令让前端走研究流程；
    本轮没提公司但会话里已绑定公司（连续追问）→ 沿用会话公司；
    否则如实说找不到。
    V2.2：接收 session_id 实现真正的连续对话（跨公司复用用户会话）。"""
    q = body.question.strip()
    if not q:
        raise HTTPException(422, "question is empty")
    username = getattr(request.state, "username", None)
    conn = get_materials_conn()
    try:
        comps = [dict(r) for r in conn.execute(
            "SELECT code, name_zh, name_en, last_processed FROM companies"
            " ORDER BY last_processed DESC").fetchall()]
    finally:
        conn.close()
    matched = _match_companies(q, comps)

    # 开放对话模式：不强制库内匹配——带公司名也自由聊（同时更新会话绑定），
    # 不带公司名的公开信息/新闻问题直接开放回答，不再退回"请先选择公司"。
    if (body.mode or "library") == "open":
        if matched:
            result = agent.chat_answer(
                matched[0]["code"], q, body.session_id, username=username,
                force_session=True, mode="open", web=body.web)
            result["type"] = "chat"
            result["company"] = {"code": matched[0]["code"],
                                 "name": matched[0]["name_zh"]}
            return result
        result = agent.chat_answer("", q, body.session_id, username=username,
                                   mode="open", web=body.web)
        result["type"] = "chat"
        return result

    if matched:
        # 同名歧义时取最近处理的一家，前端可展示候选
        target = matched[0]
        result = agent.chat_answer(target["code"], q, body.session_id,
                                   username=username, force_session=True)
        result["type"] = "chat"
        result["company"] = {"code": target["code"], "name": target["name_zh"]}
        result["ambiguous"] = [c["code"] for c in matched[1:]]
        return result
    # 不是已覆盖公司：看是不是股票（东财 suggest），是则让前端走研究流程
    from app.pipeline import eastmoney
    resolved = None
    try:
        resolved = eastmoney.resolve_code(q)
    except Exception:
        resolved = None
    if resolved:
        return {"type": "research", "query": resolved[0],
                "company": {"code": resolved[0], "name": resolved[1]}}
    # 连续追问：本轮问题没带公司名/代码，但会话里最近绑定过已覆盖公司
    # → 沿用那家公司回答（如先发"002594"再问"分析Q3业绩"）。
    if body.session_id and username:
        last_code = agent.get_session_company(username, body.session_id)
        if last_code and any(c["code"] == last_code for c in comps):
            result = agent.chat_answer(last_code, q, body.session_id,
                                       username=username, force_session=True)
            result["type"] = "chat"
            target = next(c for c in comps if c["code"] == last_code)
            result["company"] = {"code": last_code, "name": target["name_zh"]}
            result["continued"] = True
            return result
    return {"type": "none",
            "companies": [{"code": c["code"], "name": c["name_zh"]} for c in comps[:6]]}


@app.get("/api/chat/recent")
def chat_recent(limit: int = 12):
    """最近提问（跨公司，L3 会话），主页展示并可点击回跳。

    会话在 memory.db、公司名在 materials.db，分两步取再拼。
    """
    import sqlite3
    mem = sqlite3.connect(MEMORY_DB)
    mem.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in mem.execute(
            "SELECT s.code, m.content AS question, m.created_at AS asked_at"
            " FROM messages m JOIN sessions s ON s.id = m.session_id"
            " WHERE m.role = 'user' AND s.code IS NOT NULL"
            " ORDER BY m.id DESC LIMIT ?", (max(1, min(limit, 50)) * 3,)).fetchall()]
    finally:
        mem.close()
    names: dict[str, str] = {}
    conn = get_materials_conn()
    try:
        for r in conn.execute("SELECT code, name_zh FROM companies"):
            names[r["code"]] = r["name_zh"]
    finally:
        conn.close()
    out = []
    seen = set()
    for r in rows:
        key = (r["code"], r["question"])
        if key in seen:  # 同一问题只保留最近一次
            continue
        seen.add(key)
        r["company"] = names.get(r["code"], r["code"])
        out.append(r)
        if len(out) >= max(1, min(limit, 50)):
            break
    return out


@app.post("/api/company/{code}/backfill_history")
def backfill_history(code: str, body: dict):
    """补充历史定期报告：抓 N 年内定期报告 + 优先深读年报（最多 2 份控成本）。"""
    _check_company(code)
    years = max(1, min(int(body.get("years") or 3), 5))
    job_id = jobs.start(lambda log: research.backfill_history(code, years, 2, log),
                        kind=f"历史年报补充 {code}")
    return {"job_id": job_id}


@app.get("/api/jobs")
def list_jobs(limit: int = 20):
    """任务中心：最近后台任务状态（SQLite 持久化，重启不丢）。"""
    return jobs.list_jobs(limit)


@app.post("/api/job/{job_id}/cancel")
def cancel_job(job_id: str):
    if not jobs.cancel(job_id):
        raise HTTPException(422, "任务已结束或不存在")
    return {"ok": True}


@app.get("/api/company/{code}/coverage")
def company_coverage(code: str):
    """数据覆盖矩阵：公司 × 年份 × 材料类型（Dashboard/数据管理页用）。"""
    _check_company(code)
    return research.coverage_matrix(code)


@app.get("/api/data_stats")
def data_stats():
    """知识库规模总览：公司/文档/页数/Token/缓存分布/待处理量。"""
    return research.knowledge_stats()


@app.get("/api/recent_activity")
def recent_activity(limit: int = 12):
    """首页「近期研究动态」：最近深读完成的材料 + 最近提问，混合按时间倒序。

    全部来自真实数据，没有动态就不生成条目。
    """
    conn = get_materials_conn()
    names: dict[str, str] = {}
    try:
        for r in conn.execute("SELECT code, name_zh FROM companies"):
            names[r["code"]] = r["name_zh"]
        mats = [dict(r) for r in conn.execute(
            "SELECT d.code, d.title, d.source, d.broker, d.pub_date,"
            " m.processed_at AS ts, m.status"
            " FROM materials m JOIN documents d ON d.id = m.doc_id"
            " WHERE m.processed_at IS NOT NULL"
            " ORDER BY m.processed_at DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        conn.close()
    items = [{"type": "material", "company": names.get(m["code"], m["code"]),
              "code": m["code"], "title": m["title"], "source": m["source"],
              "broker": m["broker"], "ts": m["ts"], "status": m["status"]}
             for m in mats]
    try:
        mem = sqlite3.connect(MEMORY_DB)
        mem.row_factory = sqlite3.Row
        try:
            qs = [dict(r) for r in mem.execute(
                "SELECT s.code, m.content AS question, m.created_at AS asked_at"
                " FROM messages m JOIN sessions s ON s.id = m.session_id"
                " WHERE m.role = 'user' AND s.code IS NOT NULL"
                " ORDER BY m.id DESC LIMIT ?", (limit,)).fetchall()]
        finally:
            mem.close()
        for q in qs:
            items.append({"type": "question", "company": names.get(q["code"], q["code"]),
                          "code": q["code"], "title": q["question"], "ts": q["asked_at"]})
    except Exception:
        pass
    items.sort(key=lambda x: x["ts"] or "", reverse=True)
    return items[:max(1, min(limit, 30))]


@app.get("/api/global_search")
def global_search(q: str):
    """顶栏全局搜索：公司（名称/代码）+ 文档（标题/券商）+ 承诺内容。"""
    term = f"%{q.strip()}%"
    if q.strip() == "":
        return {"companies": [], "documents": [], "promises": []}
    conn = get_materials_conn()
    try:
        companies = _rows(conn,
            "SELECT code, name_zh, sector_zh FROM companies"
            " WHERE name_zh LIKE ? OR name_en LIKE ? OR code LIKE ? LIMIT 8",
            (term, term, term))
        documents = _rows(conn,
            "SELECT d.id AS doc_id, d.code, d.title, d.broker, d.platform,"
            " d.pub_date, d.source FROM documents d"
            " WHERE d.title LIKE ? OR d.broker LIKE ? LIMIT 12", (term, term))
        promises = _rows(conn,
            "SELECT p.id, p.code, p.content_zh, p.status, p.pub_date"
            " FROM promises p WHERE p.content_zh LIKE ? LIMIT 8", (term,))
    finally:
        conn.close()
    return {"companies": companies, "documents": documents, "promises": promises}


def _is_authenticated(request: Request) -> bool:
    return bool(auth.check_token(auth.extract_token(request) or ""))


@app.get("/")
@app.get("/ui")
def ui(request: Request):
    """登录门禁：未登录展示产品介绍 Landing Page；已认证进入工作台。"""
    if _is_authenticated(request):
        return FileResponse(FRONTEND, media_type="text/html")
    return FileResponse(LANDING, media_type="text/html")


@app.get("/index.html")
def index_gated(request: Request):
    """工作台入口：index.html 自带登录层（API 401 时弹出登录框），
    认证由 /api/* 中间件兜底，页面本身不含数据，直接放行。"""
    return FileResponse(FRONTEND, media_type="text/html")


@app.get("/reader.html")
@app.get("/reader")
def reader_page(request: Request):
    """独立阅读器（PDF.js 三栏）。未认证重定向到 Landing（数据接口反正 401）。"""
    if not _is_authenticated(request):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/", status_code=302)
    return FileResponse(FRONTEND_DIR / "reader.html", media_type="text/html")


# 静态资源（js/css/vendor，不含数据；/api/* 仍由认证中间件拦截）。
# 挂在根路径、置于所有 API 路由之后：已注册路由优先命中，其余回落到静态文件。
from fastapi.staticfiles import StaticFiles

app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=False), name="static")
