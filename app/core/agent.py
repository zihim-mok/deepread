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
    "你是 deepread 平台的投研助手。只能依据用户消息中给定的结构化数据回答，"
    "不得编造任何数字或事实；数据里没有的信息直接说数据里没有。"
    "涉及具体数值时必须与数据一致；引用来源用 [m1] 这样的材料编号标注，"
    "数据里带页码的一并带上页码。用与用户提问相同的语言回答，简洁分点。"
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
        promises = [dict(r) for r in conn.execute(
            "SELECT * FROM promises WHERE code = ? ORDER BY pub_date", (code,))]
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
            "SELECT m.id, d.title, d.source, d.pub_date FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?", (code,))}
        extractions = [dict(r) for r in conn.execute(
            "SELECT e.material_id, e.field, e.value, e.page FROM extraction_records e"
            " JOIN materials m ON m.id = e.material_id"
            " JOIN documents d ON d.id = m.doc_id WHERE d.code = ?"
            " ORDER BY e.material_id, e.rowid", (code,))]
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
        "promises": promises,
        "tone_timeline": tone,
        "flagged_evasion": evasion,
        "archive_facts": [dict(r) for r in memory.get_valid_facts(code)],
        "credit_history": [dict(r) for r in memory.get_credit_history(code)],
    }
    return context, mats


def _material_titles(ids: set, mats: dict) -> list[dict]:
    return [{"id": i, "title": mats[i]["title"], "pub_date": mats[i]["pub_date"]}
            for i in sorted(ids) if i in mats]


def _parse_refs(text: str) -> set:
    # 模型会把多个引用写进同一对括号（[m_x，第1页；m_y，第2页]），
    # 不能按闭合括号解析，直接匹配 m_ 前缀的材料 id。
    return set(re.findall(r"\bm_[A-Za-z0-9_]+", text or ""))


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

    if any(k in q for k in ("信用", "可信", "说到做到")):
        h = context["credit_history"]
        for c in h:
            lines.append(f"{c['as_of']}：{c['score']:.0f} 分 —— {c['reason']}")
        if not lines:
            lines.append("还没有信用分记录。")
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
    ch = context["credit_history"]
    if ch:
        lines.append(f"最新信用分 {ch[-1]['score']:.0f}（{ch[-1]['as_of']}，{ch[-1]['reason']}）。")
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
    # 只展示回答实际引用的材料，不再把全部材料当依据（噪声）
    sources = _material_titles(refs, mats) if refs else []
    _save_message(session_id, "assistant", answer, meta["tokens"])

    return {"session_id": session_id, "answer": answer, "sources": sources, "meta": meta}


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
