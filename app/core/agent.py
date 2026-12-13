"""公司级对话 Agent：用户基于体检单结果追问，回答必须落在 L1/L2 数据上。

两种模式：
- llm：结构化数据注入上下文，模型只允许依据数据回答，引用 [m1] 编号。
- rule：未配置 key 或调用失败时的确定性兜底，关键词路由到数据摘要。

会话与消息写入记忆库（L3），模式与 token 记录在 meta。
"""
from __future__ import annotations

import datetime
import json
import re

from app.core import memory
from app.db.connection import get_materials_conn, get_memory_conn

SYSTEM_PROMPT = (
    "你是 deepread 平台的投研助手。回答只允许依据用户消息中给定的结构化数据"
    "与证据页文本，不得编造任何数字或事实。\n"
    "规则：\n"
    "1. 每个具体数值/事实必须标注来源：[m_xxx]（材料编号），数据带页码的写"
    " [m_xxx 第N页]。材料编号只允许是 materials/extraction_records/financial_facts/"
    "evidence_pages 里的 m_ 开头 id；承诺内容归属到它的 material_id，"
    "不要引用其他形式的内部编号，禁止编造引用。\n"
    "2. 数据里没有的信息直接说「数据里没有」，不要推测。\n"
    "3. 如果给定的证据不足以回答问题，明确回答「库内材料不足以回答这个问题」，"
    "并说明缺什么。\n"
    "4. 涉及具体数值时必须与数据一致。用与用户提问相同的语言回答，简洁分点。\n"
    "5. 如果用户只发来公司名称/代码而没有具体问题：不要罗列材料清单，用一两句话"
    "确认已切换到该公司，再挑 2~3 个最有信息量的方向（如承诺概况、业绩要点）"
    "提示可以追问的内容。"
)

# 开放对话模式：不注入库内数据，回答公开信息/新闻/背景知识
OPEN_SYSTEM_PROMPT = (
    "你是 deepread 平台的投研助手，当前为开放对话模式。\n"
    "规则：\n"
    "1. 你可以回答证据库之外的公开信息问题（公司动态、行业新闻、政策、背景知识），"
    "依据你的自身知识或用户消息中附带的联网检索结果。\n"
    "2. 涉及时效性信息（最近的事件、新闻、经营数据）时，主动说明依据的来源与时间，"
    "不确定或可能过时就明说，不要把旧信息当成最新动态。\n"
    "3. 本模式回答不附 [m_] 编号引用；涉及该公司财务细节、承诺兑现等需要原文证据的"
    "问题时，建议用户切回库内证据模式获得可溯源回答。\n"
    "4. 用与用户提问相同的语言回答，简洁分点。"
)

_MAX_HISTORY = 20  # 回放给模型的历史消息条数上限
_MAX_EXTRACTIONS = 80  # 相关性注入后抽取记录条数上限（全量可能数百条）

# 恒定保留的核心字段：评级/目标价/现价/估值等高频追问点
_CORE_FIELDS = ("rating", "target_price", "current_price", "market_cap",
                "pe", "pb", "eps")


def _select_extractions(question: str, rows: list[dict],
                        cap: int = _MAX_EXTRACTIONS) -> list[dict]:
    """L2 相关性注入：按问题与记录的相关度挑 top-K，而不是全量塞上下文。

    评分：核心字段 +10；问题里的词（英文 token / 中文 2~6 字词）命中
    field 或 value 各 +4。同分保持原顺序，返回时也按原顺序排列。
    """
    if len(rows) <= cap:
        return rows
    q = question.lower()
    kws = set(re.findall(r"[a-z_]{2,}", q)) | set(re.findall(r"[\u4e00-\u9fff]{2,6}", q))
    scored: list[tuple[int, int, dict]] = []
    for idx, r in enumerate(rows):
        field = str(r.get("field") or "").lower()
        value = str(r.get("value") or "")
        score = 10 if field in _CORE_FIELDS else 0
        for kw in kws:
            if kw in field:
                score += 4
            if kw in value:
                score += 4
        scored.append((-score, idx, r))
    scored.sort()
    top_idx = {idx for _, idx, _ in scored[:cap]}
    return [r for i, r in enumerate(rows) if i in top_idx]


