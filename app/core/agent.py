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
from app.llm import chat, get_provider_config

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
    "4. 涉及具体数值时必须与数据一致。用与用户提问相同的语言回答，简洁分点。"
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


def _gather_context(code: str, question: str = "") -> tuple[dict, dict]:
    """从材料库与记忆库收集该公司的全部可用数据。返回 (context, sources)。"""
    conn = get_materials_conn()
    try:
        comp = conn.execute("SELECT * FROM companies WHERE code = ?", (code,)).fetchone()
        # promises 上下文不暴露 promise id（模型会误把它当材料编号引用）；
        # 引用归属走 material_id
        promises = [dict(r) for r in conn.execute(
            "SELECT material_id, content_zh, category, pub_date, due_date, status,"
            " page, citation, verdict_note FROM promises WHERE code = ? ORDER BY pub_date",
            (code,))]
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
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?", (code,))}
        extractions = [dict(r) for r in conn.execute(
            "SELECT e.material_id, e.field, e.value, e.page FROM extraction_records e"
            " JOIN materials m ON m.id = e.material_id"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?"
            " ORDER BY e.material_id, e.rowid", (code,))]
        facts = [dict(r) for r in conn.execute(
            "SELECT f.metric, f.value_raw, f.unit, f.period, f.page, f.status,"
            " f.source_material, f.caliber_zh FROM financial_facts f"
            " WHERE f.code = ? ORDER BY f.metric, f.period", (code,))]
        docs = [dict(r) for r in conn.execute(
            "SELECT m.id, d.title, d.source, d.pub_date, d.pages FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?", (code,))]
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
        context["evidence_pages"] = [
            {"material_id": e["material_id"], "doc_id": e["doc_id"],
             "title": e["title"], "pub_date": e["pub_date"],
             "page": e["page"], "snippet": e["snippet"]}
            for e in evidence if e.get("material_id")]
    except Exception:
        context["evidence_pages"] = []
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


def _llm_answer(question: str, context: dict, session_messages: list[dict]) -> tuple[str, int]:
    msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
    for m in session_messages[-_MAX_HISTORY:]:
        msgs.append({"role": m["role"], "content": m["content"]})
    msgs.append({
        "role": "user",
        "content": question + "\n\n[结构化数据]\n" + json.dumps(context, ensure_ascii=False),
    })
    out = chat(msgs)
    return out["content"], out["tokens"]


def _save_message(session_id: int, role: str, content: str, tokens: int = 0) -> None:
    mem = get_memory_conn()
    try:
        mem.execute(
            "INSERT INTO messages (session_id, role, content, tokens, created_at)"
            " VALUES (?,?,?,?,?)",
            (session_id, role, content, tokens, datetime.datetime.now().isoformat()))
        mem.execute("UPDATE sessions SET last_active = ? WHERE id = ?",
                    (datetime.datetime.now().isoformat(), session_id))
        mem.commit()
    finally:
        mem.close()


def _get_or_create_session(code: str, session_id: int | None) -> int:
    mem = get_memory_conn()
    try:
        if session_id is not None:
            row = mem.execute("SELECT id FROM sessions WHERE id = ? AND code = ?",
                              (session_id, code)).fetchone()
            if row:
                return row["id"]
        cur = mem.execute(
            "INSERT INTO sessions (code, started_at, last_active) VALUES (?,?,?)",
            (code, datetime.datetime.now().isoformat(), datetime.datetime.now().isoformat()))
        mem.commit()
        return int(cur.lastrowid)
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


def chat_answer(code: str, question: str, session_id: int | None = None) -> dict:
    session_id = _get_or_create_session(code, session_id)
    history = _session_messages(session_id)
    _save_message(session_id, "user", question)

    context, mats = _gather_context(code, question)
    meta = {"mode": "rule", "tokens": 0}
    if get_provider_config()["configured"]:
        try:
            answer, tokens = _llm_answer(question, context, history)
            meta = {"mode": "llm", "tokens": tokens}
        except Exception as exc:  # 网络失败降级，不中断对话
            answer, _ = _rule_answer(question, context, mats)
            meta = {"mode": "rule", "note": f"llm 调用失败，已降级: {exc}"}
    else:
        answer, _ = _rule_answer(question, context, mats)
        meta["note"] = "未配置 LLM_API_KEY，当前为规则模式"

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
    _save_message(session_id, "assistant", answer, meta["tokens"])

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
