"""真实抽取管道：研报 PDF → 文本（pypdf）→ DeepSeek 结构化抽取 → L1 落库。

诚实原则：抽取失败或解析不出就落 failed / 空 null，绝不编造。
每份材料的 token 消耗记录进 materials.tokens。
"""
from __future__ import annotations

import io
import json
import re

from pypdf import PdfReader

from app.core import memory
from app.db.connection import get_materials_conn
from app.llm import chat

MAX_CHARS_PER_PAGE = 1600   # 单页截断，防止表格页淹没预算
BROKER_BUDGET = 42000       # 券商研报阅读预算（字符）：35 页深度报告基本全文
PERIODIC_BUDGET = 48000     # 定期报告预算：年报只读相关章节，中报/季报趋近全文
PERIODIC_SCAN_LIMIT = 300   # 年报页数上限保护（超过按前 300 页扫描）

# 智能选页的目标类别：每类给权重，选页时优先保证每个类别至少有一页入选
BROKER_CATEGORIES = {
    "rating":   (5, ("投资评级", "评级", "首次覆盖", "维持", "上调", "下调",
                     "买入", "增持", "减持", "卖出", "优于大市")),
    "target":   (5, ("目标价", "目标估值", "合理估值", "对应PE")),
    "forecast": (4, ("盈利预测", "财务摘要", "财务预测", "每股收益", "EPS",
                     "归母净利润", "营业收入")),
    "logic":    (4, ("核心观点", "投资逻辑", "投资建议", "推荐逻辑", "催化剂", "看点")),
    "valuation":(3, ("估值", "市盈率", "PE", "PB", "DCF", "敏感性分析", "WACC")),
    "risk":     (3, ("风险提示", "风险因素")),
}
PERIODIC_CATEGORIES = {
    "promise":    (6, ("承诺", "分红", "回购", "增持", "限售", "股权激励",
                       "利润分配", "中期分红", "股东回报")),
    "financial":  (4, ("主要会计数据", "经营情况讨论", "营业收入", "归母净利润",
                       "总资产", "净资产收益率")),
    "outlook":    (4, ("经营计划", "发展战略", "展望", "经营目标")),
    "governance": (3, ("公司治理", "募集资金", "关联交易")),
}

EXTRACT_PROMPT = (
    "你是研报抽取器。以下是研报《{title}》按页标注的文本片段（P1、P2…为 PDF 页码）。"
    "只依据文本内容抽取，找不到就填 null，禁止编造。\n"
    "输出 JSON（不要 markdown 代码块）：\n"
    '{{"summary_zh": "3 句以内核心观点摘要", "tone_score": -100到100的整数(语气乐观度),'
    ' "rating": "评级原文或null", "target_price": "目标价原文或null",'
    ' "fields": [{{"field": "字段名(英文)", "value": "原文数值或文字", "page": 页码}}],'
    ' "key_points_page": 关键观点所在页码}}\n\n{text}'
)

PERIODIC_PROMPT = (
    "你是定期报告抽取器。以下是《{title}》中与承诺/分红/回购等相关的页面文本"
    "（P1、P2…为 PDF 页码）。只依据文本内容抽取，找不到就填空数组，禁止编造。\n"
    "输出 JSON（不要 markdown 代码块）：\n"
    '{{"summary_zh": "3 句以内经营要点摘要", "tone_score": -100到100的整数(管理层语气乐观度),'
    ' "promises": [{{"content": "承诺内容一句话", "category": "capacity/revenue/overseas/other",'
    ' "due_date": "期限或null", "citation": "原文逐字引用(≤60字)", "page": 页码}}],'
    ' "fields": [{{"field": "字段名(英文)", "value": "原文数值", "page": 页码}}]}}\n'
    "注意：只有公司明确做出的承诺/计划/目标才算 promise（如分红规划、增持计划、"
    "产能目标、回购方案）；对行业的主观判断不算。\n\n{text}"
)