def _gather_context(code: str, question: str = "",
                    doc_id: str | None = None) -> tuple[dict, dict]:
    """从材料库与记忆库收集该公司的全部可用数据。doc_id 限定单文档范围。返回 (context, sources)。"""
    conn = get_materials_conn()
    doc_filter = ""
    doc_params: tuple = (code,)
    if doc_id:
        doc_filter = " AND m.doc_id = ?"
        doc_params = (code, doc_id)
    try:
        comp = conn.execute("SELECT * FROM companies WHERE code = ?", (code,)).fetchone()
        # promises 上下文不暴露 promise id（模型会误把它当材料编号引用）；
        # 引用归属走 material_id。文档范围时只取该文档产生的承诺。
        promise_filter = ""
        promise_params: tuple = (code,)
        if doc_id:
            promise_filter = " AND material_id IN (SELECT id FROM materials WHERE doc_id = ?)"
            promise_params = (code, doc_id)
        promises = [dict(r) for r in conn.execute(
            "SELECT material_id, content_zh, category, pub_date, due_date, status,"
            " page, citation, verdict_note FROM promises WHERE code = ?"
            f"{promise_filter} ORDER BY pub_date", promise_params)]
        tone = [dict(r) for r in conn.execute(
            "SELECT * FROM tone_points WHERE code = ? ORDER BY date", (code,))]
        evasion = [dict(r) for r in conn.execute(
            "SELECT * FROM qa_pairs WHERE code = ? AND flagged = 1", (code,))]
        audit = dict(conn.execute(
            "SELECT COALESCE(SUM(confirmed),0) AS confirmed, COALESCE(SUM(mismatch),0) AS mismatch,"
            " COALESCE(SUM(not_found),0) AS not_found FROM audit_stats"
            " WHERE material_id IN (SELECT id FROM materials"
            " WHERE doc_id IN (SELECT id FROM documents WHERE code = ?))", (code,)).fetchone())
        mats = {r["id"]: dict(r) for r in conn.execute(
            "SELECT m.id, d.id AS doc_id, d.title, d.source, d.pub_date, d.broker,"
            " d.platform FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?" + doc_filter,
            doc_params)}
        extractions = [dict(r) for r in conn.execute(
            "SELECT e.material_id, e.field, e.value, e.page FROM extraction_records e"
            " JOIN materials m ON m.id = e.material_id"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?" + doc_filter +
            " ORDER BY e.material_id, e.rowid", doc_params)]
        facts = [dict(r) for r in conn.execute(
            "SELECT f.metric, f.value_raw, f.unit, f.period, f.page, f.status,"
            " f.source_material, f.caliber_zh FROM financial_facts f"
            " WHERE f.code = ? ORDER BY f.metric, f.period", (code,))]
        if doc_id:
            # 文档范围：财务事实限定来源材料
            facts = [f for f in facts
                     if (f.get("source_material") or "") in mats]
        docs = [dict(r) for r in conn.execute(
            "SELECT m.id, d.title, d.source, d.pub_date, d.pages FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?" + doc_filter,
            doc_params)]
        counts = {k: conn.execute(
            f"SELECT COUNT(*) AS n FROM {t} WHERE code = ?", (code,)).fetchone()["n"]
            for k, t in [("promises", "promises"), ("tone_points", "tone_points"),
                         ("qa_pairs", "qa_pairs"), ("materials", "documents")]}
    finally:
        conn.close()

    filtered = _select_extractions(question, extractions)
    context = {
        "company": dict(comp),
        "counts": counts,
        "audit_totals": audit,
        "materials": docs,
        "extraction_records": filtered,
        "extraction_note": (
            f"抽取记录共 {len(extractions)} 条，已按问题相关性筛选出 {len(filtered)} 条"
            if len(extractions) > len(filtered) else ""),
        "financial_facts": facts,
        "promises": promises,
        "tone_timeline": tone,
        "flagged_evasion": evasion,
        "archive_facts": [dict(r) for r in memory.get_valid_facts(code)],
        "performance_history": [dict(r) for r in memory.get_credit_history(code)],
    }
    # Epic D：问题相关页证据注入（FTS 检索全文底座，模型引用页码的底料）
    from app.pipeline import extract as extract_pipeline
    try:
        evidence = extract_pipeline.search_pages(question, code, limit=6)
        rows = [e for e in evidence if e.get("material_id")]
        if doc_id:
            rows = [e for e in rows if e.get("doc_id") == doc_id]
        context["evidence_pages"] = [
            {"material_id": e["material_id"], "doc_id": e["doc_id"],
             "title": e["title"], "pub_date": e["pub_date"],
             "page": e["page"], "snippet": e["snippet"]}
            for e in rows]
    except Exception:
        context["evidence_pages"] = []
    if doc_id:
        context["scope"] = f"仅限文档 {doc_id}（用户正在阅读这份报告，回答必须只基于该文档）"
    return context, mats


