"""真实抽取管道：研报 PDF → 文本（pypdf）→ DeepSeek 结构化抽取 → L1 落库。

诚实原则：抽取失败或解析不出就落 failed / 空 null，绝不编造。
每份材料的 token 消耗记录进 materials.tokens。
"""
from __future__ import annotations

import datetime
import io
import json
import pathlib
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
    "你是定期报告抽取器。以下是《{title}》中与承诺/财务/分红/回购等相关的页面文本"
    "（P1、P2…为 PDF 页码）。只依据文本内容抽取，找不到就填空数组或 null，禁止编造。\n"
    "输出 JSON（不要 markdown 代码块）：\n"
    '{{"summary_zh": "3 句以内经营要点摘要", "tone_score": -100到100的整数(管理层语气乐观度),'
    ' "period": "本报告的报告期(格式 YYYY-12-31 年报 / YYYY-06-30 中报 /'
    ' YYYY-03-31 一季报 / YYYY-09-30 三季报，从文本推断，找不到填 null)",'
    ' "promises": [{{"content": "承诺内容一句话", "category": "capacity/revenue/overseas/other",'
    ' "due_date": "期限或null", "citation": "原文逐字引用(≤60字)", "page": 页码}}],'
    ' "fields": [{{"field": "字段名(英文)", "value": "原文数值", "page": 页码}}]}}\n'
    "财务字段纪律（严格遵守）：\n"
    "1. 只取「主要会计数据」表格里的数值，禁止取管理层讨论文字段落里的数字；\n"
    "2. 归母净利润用 net_profit，扣非归母净利润用 net_profit_deducted，不要混；\n"
    "3. revenue 只取利润表/会计数据表的营业收入（年报/中报即累计值），"
    "不要取同比增速（增速是百分数，不属于金额字段）；\n"
    "4. 每个数值只报一次，本期值优先；page 填该数值所在页。\n"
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
    from app.pipeline import docstore
    real_path = docstore.resolve_path(doc["pdf_path"])
    if not real_path:
        return {"audited": 0, "confirmed": 0, "mismatch": 0, "not_found": 0}
    try:
        n_pages, all_texts = _extract_page_texts(real_path)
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
    # Epic B：财务事实与抽取记录同规则回写三态
    try:
        audit_financial_facts(material_id, page_text)
    except Exception:
        pass
    return {"audited": len(rows), **counts}


def _run_verify(code: str, old_rows: list, text: str,
                token_material_id: str) -> dict:
    """承诺核验共用实现：old_rows 为待核验承诺行，text 为对照报告文本，
    token 记到 token_material_id 名下。

    Epic C 事件化：每次状态变更写 promise_events；fulfilled→unfulfilled
    记 broken（再度违背追踪）；无变化不记事件。
    """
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
        old_by_id = {r["id"]: r for r in old_rows}
        for v in (data.get("verdicts") or []):
            if not isinstance(v, dict) or v.get("id") not in old_by_id:
                continue
            status = v.get("status")
            if status not in ("fulfilled", "partial", "unfulfilled", "pending"):
                continue
            prev = old_by_id[v["id"]]["status"]
            note = _clean_str(v.get("note"), 200)
            conn.execute(
                "UPDATE promises SET status = ?, verdict_note = ? WHERE id = ?",
                (status, note, v["id"]))
            if status != prev and status != "pending":
                # 状态推进：verified 事件；已兑现后又判未兑现 = broken
                event = "broken" if (prev == "fulfilled"
                                     and status == "unfulfilled") else "verified"
                conn.execute(
                    "INSERT INTO promise_events (promise_id,event_type,event_date,"
                    "source_material,note) VALUES (?,?,?,?,?)",
                    (v["id"], event, datetime.date.today().isoformat(),
                     token_material_id, f"{prev} → {status}；{note or ''}"))
            n += 1
        # 核验消耗并入材料 token 账本
        conn.execute(
            "UPDATE materials SET tokens = tokens + ? WHERE id = ?",
            (out["tokens"], token_material_id))
        conn.commit()
    finally:
        conn.close()
    # 承诺台账有新判定 → 重算履约表现（Epic C 口径）
    try:
        _performance_snapshot(code)
    except Exception:
        pass
    return {"verified": n, "tokens": out["tokens"]}