VERIFY_PROMPT = (
    "你是承诺核验器。以下是该公司此前做出的承诺列表（JSON）和最新一期报告的"
    "相关页面文本（P1、P2…为 PDF 页码）。逐条判断每条旧承诺的当前状态：\n"
    "fulfilled=已兑现 / partial=部分兑现 / unfulfilled=未兑现或公司明确不再推进 /\n"
    "pending=新报告未给出可判断的结果（仍在推进中）。\n"
    "只依据文本判断，文本无法判断就给 pending，禁止编造。\n"
    "输出 JSON（不要 markdown 代码块）：\n"
    '{{"verdicts": [{{"id": "承诺id", "status": "fulfilled/partial/unfulfilled/pending",'
    ' "note": "一句话依据，注明新报告页码"}}]}}\n\n'
    "旧承诺列表: {promises}\n\n新报告文本:\n{text}"
)


def _norm_text(s: str) -> str:
    """归一化：去全部空白。pypdf 抽的文本常在数字/汉字间插空格，比对前先压掉。"""
    return re.sub(r"\s+", "", str(s))


def _value_confirmed(value: str, hay: str) -> bool:
    """严格比对（DR-07 止损）：抽取值是否真的出现在页面文本上。

    - 整值归一化命中 → confirmed
    - 数值类：所有数字 token（去千分位逗号，忽略 ≥2 位）都命中才算 confirmed。
      旧逻辑"任意 token 命中即 confirmed"会把 value="增长 15%" 与仅含
      "15" 的无关页面混同，mismatch 率被系统性低估——反向核验必须全命中。
    - 纯文字值且整值不中 → mismatch
    """
    needle = _norm_text(value)
    if needle and needle in hay:
        return True
    raw_tokens = re.findall(r"\d+(?:[,.]\d+)*", value)
    tokens = []
    for t in raw_tokens:
        t = t.strip(",.")
        if len(t) >= 2:
            tokens.append(t)
    if tokens:
        hay_plain = hay.replace(",", "")
        return all(t in hay or t.replace(",", "") in hay_plain for t in tokens)
    return False


def audit_material(material_id: str) -> dict:
    """审计 Agent：逐条核对抽取记录是否真的出现在其引用页的原文上。

    三态判定（纯文本比对，不花 token）：
    - confirmed  归一化后能在引用页文本中找到该值
    - mismatch   引用页有文字层、页码有效，但找不到该值（引用可疑）
    - not_found  值为 null（诚实空）、无页码或该页无文字层（无从核对）
    结果写 audit_stats 聚合行，并回写每条抽取记录的 status。
    """
    conn = get_materials_conn()
    try:
        rows = conn.execute(
            "SELECT id, value, page FROM extraction_records WHERE material_id = ?",
            (material_id,)).fetchall()
        doc = conn.execute(
            "SELECT d.pdf_path, d.read_pages FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE m.id = ?",
            (material_id,)).fetchone()
    finally:
        conn.close()
    if not rows or doc is None or not doc["pdf_path"]:
        return {"audited": 0, "confirmed": 0, "mismatch": 0, "not_found": 0}

    # 只读引用页（智能选页产物），没有 read_pages 就全文比对
    try:
        selected = json.loads(doc["read_pages"] or "[]")
        selected = [p for p in selected if isinstance(p, int)]
    except Exception:
        selected = []
    try:
        n_pages, all_texts = _extract_page_texts(doc["pdf_path"])
    except Exception:
        return {"audited": 0, "confirmed": 0, "mismatch": 0, "not_found": 0}
    if not selected:
        selected = list(range(1, n_pages + 1))
    page_text = {p: _norm_text(all_texts[p - 1]) for p in selected
                 if 0 < p <= len(all_texts)}

    counts = {"confirmed": 0, "mismatch": 0, "not_found": 0}
    verdicts: list[tuple[str, str]] = []
    for r in rows:
        value = _clean_str(r["value"], 120)
        page = r["page"]
        if value is None or not page or page not in page_text:
            status = "not_found"
        elif _value_confirmed(value, page_text[page]):
            status = "confirmed"
        else:
            status = "mismatch"
        counts[status] += 1
        verdicts.append((r["id"], status))

    conn = get_materials_conn()
    try:
        for rec_id, status in verdicts:
            conn.execute("UPDATE extraction_records SET status = ? WHERE id = ?",
                         (status, rec_id))
        conn.execute(
            "INSERT OR REPLACE INTO audit_stats VALUES (?,?,?,?)",
            (material_id, counts["confirmed"], counts["mismatch"],
             counts["not_found"]))
        conn.commit()
    finally:
        conn.close()
    return {"audited": len(rows), **counts}