def _material_titles(ids: set, mats: dict) -> list[dict]:
    return [{"id": i, "title": mats[i]["title"], "pub_date": mats[i]["pub_date"]}
            for i in sorted(ids) if i in mats]


def _parse_refs(text: str) -> list[dict]:
    """解析回答里的引用，返回 [{material_id, page}]。

    模型会把多个引用写进同一对括号（[m_x，第1页；m_y，第2页]），
    不能按闭合括号解析，直接匹配 m_ 前缀的材料 id，可选携带页码。
    同一材料多个页码都保留（引用页列表），page 为 None 表示未带页码。
    """
    out: dict[str, dict] = {}
    for m in re.finditer(r"\b(m_[A-Za-z0-9_]+)(?:[^m\]]{0,12}?第?\s*(\d{1,4})\s*页)?",
                         text or ""):
        mid, page = m.group(1), m.group(2)
        # 防御：模型偶发引用 promise 类 id（p_m_cninfo_xxx_3），归一到材料 id
        pm = re.fullmatch(r"p_(m_[A-Za-z0-9]+)_\d+", mid)
        if pm:
            mid = pm.group(1)
        entry = out.setdefault(mid, {"material_id": mid, "pages": set()})
        if page and int(page) > 0:
            entry["pages"].add(int(page))
    result = []
    for mid, e in out.items():
        result.append({"material_id": mid,
                       "pages": sorted(e["pages"]) if e["pages"] else None})
    return result


def _citations(refs: list[dict], mats: dict) -> list[dict]:
    """把引用解析成前端可展示/可跳转的 citations（白名单 + 页码校验）。

    - 材料白名单：只收当前公司库内材料，库外编号不给背书。
    - 页码校验：只保留 document_pages 里真实存在的页码；材料没建过
      页索引时如实置 None（不把无效页码当证据）。
    """
    out = []
    valid_mids = {r["material_id"] for r in refs}
    page_map: dict[str, set | None] = {}
    conn = get_materials_conn()
    try:
        for mid in valid_mids:
            doc_id = (mats.get(mid) or {}).get("doc_id")
            if not doc_id:
                continue
            rows = conn.execute(
                "SELECT page FROM document_pages WHERE doc_id = ?", (doc_id,)).fetchall()
            page_map[mid] = {r["page"] for r in rows} if rows else None
    finally:
        conn.close()
    for r in refs:
        m = mats.get(r["material_id"])
        if m is None:
            continue  # 引用了库外编号 → 白名单过滤，不给它背书
        valid_pages = page_map.get(r["material_id"])
        pages = r["pages"]
        if pages and valid_pages:
            pages = [p for p in pages if p in valid_pages] or None
        elif pages and valid_pages is None:
            pages = None  # 无页索引：页码无法证实，如实降级
        out.append({"material_id": r["material_id"], "doc_id": m.get("doc_id"),
                    "title": m["title"], "pub_date": m["pub_date"],
                    "source": m["source"], "broker": m.get("broker"),
                    "platform": m.get("platform"), "pages": pages})
    return out


