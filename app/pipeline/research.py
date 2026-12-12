"""研究编排：用户输入股票名/代码 → 解析 → 建档 → 抓研报 → 抽取落库。

全部走真实数据：东财公开接口 + DeepSeek 抽取，失败如实标注。
"""
from __future__ import annotations

import datetime

from app.db.connection import get_materials_conn
from app.pipeline import cninfo, eastmoney, extract


def run_research(query: str, max_reports: int = 2, log=None) -> dict:
    """log 可选回调 (line, cls)，供后台任务把进度实时推给前端。"""
    _log = log or (lambda *a, **k: None)

    _log(f"> {query}")
    resolved = eastmoney.resolve_code(query)
    if not resolved:
        raise ValueError(f"无法识别的股票: {query}")
    code, name = resolved
    _log(f"解析: {code} {name}")

    conn = get_materials_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO companies VALUES (?,?,?,?,?,NULL)",
            (code, name, name, "", ""))
        # 行业归属（东财行情接口），已登记的公司也顺带补全/刷新
        try:
            sector = eastmoney.fetch_sector(code)
            if sector:
                conn.execute("UPDATE companies SET sector_zh = ? WHERE code = ?",
                             (sector, code))
        except Exception:
            pass
        conn.commit()
    finally:
        conn.close()

    _log("抓取研报列表…")
    reports = eastmoney.list_reports(code, max_reports=8)
    _log(f"研报列表: {len(reports)} 份")
    try:
        periodics = cninfo.list_periodic_reports(code, max_reports=2)
        cninfo.remember_adjuncts(periodics)
        if periodics:
            _log(f"定期报告: {len(periodics)} 份（巨潮）")
    except Exception:
        periodics = []  # 巨潮失败不阻塞研报流程，如实缺源
        _log("定期报告源不可用（巨潮接口失败，不阻塞）", "err")
    registered = []
    conn = get_materials_conn()
    try:
        for r in [{**r, "source": "broker_report"} for r in reports] + \
                 [{**r, "source": "periodic_report"} for r in periodics]:
            doc_id = ("d_" + r["info_code"]) if r["source"] == "broker_report" \
                else "d_cninfo_" + r["announce_id"]
            mat_id = ("m_" + r["info_code"]) if r["source"] == "broker_report" \
                else "m_cninfo_" + r["announce_id"]
            cur = conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if cur:
                continue
            conn.execute(
                "INSERT INTO documents (id, code, title, source, pub_date, pages,"
                " pdf_path, ocr_used) VALUES (?,?,?,?,?,?,NULL,0)",
                (doc_id, code, r["title"], r["source"], r["pub_date"], 0))
            conn.execute(
                "INSERT INTO materials (id, doc_id, status, tokens, processed_at)"
                " VALUES (?,?,'pending',0,NULL)",
                (mat_id, doc_id))
            registered.append({**r, "material_id": mat_id, "doc_id": doc_id})
        conn.execute("UPDATE companies SET last_processed = ? WHERE code = ?",
                     (datetime.datetime.now().isoformat(), code))
        conn.commit()
    finally:
        conn.close()

    # 最近优先深读；定期报告信息密度高，同样参与排序。
    # 若全部材料已登记过（重复研究已覆盖公司），改为清该公司积压的 pending。
    registered.sort(key=lambda x: x.get("pub_date") or "", reverse=True)
    if not registered:
        conn = get_materials_conn()
        try:
            for r in conn.execute(
                    "SELECT m.id AS material_id, d.id AS doc_id, d.title, d.source,"
                    " d.pub_date FROM materials m"
                    " JOIN documents d ON d.id = m.doc_id"
                    " WHERE d.code = ? AND m.status = 'pending'"
                    " ORDER BY d.pub_date DESC LIMIT ?",
                    (code, max_reports)):
                row = dict(r)
                # 材料 id 即含下载凭证：m_AP... → info_code=AP...；
                # m_cninfo_<adjunct_id> → announce_id
                if row["material_id"].startswith("m_cninfo_"):
                    row["announce_id"] = row["material_id"][len("m_cninfo_"):]
                else:
                    row["info_code"] = row["material_id"][2:]
                registered.append(row)
        finally:
            conn.close()
    processed, failed = [], []
    # 深读预算：至少留 1 席给定期报告（承诺/财务数据只在定期报告里，
    # 只深读研报会导致看板承诺列为 0 的"落实不了"问题）
    todo = registered[:max_reports]
    if max_reports >= 2 and not any(r.get("source") == "periodic_report" for r in todo):
        periodic_pick = next((r for r in registered[max_reports:]
                              if r.get("source") == "periodic_report"), None)
        if periodic_pick:
            todo = todo[:-1] + [periodic_pick]
    _log(f"开始深读 {len(todo)} 份材料…")
    for i, r in enumerate(todo, 1):
        _log(f"[{i}/{len(todo)}] 深读 《{r['title'][:40]}》…")
        try:
            result = extract.process_material(
                r["material_id"], r["announce_id"] if r["source"] == "periodic_report"
                else r["info_code"], r["title"], r["source"])
            (processed if result["status"] == "done" else failed).append({**r, **result})
            if result["status"] == "done":
                _log(f"  ✓ tone={result.get('tone') or '—'} tokens={result.get('tokens') or 0}"
                     f" 页 {result.get('read_pages', 0)}/{result.get('total_pages', '?')}", "ok")
            else:
                _log(f"  ✗ {result.get('reason', '抽取失败')}", "err")
        except Exception as exc:
            failed.append({**r, "material_id": r["material_id"],
                           "status": "failed", "reason": str(exc)[:200]})
            _log(f"  ✗ {str(exc)[:120]}", "err")

    return {
        "code": code, "name": name,
        "reports_found": len(reports),
        "reports_new": len(registered),
        "processed": processed,
        "failed": failed,
    }