def _credit_snapshot(code: str) -> None:
    """承诺核验后按台账现状记信用分（L2 credit_history）。

    有可判定的承诺才记分：base 50 + 已兑现 12 + 部分 6 − 未兑现 15，封顶 100。
    全部 pending 时不记分（不编造）。同一天重复核验只更新当天记录。
    """
    conn = get_materials_conn()
    try:
        stats = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM promises WHERE code = ?"
            " GROUP BY status", (code,)).fetchall()}
    finally:
        conn.close()
    ful = stats.get("fulfilled", 0)
    part = stats.get("partial", 0)
    unf = stats.get("unfulfilled", 0)
    judged = ful + part + unf
    if not judged:
        return
    pending = stats.get("pending", 0)
    score = min(100.0, max(0.0, 50 + 12 * ful + 6 * part - 15 * unf))
    reason = (f"承诺台账 {judged + pending} 条：已兑现 {ful}、部分 {part}、"
              f"未兑现 {unf}，其余 {pending} 条待验证")
    memory.record_credit(code, score, reason)


def _run_verify(code: str, old_rows: list, text: str,
                token_material_id: str) -> dict:
    """承诺核验共用实现：old_rows 为待核验的 pending 承诺行，
    text 为对照报告文本，token 记到 token_material_id 名下。"""
    if not old_rows:
        return {"verified": 0, "reason": "no pending promises"}
    if not text.strip():
        return {"verified": 0, "reason": "no text"}

    plist = [{"id": r["id"], "content": r["content_zh"],
              "promised_on": r["promised_on"], "due": r["due_date"]}
             for r in old_rows]
    out = chat([{
        "role": "user",
        "content": VERIFY_PROMPT.format(
            promises=json.dumps(plist, ensure_ascii=False), text=text),
    }], temperature=0.1)
    data = _parse_json_loose(out["content"])
    if data is None:
        return {"verified": 0, "reason": "parse failed", "tokens": out["tokens"]}

    conn = get_materials_conn()
    try:
        n = 0
        for v in (data.get("verdicts") or []):
            if not isinstance(v, dict) or v.get("id") not in {r["id"] for r in old_rows}:
                continue
            status = v.get("status")
            if status not in ("fulfilled", "partial", "unfulfilled", "pending"):
                continue
            conn.execute(
                "UPDATE promises SET status = ?, verdict_note = ? WHERE id = ?",
                (status, _clean_str(v.get("note"), 200), v["id"]))
            n += 1
        # 核验消耗并入材料 token 账本
        conn.execute(
            "UPDATE materials SET tokens = tokens + ? WHERE id = ?",
            (out["tokens"], token_material_id))
        conn.commit()
    finally:
        conn.close()
    # 承诺台账有新判定 → 重算信用分（L2）
    try:
        _credit_snapshot(code)
    except Exception:
        pass
    return {"verified": n, "tokens": out["tokens"]}


def verify_promises_vs(material_id: str, code: str, new_text: str) -> dict:
    """拿新报告文本逐条核验该公司更早期报告做出的 pending 承诺。"""
    conn = get_materials_conn()
    try:
        new_doc = conn.execute(
            "SELECT d.pub_date FROM materials m JOIN documents d ON d.id = m.doc_id"
            " WHERE m.id = ?", (material_id,)).fetchone()
        old = conn.execute(
            "SELECT p.id, p.content_zh, p.due_date, d.pub_date AS promised_on"
            " FROM promises p JOIN materials m ON m.id = p.material_id"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE p.code = ? AND p.status = 'pending' AND d.pub_date < ?"
            " ORDER BY d.pub_date",
            (code, new_doc["pub_date"])).fetchall()
    finally:
        conn.close()
    return _run_verify(code, old, new_text, material_id)


def verify_promises_for_material(material_id: str, code: str, text: str) -> dict:
    """核验指定材料自身做出的 pending 承诺（DR-08 止损）。

    场景：旧报告后深读、库中已有更新的定期报告时，用那份更新报告的
    文本核验本材料刚入库的承诺。旧 verify_promises_vs 在这里语义错位：
    它会去找"比本材料更早"的承诺（本材料自己的承诺恰好被 pub_date 条件
    排除），导致反向核验永远核不到刚入库的新承诺。
    """
    conn = get_materials_conn()
    try:
        rows = conn.execute(
            "SELECT p.id, p.content_zh, p.due_date, d.pub_date AS promised_on"
            " FROM promises p JOIN materials m ON m.id = p.material_id"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE p.material_id = ? AND p.status = 'pending'",
            (material_id,)).fetchall()
    finally:
        conn.close()
    return _run_verify(code, rows, text, material_id)