def _rule_answer(question: str, context: dict, mats: dict) -> tuple[str, list[dict]]:
    """确定性兜底回答：关键词路由到对应数据摘要，全部带材料编号引用。"""
    q = question
    lines: list[str] = []
    used: set = set()

    if any(k in q for k in ("承诺", "兑现")):
        rows = context["promises"]
        for p in rows:
            used.add(p["material_id"])
            status = {"fulfilled": "已兑现", "partial": "部分兑现",
                      "unfulfilled": "未兑现", "pending": "待验证"}.get(p["status"], p["status"])
            page = f"，第{p['page']}页" if p["page"] else ""
            lines.append(f"[{p['material_id']}] {p['content_zh']} —— {status}{page}")
        if not lines:
            lines.append("数据里没有该公司的承诺记录。")
        return "\n".join(lines), _material_titles(used, mats)

    if any(k in q for k in ("回避", "答非所问")):
        rows = context["flagged_evasion"]
        for e in rows:
            used.add(e["material_id"])
            lines.append(f"[{e['material_id']}] 问：{e['question']} 答：{e['answer']}"
                         f"（相似度 {e['similarity']:.0%}，第{e['page']}页）")
        if not lines:
            lines.append("数据里没有标记为疑似回避的问答。")
        return "\n".join(lines), _material_titles(used, mats)

    if any(k in q for k in ("履约", "信用", "可信", "说到做到")):
        h = context["performance_history"]
        for c in h:
            lines.append(f"{c['as_of']}：履约率 {c['score']:.0f}% —— {c['reason']}")
        if not lines:
            lines.append("还没有履约表现记录（无可判定承诺时不给数，不编造）。")
        return "\n".join(lines), []

    if any(k in q for k in ("语气", "乐观", "悲观")):
        for t in context["tone_timeline"]:
            used.add(t["material_id"])
            lines.append(f"[{t['material_id']}] {t['date']}：语气分 {t['tone_score']:.0f}"
                         f"（{t['note_zh'] or '无备注'}）")
        if not lines:
            lines.append("还没有语气数据。")
        return "\n".join(lines), _material_titles(used, mats)

    if any(k in q for k in ("材料", "研报", "年报", "覆盖")):
        for mid, m in mats.items():
            used.add(mid)
            lines.append(f"[{mid}] {m['title']}（{m['source']}，{m['pub_date']}）")
        return "\n".join(lines), _material_titles(used, mats)

    c = context["counts"]
    lines.append(f"覆盖材料 {c['materials']} 份，承诺 {c['promises']} 条，"
                 f"疑似回避 {len(context['flagged_evasion'])} 条。")
    ph = context["performance_history"]
    if ph:
        lines.append(f"最新履约率 {ph[-1]['score']:.0f}%（{ph[-1]['as_of']}，{ph[-1]['reason']}）。")
    return "\n".join(lines), _material_titles(set(mats.keys()), mats)


def _save_message(session_id: int, role: str, content: str, tokens: int = 0,
                  citations: list[dict] | None = None,
                  meta: dict | None = None, model: str | None = None) -> None:
    mem = get_memory_conn()
    try:
        mem.execute(
            "INSERT INTO messages (session_id, role, content, tokens, created_at,"
            " citations, meta, model) VALUES (?,?,?,?,?,?,?,?)",
            (session_id, role, content, tokens,
             datetime.datetime.now().isoformat(),
             json.dumps(citations or [], ensure_ascii=False),
             json.dumps(meta or {}, ensure_ascii=False), model))
        mem.execute("UPDATE sessions SET last_active = ? WHERE id = ?",
                    (datetime.datetime.now().isoformat(), session_id))
        mem.commit()
    finally:
        mem.close()


def _get_or_create_session(code: str, session_id: int | None,
                           username: str | None = None,
                           doc_id: str | None = None,
                           title: str | None = None) -> int:
    mem = get_memory_conn()
    try:
        if session_id is not None:
            # code 为空（开放对话未匹配公司）时只校验会话归属，不强制公司一致
            if code:
                row = mem.execute(
                    "SELECT id FROM sessions WHERE id = ? AND code = ?"
                    " AND (username = ? OR username IS NULL)",
                    (session_id, code, username or "")).fetchone()
            else:
                row = mem.execute(
                    "SELECT id FROM sessions WHERE id = ?"
                    " AND (username = ? OR username IS NULL)",
                    (session_id, username or "")).fetchone()
            if row:
                return row["id"]
        cur = mem.execute(
            "INSERT INTO sessions (code, started_at, last_active, username,"
            " title, doc_id) VALUES (?,?,?,?,?,?)",
            (code, datetime.datetime.now().isoformat(),
             datetime.datetime.now().isoformat(), username or "",
             title or "", doc_id))
        mem.commit()
        return int(cur.lastrowid)
    finally:
        mem.close()


def _rebind_session(session_id: int, username: str, code: str) -> int | None:
    """全局助手：会话跨公司连续——校验归属后把 code 更新为本轮公司。"""
    mem = get_memory_conn()
    try:
        row = mem.execute("SELECT id FROM sessions WHERE id = ? AND username = ?",
                          (session_id, username)).fetchone()
        if not row:
            return None
        mem.execute("UPDATE sessions SET code = ?, last_active = ? WHERE id = ?",
                    (code, datetime.datetime.now().isoformat(), session_id))
        mem.commit()
        return session_id
    finally:
        mem.close()


def get_session_company(username: str, session_id: int) -> str | None:
    """全局助手连续追问：会话里最近一次绑定的公司代码（归属校验）。"""
    mem = get_memory_conn()
    try:
        row = mem.execute("SELECT code FROM sessions WHERE id = ? AND username = ?",
                          (session_id, username)).fetchone()
        return row["code"] if row and row["code"] else None
    finally:
        mem.close()