def verify_promises_vs(material_id: str, code: str, new_text: str) -> dict:
    """拿新报告文本核验该公司更早期报告做出的承诺（Epic C：不止 pending）。

    核验范围 = pending（首次判定）+ partial（能否转正）+ fulfilled
    （再度违背检测）。fulfilled 满期很久的报告重复核验无害：状态不变
    就不记事件、不刷台账。
    """
    conn = get_materials_conn()
    try:
        new_doc = conn.execute(
            "SELECT d.pub_date FROM materials m JOIN documents d ON d.id = m.doc_id"
            " WHERE m.id = ?", (material_id,)).fetchone()
        old = conn.execute(
            "SELECT p.id, p.content_zh, p.due_date, p.status, d.pub_date AS promised_on"
            " FROM promises p JOIN materials m ON m.id = p.material_id"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE p.code = ? AND p.status IN ('pending','partial','fulfilled')"
            " AND d.pub_date < ?"
            " ORDER BY d.pub_date",
            (code, new_doc["pub_date"])).fetchall()
    finally:
        conn.close()
    return _run_verify(code, old, new_text, material_id)


def verify_promises_for_material(material_id: str, code: str, text: str) -> dict:
    """核验指定材料自身做出的承诺（DR-08 止损，Epic C 事件化）。

    场景：旧报告后深读、库中已有更新的定期报告时，用那份更新报告的
    文本核验本材料刚入库的承诺。
    """
    conn = get_materials_conn()
    try:
        rows = conn.execute(
            "SELECT p.id, p.content_zh, p.due_date, p.status, d.pub_date AS promised_on"
            " FROM promises p JOIN materials m ON m.id = p.material_id"
            " JOIN documents d ON d.id = m.doc_id"
            " WHERE p.material_id = ? AND p.status IN ('pending','partial','fulfilled')",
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
    from app.pipeline import docstore
    _p = docstore.resolve_path(row["pdf_path"])
    if not _p:
        return {"verified": 0, "reason": "pdf 文件缺失"}
    _, text, _ = _pdf_pages_text_periodic(_p)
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
    from app.pipeline import docstore
    _p = docstore.resolve_path(newer["pdf_path"])
    if not _p:
        return None
    _, text, _ = _pdf_pages_text_periodic(_p)
    # DR-08 止损：核验目标是本材料（旧报告）刚入库的 pending 承诺，
    # 而不是"比本材料更早"的承诺（后者是 verify_promises_vs 的正向语义）。
    result = verify_promises_for_material(material_id, code, text)
    merged = {"verified": (base_result or {}).get("verified", 0) + result.get("verified", 0),
              "tokens": (base_result or {}).get("tokens", 0) + result.get("tokens", 0)}
    return merged


def _extract_page_texts(pdf_path, scan_limit: int | None = None,
                        keep_full: bool = False) -> tuple[int, list[str]]:
    """pypdf 提取全部页面文本（含页数）。扫描件页面文本为空串。

    keep_full=True 供全文底座存档（不截断）；默认截断防表格页淹没 LLM 预算。
    """
    reader = PdfReader(str(pdf_path))
    pages = reader.pages[:scan_limit] if scan_limit else reader.pages
    texts: list[str] = []
    for page in pages:
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        limit = None if keep_full else MAX_CHARS_PER_PAGE
        if limit:
            text = text[:limit]
        texts.append(re.sub(r"\s+", " ", text))
    return len(reader.pages), texts


# ---- Epic A 全文底座：逐页落库 + FTS 检索 ----

def store_pages(material_id: str, pdf_path) -> int:
    """逐页原文文本落库（document_pages + FTS 双写）。重读时全量替换。"""
    n, texts = _extract_page_texts(pdf_path, keep_full=True)
    conn = get_materials_conn()
    try:
        doc_id = conn.execute(
            "SELECT doc_id FROM materials WHERE id = ?", (material_id,)
        ).fetchone()["doc_id"]
        conn.execute("DELETE FROM document_pages WHERE doc_id = ?", (doc_id,))
        conn.execute("DELETE FROM document_pages_fts WHERE doc_id = ?", (doc_id,))
        conn.executemany(
            "INSERT INTO document_pages VALUES (?,?,?,?)",
            [(doc_id, i + 1, t, len(t)) for i, t in enumerate(texts)])
        conn.executemany(
            "INSERT INTO document_pages_fts (doc_id, page, text) VALUES (?,?,?)",
            [(doc_id, i + 1, t) for i, t in enumerate(texts) if t])
        conn.commit()
    finally:
        conn.close()
    return n


_FTS_STOPWORDS = {"的", "了", "在", "是", "和", "与", "及", "对", "把", "被", "有", "无",
                  "哪些", "什么", "怎么", "如何", "多少", "请", "请问", "公司", "报告",
                  "情况", "方面", "进行", "以及", "还是", "或者", "关于", "其中",
                  "the", "and", "for", "what", "which", "how", "are", "with"}


def _fts_terms(query: str) -> list[str]:
    """从自然语言问题提取检索词：按标点/空白切分 + 停用词过滤。

    trigram tokenizer 要求词元 ≥3 字符才有意义；过短的整体查询降级 LIKE。
    """
    raw = re.split(r"[\s，。；、？！?!,.:：;（）()\[\]【】\"'“”·]+", query.strip())
    terms: list[str] = []
    for t in raw:
        t = t.strip()
        if not t or t.lower() in _FTS_STOPWORDS:
            continue
        if len(t) >= 3:  # 长词元直接用；「海外收入占比」这类整短语比切碎更好
            terms.append(t)
        elif len(t) == 2:
            terms.append(t)
    # 去重保序；长词优先（短语命中比单字命中相关）
    seen = set()
    return [t for t in sorted(terms, key=len, reverse=True)
            if not (t in seen or seen.add(t))]


def search_pages(query: str, code: str | None = None, limit: int = 8,
                 doc_id: str | None = None) -> list[dict]:
    """FTS5 全文检索（trigram：中文 ≥3 字子串），返回
    [{doc_id, material_id, title, pub_date, page, snippet}]。

    自然语言问题先做关键词提取（_fts_terms），多词 OR 提召回、
    按 bm25 rank 排相关性；单文档检索用 doc_id 过滤（不是先公司再过滤，
    避免同公司多文档互相挤占限额）。trigram 无效或语法错误时降级 LIKE。
    """
    q = query.strip()
    if not q:
        return []
    terms = _fts_terms(q)
    if not terms:
        terms = [q]
    conn = get_materials_conn()
    try:
        base = ("SELECT {fields}"
                " FROM {src} s"
                " JOIN documents d ON d.id = s.doc_id"
                " LEFT JOIN materials m ON m.doc_id = d.id")
        long_terms = [t for t in terms if len(t) >= 3]
        if long_terms:
            fields = ("s.doc_id, s.page,"
                      " snippet(document_pages_fts, 2, '【', '】', '…', 24) AS snippet,"
                      " bm25(document_pages_fts) AS rank,"
                      " d.title, d.pub_date, d.code, m.id AS material_id")
            sql = base.format(fields=fields, src="document_pages_fts")
            # 引号包裹防 FTS 语法注入（AND/OR/NEAR 等被当字面量）
            match = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms)
            sql += " WHERE document_pages_fts MATCH ?"
            params: list = [match]
        else:
            # 短查询（2 字）降级 LIKE
            fields = ("s.doc_id, s.page, substr(s.text, 1, 120) AS snippet,"
                      " 0 AS rank, d.title, d.pub_date, d.code, m.id AS material_id")
            sql = base.format(fields=fields, src="document_pages")
            sql += " WHERE s.text LIKE ? ESCAPE '\\'"
            params = ["%" + q.replace("\\", "\\\\").replace("%", "\\%")
                          .replace("_", "\\_") + "%"]
        if code:
            sql += " AND d.code = ?"
            params.append(code)
        if doc_id:
            sql += " AND s.doc_id = ?"
            params.append(doc_id)
        sql += " ORDER BY rank, s.page LIMIT ?"
        params.append(max(1, min(limit, 30)))
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        except Exception:  # FTS 语法错误等，如实返回空
            return []
    finally:
        conn.close()