def verify_promises(code: str) -> dict:
    """对指定公司执行一次承诺核验：用最新已深读的定期报告文本对照旧承诺。"""
    from app.db.connection import get_materials_conn as _conn
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT m.id, d.pdf_path FROM materials m"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE d.code = ? AND d.source = 'periodic_report'"
            "   AND m.status = 'done' AND d.pdf_path IS NOT NULL"
            " ORDER BY d.pub_date DESC LIMIT 1", (code,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"verified": 0, "reason": "no processed periodic report"}
    _, text, _ = _pdf_pages_text_periodic(row["pdf_path"])
    return verify_promises_vs(row["id"], code, text)


def _backfill_verify(material_id: str, code: str, base_result: dict | None) -> dict | None:
    """反向核验：本材料比库中已深读的定期报告更早时，用更新的报告文本
    核验本材料刚入库的 pending 承诺。返回合并后的核验摘要（无活可干时 None）。

    场景：深读顺序按 pub_date DESC，新报告先读。等旧报告（承诺来源）后读时，
    新报告的核验窗口已经过去——旧承诺永远错过。此函数在旧报告深读完成后，
    找一份比它更新的已深读定期报告，回头核验。
    """
    conn = get_materials_conn()
    try:
        newer = conn.execute(
            "SELECT m.id, d.pdf_path, d.pub_date FROM materials m"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE d.code = ? AND d.source = 'periodic_report'"
            "   AND m.status = 'done' AND d.pdf_path IS NOT NULL"
            "   AND d.pub_date > (SELECT pub_date FROM documents"
            "        WHERE id = (SELECT doc_id FROM materials WHERE id = ?))"
            " ORDER BY d.pub_date ASC", (code, material_id)).fetchone()
    finally:
        conn.close()
    if newer is None:
        return None
    _, text, _ = _pdf_pages_text_periodic(newer["pdf_path"])
    # DR-08 止损：核验目标是本材料（旧报告）刚入库的 pending 承诺，
    # 而不是"比本材料更早"的承诺（后者是 verify_promises_vs 的正向语义）。
    result = verify_promises_for_material(material_id, code, text)
    merged = {"verified": (base_result or {}).get("verified", 0) + result.get("verified", 0),
              "tokens": (base_result or {}).get("tokens", 0) + result.get("tokens", 0)}
    return merged


def _extract_page_texts(pdf_path, scan_limit: int | None = None) -> tuple[int, list[str]]:
    """pypdf 提取全部页面文本（含页数）。扫描件页面文本为空串。"""
    reader = PdfReader(str(pdf_path))
    pages = reader.pages[:scan_limit] if scan_limit else reader.pages
    texts: list[str] = []
    for page in pages:
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        texts.append(re.sub(r"\s+", " ", text)[:MAX_CHARS_PER_PAGE])
    return len(reader.pages), texts


def _smart_select(texts: list[str], categories: dict, budget: int) -> list[int]:
    """智能选页：预算装得下→全读；装不下→按类别覆盖优先 + 得分填充。

    返回入选页的 0 基索引（升序）。这是 L0→L1 检索精读的完整形态：
    先全文扫描定位，再把预算花在与抽取目标最相关的页面上。
    """
    nonempty = [i for i, t in enumerate(texts) if t]
    # 预算装得下：整份全读
    if sum(len(texts[i]) for i in nonempty) <= budget:
        return nonempty

    used, chosen = 0, set()

    def _take(i: int) -> None:
        nonlocal used
        if i in chosen or used + len(texts[i]) > budget:
            return
        chosen.add(i)
        used += len(texts[i])

    # 逐类别保证覆盖：每个类别得分最高的页先入选（评级/承诺类页面绝不缺席）
    for cat, (weight, keywords) in sorted(
            categories.items(), key=lambda kv: -kv[1][0]):
        best, best_score = None, 0
        for i in nonempty:
            s = sum(texts[i].count(k) for k in keywords) * weight
            if s > best_score:
                best, best_score = i, s
        if best is not None:
            _take(best)

    # 首页固定入选（研报首页有评级表/目标价，定期报告首页有要点摘要）
    if nonempty:
        _take(nonempty[0])

    # 剩余预算按得分填充
    def _score(i: int) -> int:
        s = 0
        for _, (weight, keywords) in categories.items():
            s += sum(texts[i].count(k) for k in keywords) * weight
        return s

    ranked = sorted(nonempty, key=lambda i: (-_score(i), i))
    for i in ranked:
        if used >= budget:
            break
        _take(i)
    return sorted(chosen)