def _session_messages(session_id: int) -> list[dict]:
    mem = get_memory_conn()
    try:
        rows = mem.execute(
            "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id",
            (session_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        mem.close()


def chat_answer(code: str, question: str, session_id: int | None = None,
                username: str | None = None, doc_id: str | None = None,
                force_session: bool = False,
                mode: str = "library", web: bool = False) -> dict:
    """公司级问答（V2.2：用户会话 + 可选单文档范围 + 结构化引用持久化）。

    force_session=True（全局助手）：忽略 code 变化复用用户的会话，
    把会话 code 更新到本轮匹配到的公司。
    mode="open"：开放对话模式——不注入库内数据，自由回答公开信息问题
    （可选联网检索），回答不带 m_ 引用；库内模式（默认）保持证据守门。
    """
    import sqlite3

    from app.db.connection import MEMORY_DB
    from app.llm import chat as llm_chat, resolve_config

    open_mode = (mode == "open")
    if force_session and session_id is not None and username:
        session_id = _rebind_session(session_id, username, code)
    session_id = _get_or_create_session(code, session_id, username, doc_id)
    history = _session_messages(session_id)
    _save_message(session_id, "user", question)
    # 首条提问自动生成标题（截断，不编造）
    mem = sqlite3.connect(MEMORY_DB)
    try:
        row = mem.execute("SELECT title FROM sessions WHERE id = ?",
                          (session_id,)).fetchone()
        if row and not row[0]:
            mem.execute("UPDATE sessions SET title = ? WHERE id = ?",
                        (question[:24], session_id))
            mem.commit()
    finally:
        mem.close()

    meta: dict = {"mode": "open" if open_mode else "rule", "tokens": 0}
    answer = None
    model_used = None
    citations: list[dict] = []
    cfg = resolve_config(username, "chat")

    if open_mode:
        # 开放对话：模型自身知识（GLM/千问可联网），不注入结构化数据
        if not cfg["configured"]:
            answer = ("开放对话模式需要可用的模型 API（系统默认或个人配置）。\n\n"
                      "请到 设置 → 模型配置 添加，或切回库内证据模式继续提问。")
            meta["note"] = "未配置模型 API"
        else:
            try:
                out = llm_chat(
                    [{"role": "system", "content": OPEN_SYSTEM_PROMPT}] +
                    [{"role": m["role"], "content": m["content"]}
                     for m in history[-_MAX_HISTORY:]] +
                    [{"role": "user", "content": question}],
                    username=username, task="chat", web_search=web)
                answer, tokens = out["content"], out["tokens"]
                model_used = out.get("model")
                meta = {"mode": "open", "tokens": tokens,
                        "source": out.get("source"), "model": model_used,
                        "web": bool(web and out.get("web_search"))}
                if web and not out.get("web_search"):
                    meta["note"] = ("当前模型服务商不支持联网检索，"
                                    "回答基于模型自身知识（有截止时间）")
            except Exception as exc:  # 失败如实提示，不中断会话
                meta["note"] = f"llm 调用失败: {str(exc)[:120]}"
                answer = f"模型调用失败：{str(exc)[:160]}"
        _save_message(session_id, "assistant", answer or "",
                      meta.get("tokens", 0), citations=citations,
                      meta=meta, model=model_used)
        return {"session_id": session_id, "answer": answer or "",
                "citations": citations, "meta": meta}

    context, mats = _gather_context(code, question, doc_id=doc_id)
    meta = {"mode": "rule", "tokens": 0}
    if cfg["configured"]:
        try:
            out = llm_chat(
                [{"role": "system", "content": SYSTEM_PROMPT}] +
                [{"role": m["role"], "content": m["content"]}
                 for m in history[-_MAX_HISTORY:]] +
                [{"role": "user",
                  "content": question + "\n\n[结构化数据]\n"
                  + json.dumps(context, ensure_ascii=False)}],
                username=username, task="chat")
            answer, tokens = out["content"], out["tokens"]
            model_used = out.get("model")
            meta = {"mode": "llm", "tokens": tokens,
                    "source": out.get("source"), "model": model_used}
        except Exception as exc:  # 失败降级，不中断对话
            meta["note"] = f"llm 调用失败，已降级: {str(exc)[:120]}"
    else:
        meta["note"] = "未配置模型 API，当前为规则模式"
    if answer is None:
        answer, _ = _rule_answer(question, context, mats)

    refs = _parse_refs(answer)
    citations = _citations(refs, mats)
    # Epic D 溯源守门：回答含具体数值但没有一条库内引用 → 显式标注未溯源，
    # 不删除内容（保留诚实可见），由前端以警示样式呈现。
    has_numbers = bool(re.search(r"\d[\d,.]*", answer))
    if has_numbers and not citations:
        answer = "⚠️ 以下回答未能溯源到库内材料，请勿直接采信：\n\n" + answer
        meta["unverified"] = True
    # 库内证据为空且模型没有明确拒答 → 附提示
    if not context["evidence_pages"] and not context["extraction_records"] \
            and "不足以" not in answer and "数据里没有" not in answer \
            and meta["mode"] == "llm":
        answer += "\n\n（提示：库内暂无与该问题相关的页级证据，以上回答仅基于结构化汇总。）"
    _save_message(session_id, "assistant", answer, meta.get("tokens", 0),
                  citations=citations, meta=meta, model=model_used)

    return {"session_id": session_id, "answer": answer,
            "citations": citations, "meta": meta}


def get_history(code: str) -> dict:
    mem = get_memory_conn()
    try:
        row = mem.execute(
            "SELECT id FROM sessions WHERE code = ? ORDER BY last_active DESC LIMIT 1",
            (code,)).fetchone()
        if not row:
            return {"session_id": None, "messages": []}
        msgs = [dict(r) for r in mem.execute(
            "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (row["id"], _MAX_HISTORY)).fetchall()]
        msgs.reverse()
        return {"session_id": row["id"], "messages": msgs}
    finally:
        mem.close()


# ---- V2.2 会话管理 API 底座 --------------------------------------------------

def list_sessions(username: str, code: str | None = None,
                  include_archived: bool = False) -> list[dict]:
    """当前用户的会话列表（置顶优先，最近活跃在后）。code 过滤公司范围。"""
    mem = get_memory_conn()
    try:
        sql = ("SELECT s.id, s.code, s.title, s.started_at, s.last_active,"
               " s.pinned, s.archived, s.doc_id,"
               " (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS msg_count"
               " FROM sessions s WHERE s.username = ?")
        params: list = [username]
        if code:
            sql += " AND s.code = ?"
            params.append(code)
        if not include_archived:
            sql += " AND COALESCE(s.archived, 0) = 0"
        sql += " ORDER BY COALESCE(s.pinned, 0) DESC, s.last_active DESC LIMIT 100"
        return [dict(r) for r in mem.execute(sql, params).fetchall()]
    finally:
        mem.close()


def session_messages(username: str, session_id: int) -> dict | None:
    """取单个会话的完整消息（含结构化 citations），归属校验。"""
    mem = get_memory_conn()
    try:
        row = mem.execute(
            "SELECT * FROM sessions WHERE id = ? AND username = ?",
            (session_id, username)).fetchone()
        if not row:
            return None
        msgs = [dict(r) for r in mem.execute(
            "SELECT id, role, content, citations, meta, model, tokens, created_at"
            " FROM messages WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()]
        for m in msgs:
            for key in ("citations", "meta"):
                try:
                    m[key] = json.loads(m[key]) if m[key] else ([] if key == "citations" else {})
                except Exception:
                    m[key] = [] if key == "citations" else {}
        s = dict(row)
        return {"session": s, "messages": msgs}
    finally:
        mem.close()


def update_session(username: str, session_id: int,
                   data: dict) -> bool:
    """改标题/置顶/归档。"""
    mem = get_memory_conn()
    try:
        row = mem.execute("SELECT 1 FROM sessions WHERE id = ? AND username = ?",
                          (session_id, username)).fetchone()
        if not row:
            return False
        sets, vals = [], []
        for key in ("title", "pinned", "archived"):
            if key in data:
                sets.append(f"{key} = ?")
                vals.append(data[key])
        if sets:
            vals.append(session_id)
            mem.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE id = ?", vals)
            mem.commit()
        return True
    finally:
        mem.close()


def delete_session(username: str, session_id: int) -> bool:
    mem = get_memory_conn()
    try:
        row = mem.execute("SELECT 1 FROM sessions WHERE id = ? AND username = ?",
                          (session_id, username)).fetchone()
        if not row:
            return False
        mem.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        mem.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        mem.commit()
        return True
    finally:
        mem.close()