def ensure_pages(doc_id: str) -> dict:
    """免 LLM 全文索引补建：对已缓存 PDF 的文档提取全部页文本并建 FTS。

    阅读器不依赖深读完成；存量文档一次补建即可全文检索。
    未下载 PDF 时返回 {"indexed": False, "reason": ...}，不编造。
    """
    from app.pipeline import docstore

    conn = get_materials_conn()
    try:
        row = conn.execute(
            "SELECT pdf_path, pages FROM documents WHERE id = ?", (doc_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"indexed": False, "reason": "doc not found"}
    path = docstore.resolve_path(row["pdf_path"])
    if not path or not path.exists():
        return {"indexed": False, "reason": "pdf 未下载"}
    n, texts = _extract_page_texts(path, keep_full=True)
    conn = get_materials_conn()
    try:
        conn.execute("DELETE FROM document_pages WHERE doc_id = ?", (doc_id,))
        conn.execute("DELETE FROM document_pages_fts WHERE doc_id = ?", (doc_id,))
        conn.executemany(
            "INSERT INTO document_pages VALUES (?,?,?,?)",
            [(doc_id, i + 1, t, len(t)) for i, t in enumerate(texts)])
        conn.executemany(
            "INSERT INTO document_pages_fts (doc_id, page, text) VALUES (?,?,?)",
            [(doc_id, i + 1, t) for i, t in enumerate(texts) if t])
        conn.execute("UPDATE documents SET pages = ? WHERE id = ?", (n, doc_id))
        conn.commit()
    finally:
        conn.close()
    # 索引完成推进状态机（analyzed 不回退）
    cur = docstore._current_status(doc_id)
    if cur != docstore.ST_ANALYZED:
        docstore.set_status(doc_id, docstore.ST_INDEXED)
    return {"indexed": True, "pages": n}


# ---- Epic B 财务事实 ----

# 常见财务字段的口径定义（metric_definitions 种子；抽取字段名按此归一）
METRIC_DEFS = {
    "revenue":       ("营业收入", "元", "利润表·营业收入（合并口径）", None),
    "net_profit":    ("归母净利润", "元", "利润表·归属于母公司股东的净利润", None),
    "net_profit_deducted": ("扣非归母净利润", "元",
                            "主要会计数据·归属于母公司股东的扣非净利润",
                            "归母净利润 扣除非经常性损益"),
    "eps":           ("每股收益", "元/股", "利润表·基本每股收益", "归母净利润 / 总股本"),
    "roe":           ("净资产收益率", "%", "主要会计数据·加权平均净资产收益率", "归母净利润 / 平均净资产"),
    "total_assets":  ("总资产", "元", "资产负债表·资产总计", None),
    "net_assets":    ("归母净资产", "元", "资产负债表·归属于母公司股东权益", None),
    "ocf":           ("经营活动现金流净额", "元", "现金流量表·经营活动产生的现金流量净额", None),
    "gross_margin":  ("毛利率", "%", "利润表衍生指标", "(营业收入-营业成本)/营业收入"),
    "overseas_ratio": ("海外收入占比", "%", "经营讨论·分地区收入", "境外营业收入/营业收入"),
}

_FIELD_ALIASES = {  # 模型输出的自由字段名 → 标准指标键（长名优先，防子串误配）
    "revenue": "revenue", "营业收入": "revenue", "operating_revenue": "revenue",
    "net_profit_deducted": "net_profit_deducted",
    "扣非归母净利润": "net_profit_deducted", "扣非净利润": "net_profit_deducted",
    "deducted_net_profit": "net_profit_deducted",
    "net_profit": "net_profit", "归母净利润": "net_profit",
    "attributable_net_profit": "net_profit", "net_profit_attributable": "net_profit",
    "eps": "eps", "每股收益": "eps", "basic_eps": "eps",
    "roe": "roe", "净资产收益率": "roe", "weighted_roe": "roe",
    "total_assets": "total_assets", "总资产": "total_assets",
    "net_assets": "net_assets", "归母净资产": "net_assets", "equity": "net_assets",
    "ocf": "ocf", "经营现金流": "ocf", "operating_cash_flow": "ocf",
    "gross_margin": "gross_margin", "毛利率": "gross_margin",
    "overseas_ratio": "overseas_ratio", "海外收入占比": "overseas_ratio",
}


def _norm_metric(field: str) -> str | None:
    f = str(field or "").strip().lower().replace(" ", "_")
    if f in _FIELD_ALIASES:
        return _FIELD_ALIASES[f]
    # 子串匹配：长键优先（"net_profit_deducted" 不能被 "net_profit" 截胡）
    for k in sorted(_FIELD_ALIASES, key=len, reverse=True):
        if k and k in f:
            return _FIELD_ALIASES[k]
    return None


def _parse_number(raw: str) -> float | None:
    """从原文值提取数值（去千分位/单位后缀）。解析失败返回 None，不编造。"""
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(raw))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def seed_metric_definitions() -> None:
    """把内置指标口径写入 metric_definitions（INSERT OR REPLACE，幂等）。"""
    conn = get_materials_conn()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO metric_definitions VALUES (?,?,?,?,?)",
            [(k, name, unit, caliber, formula)
             for k, (name, unit, caliber, formula) in METRIC_DEFS.items()])
        conn.commit()
    finally:
        conn.close()