def _pdf_pages_text(pdf_path) -> tuple[int, str, list[int]]:
    """券商研报：全文扫描 → 智能选页 → 按页标注文本。返回 (总页数, 文本, 入选页)。"""
    n, texts = _extract_page_texts(pdf_path)
    chosen = _smart_select(texts, BROKER_CATEGORIES, BROKER_BUDGET)
    parts = [f"P{i + 1}: {texts[i]}" for i in chosen if texts[i]]
    return n, "\n".join(parts), [i + 1 for i in chosen]


def _pdf_pages_text_periodic(pdf_path) -> tuple[int, str, list[int]]:
    """定期报告：全文扫描（上限保护）→ 按承诺/财务等类别智能选页。"""
    n, texts = _extract_page_texts(pdf_path, scan_limit=PERIODIC_SCAN_LIMIT)
    chosen = _smart_select(texts, PERIODIC_CATEGORIES, PERIODIC_BUDGET)
    parts = [f"P{i + 1}: {texts[i]}" for i in chosen if texts[i]]
    return n, "\n".join(parts), [i + 1 for i in chosen]


def _parse_json_loose(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(json)?|```$", "", text, flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _clean_page(page) -> int | None:
    """页码字段收敛为 int：list 取首个数字元素，其余返回 None。"""
    if isinstance(page, (list, tuple)):
        page = next((p for p in page if isinstance(p, int)), None)
    return page if isinstance(page, int) else None


def _clean_str(v, limit: int) -> str | None:
    """把模型输出的任意 JSON 值收敛为定长字符串（list/dict 拼接，数字转 str）。"""
    if v in (None, "null", ""):
        return None
    if isinstance(v, (list, tuple)):
        v = "；".join(str(x) for x in v)
    elif isinstance(v, dict):
        v = json.dumps(v, ensure_ascii=False)
    return str(v)[:limit]


def process_material(material_id: str, info_code: str, title: str,
                     source: str = "broker_report") -> dict:
    """下载（若未缓存）→ 抽文本 → LLM 抽取 → 落库。返回处理摘要。"""
    from app.pipeline import cninfo, eastmoney

    if source == "periodic_report":
        pdf_path = cninfo.download_pdf(info_code)
        pages, text, read_pages = _pdf_pages_text_periodic(pdf_path)
        prompt = PERIODIC_PROMPT
    else:
        pdf_path = eastmoney.download_pdf(info_code)
        pages, text, read_pages = _pdf_pages_text(pdf_path)
        prompt = EXTRACT_PROMPT
    if not text.strip():
        _mark(material_id, "failed", 0)
        return {"material_id": material_id, "status": "failed", "reason": "无文字层（扫描件）"}

    out = chat([{
        "role": "user",
        "content": prompt.format(title=title, text=text),
    }], temperature=0.1)
    data = _parse_json_loose(out["content"])
    if data is None:
        _mark(material_id, "failed", out["tokens"])
        return {"material_id": material_id, "status": "failed", "reason": "模型输出解析失败"}

    conn = get_materials_conn()
    try:
        conn.execute(
            "UPDATE documents SET pages = ?, pdf_path = ?, read_pages = ? WHERE id ="
            " (SELECT doc_id FROM materials WHERE id = ?)",
            (pages, str(pdf_path), json.dumps(read_pages), material_id))
        conn.execute("UPDATE materials SET status = 'done', tokens = ?,"
                     " processed_at = datetime('now','localtime') WHERE id = ?",
                     (out["tokens"], material_id))
        conn.execute("DELETE FROM extraction_records WHERE material_id = ?", (material_id,))
        fields = data.get("fields") or []
        rows = []
        for i, f in enumerate(fields[:20]):
            if not isinstance(f, dict):
                continue
            page = f.get("page")
            rows.append((f"e_{material_id}_{i}", material_id,
                         _clean_str(f.get("field"), 60) or "",
                         _clean_str(f.get("value"), 120),
                         _clean_page(page),
                         None))  # 三态由审计 Agent 核定，不预设
        if data.get("rating"):
            rows.append((f"e_{material_id}_r", material_id, "rating",
                         _clean_str(data["rating"], 40),
                         _clean_page(data.get("key_points_page")), None))
        if data.get("target_price"):
            rows.append((f"e_{material_id}_t", material_id, "target_price",
                         _clean_str(data["target_price"], 40),
                         _clean_page(data.get("key_points_page")), None))
        if rows:
            conn.executemany("INSERT OR REPLACE INTO extraction_records VALUES (?,?,?,?,?,?)", rows)
        # 定期报告：承诺事项入台账（L1 → promises，状态 pending 待跨期核验）
        doc_row = conn.execute(
            "SELECT d.code, d.pub_date FROM materials m"
            " JOIN documents d ON d.id = m.doc_id WHERE m.id = ?",
            (material_id,)).fetchone()
        n_promises = 0
        # 重读时先清空该材料的旧承诺，防止条数变少时残留过期行
        conn.execute("DELETE FROM promises WHERE material_id = ?", (material_id,))
        for j, p in enumerate((data.get("promises") or [])[:10]):
            if not isinstance(p, dict) or not p.get("content"):
                continue
            conn.execute(
                "INSERT OR REPLACE INTO promises VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (f"p_{material_id}_{j}", doc_row["code"], material_id,
                 _clean_str(p.get("content"), 200) or "",
                 _clean_str(p.get("category"), 20) or "other",
                 doc_row["pub_date"], _clean_str(p.get("due_date"), 30),
                 "pending", _clean_page(p.get("page")),
                 _clean_str(p.get("citation"), 300), None))
            n_promises += 1
        # 语气时序（真实抽取结果）
        tone = data.get("tone_score")
        if isinstance(tone, (int, float)) and -100 <= tone <= 100:
            doc = conn.execute(
                "SELECT d.pub_date, d.code FROM materials m JOIN documents d ON d.id = m.doc_id"
                " WHERE m.id = ?", (material_id,)).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO tone_points VALUES (?,?,?,?,?,?)",
                (f"t_{material_id}", doc["code"], material_id, doc["pub_date"],
                 float(tone), _clean_str(data.get("summary_zh"), 80) or ""))
        conn.commit()
    finally:
        conn.close()

    # 定期报告：自动核验此前承诺（E2 承诺兑现追踪）
    verify_result = None
    if source == "periodic_report":
        try:
            verify_result = verify_promises_vs(material_id, doc_row["code"], text)
        except Exception:
            verify_result = {"verified": 0, "reason": "verify error"}
        # 反向核验：本报告若比库中已深读报告更早（深读顺序时序错位——
        # DESC 排序让新报告先读，旧报告的承诺入库时错过新报告核验窗口），
        # 则用库中更新的已深读定期报告文本回核本报告的新承诺。
        try:
            verify_result = _backfill_verify(
                material_id, doc_row["code"], verify_result) or verify_result
        except Exception:
            pass

    # 审计 Agent：逐条核对抽取记录与引用页原文（三态，不花 token）
    audit_result = {"audited": 0, "confirmed": 0, "mismatch": 0, "not_found": 0}
    try:
        audit_result = audit_material(material_id)
    except Exception:
        pass

    return {"material_id": material_id, "status": "done", "tokens": out["tokens"],
            "summary": data.get("summary_zh"), "tone": data.get("tone_score"),
            "rating": data.get("rating"), "target_price": data.get("target_price"),
            "promises": n_promises, "verified": (verify_result or {}).get("verified", 0),
            "audit": audit_result,
            "read_pages": len(read_pages), "total_pages": pages}


def _mark(material_id: str, status: str, tokens: int) -> None:
    conn = get_materials_conn()
    try:
        conn.execute("UPDATE materials SET status = ?, tokens = ? WHERE id = ?",
                     (status, tokens, material_id))
        conn.commit()
    finally:
        conn.close()