def store_financial_facts(code: str, material_id: str, period: str | None,
                          fields: list) -> int:
    """定期报告抽取的财务字段 → financial_facts（带来源/口径/报告期）。"""
    period = _clean_str(period, 12)
    period_type = None
    if period:
        period_type = {"12-31": "annual", "06-30": "interim",
                       "03-31": "q1", "09-30": "q3"}.get(period[5:], None)
    defs = METRIC_DEFS
    rows = []
    for f in fields[:20]:
        if not isinstance(f, dict):
            continue
        metric = _norm_metric(f.get("field"))
        if metric is None:
            continue
        raw = _clean_str(f.get("value"), 120)
        if raw is None:
            continue
        name, unit, caliber, formula = defs[metric]
        # 类型错配守卫：金额类指标不接受百分比值（同比/比率混入会把口径搞坏，
        # 如实丢弃——宁缺毋错，不编造换算）
        if unit not in ("%",) and "%" in raw:
            continue
        rows.append((code, metric, raw, _parse_number(raw), unit, period,
                     period_type, material_id, _clean_page(f.get("page")),
                     caliber, "not_found", datetime.date.today().isoformat()))
    if not rows:
        return 0
    conn = get_materials_conn()
    try:
        # 重读时替换该材料的旧事实（条数变少不残留）
        conn.execute("DELETE FROM financial_facts WHERE source_material = ?",
                     (material_id,))
        conn.executemany(
            "INSERT INTO financial_facts (code,metric,value_raw,value_num,unit,"
            "period,period_type,source_material,page,caliber_zh,status,collected_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def audit_financial_facts(material_id: str, page_text: dict[int, str]) -> None:
    """审计财务事实：与抽取记录同规则核对 value_raw + page，回写三态。"""
    if not page_text:
        return
    conn = get_materials_conn()
    try:
        rows = conn.execute(
            "SELECT id, value_raw, page FROM financial_facts"
            " WHERE source_material = ?", (material_id,)).fetchall()
        for r in rows:
            raw, page = r["value_raw"], r["page"]
            if raw is None or not page or page not in page_text:
                status = "not_found"
            elif _value_confirmed(raw, page_text[page]):
                status = "confirmed"
            else:
                status = "mismatch"
            conn.execute("UPDATE financial_facts SET status = ? WHERE id = ?",
                         (status, r["id"]))
        conn.commit()
    finally:
        conn.close()


# ---- Epic C 承诺事件 ----

def record_promise_event(promise_id: str, event_type: str, note: str | None,
                         source_material: str | None = None) -> None:
    """承诺生命周期事件流水（made/verified/expired_unjudged/broken）。"""
    conn = get_materials_conn()
    try:
        conn.execute(
            "INSERT INTO promise_events (promise_id,event_type,event_date,"
            "source_material,note) VALUES (?,?,?,?,?)",
            (promise_id, event_type, datetime.date.today().isoformat(),
             source_material, _clean_str(note, 300)))
        conn.commit()
    finally:
        conn.close()


def expire_pending_promises(code: str) -> int:
    """到期扫描：due_date 已过且仍 pending 的承诺记 expired_unjudged 事件。

    不改 promises.status（文本没有判定依据前不下结论，诚实原则），
    只让事件时间线可见"到期但未判定"，等待下一次核验。
    """
    today = datetime.date.today().isoformat()
    conn = get_materials_conn()
    try:
        rows = conn.execute(
            "SELECT id, content_zh, due_date FROM promises"
            " WHERE code = ? AND status = 'pending'"
            "   AND due_date IS NOT NULL AND due_date < ?"
            "   AND id NOT IN (SELECT promise_id FROM promise_events"
            "                  WHERE event_type = 'expired_unjudged')",
            (code, today)).fetchall()
        for r in rows:
            conn.execute(
                "INSERT INTO promise_events (promise_id,event_type,event_date,"
                "source_material,note) VALUES (?,?,?,?,?)",
                (r["id"], "expired_unjudged", today, None,
                 f"承诺已过期限 {r['due_date']}，暂无报告依据判定，待下次核验"))
        conn.commit()
        return len(rows)
    finally:
        conn.close()


# ---- 履约表现评分（DR-10：替代信用分的履约率口径） ----

def _performance_snapshot(code: str) -> None:
    """承诺核验后按台账记履约表现快照（写 credit_history 表，score=履约率百分制）。

    口径（展示端必须注明，不得包装为信用评级）：
    履约率 = (已兑现 + 0.5×部分兑现) / 可判定数 × 100，无分则不记（不编造）。
    reason 里带台账明细与 broken 事件数。
    """
    conn = get_materials_conn()
    try:
        stats = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM promises WHERE code = ?"
            " GROUP BY status", (code,)).fetchall()}
        broken = conn.execute(
            "SELECT COUNT(*) AS n FROM promise_events pe"
            " JOIN promises p ON p.id = pe.promise_id"
            " WHERE p.code = ? AND pe.event_type = 'broken'", (code,)).fetchone()["n"]
        expired = conn.execute(
            "SELECT COUNT(*) AS n FROM promise_events pe"
            " JOIN promises p ON p.id = pe.promise_id"
            " WHERE p.code = ? AND pe.event_type = 'expired_unjudged'",
            (code,)).fetchone()["n"]
    finally:
        conn.close()
    ful, part, unf = (stats.get("fulfilled", 0), stats.get("partial", 0),
                      stats.get("unfulfilled", 0))
    judged = ful + part + unf
    if not judged:
        return
    pending = stats.get("pending", 0)
    rate = round((ful + 0.5 * part) * 100 / judged)
    reason = (f"履约表现（非信用评级）：可判定承诺 {judged} 条，履约率口径"
              f"=（已兑现 {ful} + 0.5×部分兑现 {part}）/ {judged}"
              f"（未兑现 {unf}，再度违背 {broken} 次），另 {pending} 条待验证")
    if expired:
        reason += f"，{expired} 条已到期但暂无报告依据判定"
    memory.record_credit(code, float(rate), reason)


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
                     source: str = "broker_report",
                     username: str | None = None) -> dict:
    """下载（若未缓存）→ 抽文本 → LLM 抽取 → 落库。返回处理摘要。

    Epic A/B/C 增量：全文逐页落库（document_pages+FTS）、运行台账
    （extraction_runs）、财务事实（financial_facts）、承诺事件（promise_events）。

    V2.2 阶段1：下载与 LLM 解耦——PDF 下载成功即由 docstore 登记
    （pdf_ready，带大小/页数/哈希），AI 分析失败不再影响原文可读。
    V2.2 阶段3：username 传入时 LLM 走该用户的 extract 模型配置（BYOK）。
    """
    from app.pipeline import cninfo, docstore, eastmoney

    run_id = f"r_{material_id}_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
    _run_start(run_id, material_id, "extract")

    # 定位 doc_id（下载/登记以文档为单位，状态机挂在 documents 上）
    conn = get_materials_conn()
    try:
        _row = conn.execute("SELECT doc_id FROM materials WHERE id = ?",
                            (material_id,)).fetchone()
        doc_id = _row["doc_id"] if _row else None
    finally:
        conn.close()

    # 统一下载入口：缓存命中/旧路径恢复/重新下载 + 成功即登记
    dl = docstore.ensure_pdf(doc_id, log=lambda m: None)
    if dl["status"] != "ok":
        _mark(material_id, "failed", 0)
        _run_finish(run_id, "failed", 0,
                    {"reason": f"PDF 获取失败({dl.get('error_type')})"})
        return {"material_id": material_id, "status": "failed",
                "reason": f"PDF 获取失败: {dl.get('reason', '')[:120]}",
                "error_type": dl.get("error_type")}
    pdf_path = pathlib.Path(dl["path"])

    if source == "periodic_report":
        pages, text, read_pages = _pdf_pages_text_periodic(pdf_path)
        prompt = PERIODIC_PROMPT
    else:
        pages, text, read_pages = _pdf_pages_text(pdf_path)
        prompt = EXTRACT_PROMPT
    if not text.strip():
        _mark(material_id, "failed", 0)
        _run_finish(run_id, "failed", 0, {"reason": "无文字层（扫描件）"})
        return {"material_id": material_id, "status": "failed", "reason": "无文字层（扫描件）"}

    # Epic A：逐页原文落库（全文底座，失败不阻塞抽取主流程）
    try:
        store_pages(material_id, pdf_path)
        docstore.set_status(doc_id, docstore.ST_INDEXED)
    except Exception:
        docstore.set_status(doc_id, docstore.ST_PDF_READY)  # 索引失败不降原文可读

    out = chat([{
        "role": "user",
        "content": prompt.format(title=title, text=text),
    }], temperature=0.1, username=username, task="extract")
    data = _parse_json_loose(out["content"])
    if data is None:
        _mark(material_id, "failed", out["tokens"])
        if doc_id:
            docstore.set_status(doc_id, docstore.ST_ANA_FAILED)
        _run_finish(run_id, "failed", out["tokens"], {"reason": "模型输出解析失败"})
        return {"material_id": material_id, "status": "failed", "reason": "模型输出解析失败"}

    conn = get_materials_conn()
    try:
        # V2.2：pdf_path 统一存相对路径（跨部署可迁移）；LLM 失败不影响该值
        try:
            rel_path = pdf_path.resolve().relative_to(
                docstore.STORE_DIR.resolve()).as_posix()
        except ValueError:
            rel_path = pdf_path.name
        conn.execute(
            "UPDATE documents SET pages = ?, pdf_path = ?, read_pages = ? WHERE id ="
            " (SELECT doc_id FROM materials WHERE id = ?)",
            (pages, rel_path, json.dumps(read_pages), material_id))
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
        # 重读时先清空该材料的旧承诺与其 made 事件（FK 引用），防止残留
        conn.execute(
            "DELETE FROM promise_events WHERE promise_id LIKE ?",
            (f"p_{material_id}_%",))
        conn.execute("DELETE FROM promises WHERE material_id = ?", (material_id,))
        promise_ids: list[str] = []
        for j, p in enumerate((data.get("promises") or [])[:10]):
            if not isinstance(p, dict) or not p.get("content"):
                continue
            pid = f"p_{material_id}_{j}"
            conn.execute(
                "INSERT OR REPLACE INTO promises VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (pid, doc_row["code"], material_id,
                 _clean_str(p.get("content"), 200) or "",
                 _clean_str(p.get("category"), 20) or "other",
                 doc_row["pub_date"], _clean_str(p.get("due_date"), 30),
                 "pending", _clean_page(p.get("page")),
                 _clean_str(p.get("citation"), 300), None))
            conn.execute(
                "INSERT INTO promise_events (promise_id,event_type,event_date,"
                "source_material,note) VALUES (?,?,?,?,?)",
                (pid, "made", datetime.date.today().isoformat(), material_id,
                 f"承诺入库（{doc_row['pub_date']} 报告，"
                 f"第{_clean_page(p.get('page')) or '?'}页）"))
            promise_ids.append(pid)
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

    # Epic B：定期报告财务字段 → financial_facts（带报告期/口径/来源）
    n_facts = 0
    if source == "periodic_report":
        try:
            n_facts = store_financial_facts(
                doc_row["code"], material_id,
                _clean_str(data.get("period"), 12), fields)
        except Exception:
            n_facts = 0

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
        # Epic C：到期扫描（due 已过仍 pending → expired_unjudged 事件）
        try:
            expire_pending_promises(doc_row["code"])
        except Exception:
            pass

    # 审计 Agent：逐条核对抽取记录与引用页原文（三态，不花 token）
    audit_result = {"audited": 0, "confirmed": 0, "mismatch": 0, "not_found": 0}
    try:
        audit_result = audit_material(material_id)
    except Exception:
        pass

    _run_finish(run_id, "done", out["tokens"], {
        "promises": n_promises, "facts": n_facts,
        "verified": (verify_result or {}).get("verified", 0),
        "audit": audit_result})

    if doc_id:
        docstore.set_status(doc_id, docstore.ST_ANALYZED)

    return {"material_id": material_id, "status": "done", "tokens": out["tokens"],
            "summary": data.get("summary_zh"), "tone": data.get("tone_score"),
            "rating": data.get("rating"), "target_price": data.get("target_price"),
            "promises": n_promises, "facts": n_facts,
            "verified": (verify_result or {}).get("verified", 0),
            "audit": audit_result,
            "read_pages": len(read_pages), "total_pages": pages}


def _run_start(run_id: str, material_id: str, kind: str) -> None:
    """extraction_runs 台账：运行开始留痕。"""
    try:
        conn = get_materials_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO extraction_runs"
                " (id, material_id, kind, status, tokens, started_at, finished_at, detail)"
                " VALUES (?,?,?,'running',0,?,NULL,NULL)",
                (run_id, material_id, kind,
                 datetime.datetime.now().isoformat()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # 台账失败不阻塞主流程


def _run_finish(run_id: str, status: str, tokens: int, detail: dict) -> None:
    """extraction_runs 台账：运行结束回写状态与摘要。"""
    try:
        conn = get_materials_conn()
        try:
            conn.execute(
                "UPDATE extraction_runs SET status = ?, tokens = ?, finished_at = ?,"
                " detail = ? WHERE id = ?",
                (status, tokens, datetime.datetime.now().isoformat(),
                 json.dumps(detail, ensure_ascii=False), run_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # 台账失败不阻塞主流程


def _mark(material_id: str, status: str, tokens: int) -> None:
    conn = get_materials_conn()
    try:
        conn.execute("UPDATE materials SET status = ?, tokens = ? WHERE id = ?",
                     (status, tokens, material_id))
        conn.commit()
    finally:
        conn.close()
