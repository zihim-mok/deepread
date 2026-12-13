"""研究编排：用户输入股票名/代码 → 解析 → 建档 → 抓研报 → 抽取落库。

全部走真实数据：东财公开接口 + DeepSeek 抽取，失败如实标注。

V2.2 阶段2：分层采集（扩容知识库但控制模型成本）
- L0 采集登记：元数据入库（研报翻页 + 定期报告 + 扩展公告），零 LLM
- L1 原文底座：批量下载 PDF + 逐页全文索引，零 LLM
- L2 结构化深读：按预算选择高价值材料（年报优先）调用 LLM
三种模式（数量是采集目标而非强制值，以真实可获取为准）：
  quick    ~12 份 / 近 1 年
  standard ~35 份 / 近 3 年（默认）
  deep     ~70 份 / 近 5 年
"""
from __future__ import annotations

import datetime

from app.db.connection import get_materials_conn
from app.pipeline import cninfo, eastmoney, extract

# (采集目标份数, 年限, 研报数, 定期报告数, 扩展公告数, L2 深读预算)
MODES = {
    "quick":    dict(target=12, years=1, broker=10, periodic=4,  extra=2,  deepread=3),
    "standard": dict(target=35, years=3, broker=20, periodic=12, extra=8,  deepread=5),
    "deep":     dict(target=70, years=5, broker=40, periodic=16, extra=14, deepread=6),
}

# 扩展公告类型（巨潮）：业绩预告/快报、分红回购、股权激励、ESG、调研、问询函
EXTRA_DOC_TYPES = ("forecast", "dividend", "ir_activity", "incentive", "esg",
                   "inquiry")


def parse_report_period(title: str, pub_date: str) -> str | None:
    """从定期报告标题解析财务报告期（YYYY-12-31 等），解析失败返回 None。

    只认标题里明确的年份+报告类型，不做任何猜测。
    """
    import re
    m = re.search(r"(20\d{2})", title or "")
    if not m:
        return None
    year = m.group(1)
    if "年度报告" in title or "年报" in title:
        return f"{year}-12-31"
    if "半年度" in title or "中报" in title:
        return f"{year}-06-30"
    if "一季度" in title or "一季报" in title or "第1季度" in title:
        return f"{year}-03-31"
    if "三季度" in title or "三季报" in title or "第3季度" in title:
        return f"{year}-09-30"
    return None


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
            # V2.1 来源信息贯穿：发布机构 ≠ 采集平台 ≠ 材料类型，三者分开记录
            if r["source"] == "broker_report":
                broker = (r.get("org") or "").strip() or None  # 券商名（东财 orgSName）
                platform = "东方财富"
                source_url = f"https://data.eastmoney.com/report/info/{r['info_code']}.html"
                pdf_url = f"https://pdf.dfcfw.com/pdf/H3_{r['info_code']}_1.pdf"
                author = (r.get("author") or "").strip() or None
                report_period = None
            else:
                broker = None  # 定期报告发布方是公司自身，展示层标注，不填券商
                platform = "巨潮资讯网"
                source_url = ("http://www.cninfo.com.cn/new/disclosure/detail"
                              f"?announcementId={r['announce_id']}")
                adjunct = r.get("adjunct") or ""
                pdf_url = f"http://static.cninfo.com.cn/{adjunct}" if adjunct else None
                author = None
                report_period = parse_report_period(r["title"], r.get("pub_date") or "")
            conn.execute(
                "INSERT INTO documents (id, code, title, source, pub_date, pages,"
                " pdf_path, ocr_used, broker, source_url, pdf_url, platform,"
                " author, report_period) VALUES (?,?,?,?,?,?,NULL,0,?,?,?,?,?,?)",
                (doc_id, code, r["title"], r["source"], r["pub_date"], 0,
                 broker, source_url, pdf_url, platform, author, report_period))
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


def backfill_history(code: str, years: int = 3, max_deepread: int = 2, log=None) -> dict:
    """补充历史定期报告（多年财务分析用）。

    按报告类型和年份向巨潮补抓 N 年内全部定期报告并登记；
    深读上限 max_deepread 份控制成本，优先年报（含完整年度数据）。
    已登记过的文档自动跳过，不重复花 token。
    """
    _log = log or (lambda *a, **k: None)
    begin = f"{datetime.date.today().year - max(1, min(years, 5))}-01-01"
    _log(f"抓取 {begin} 起定期报告列表…")
    periodics = cninfo.list_periodic_reports(code, max_reports=20, begin=begin)
    if not periodics:
        return {"code": code, "registered": 0, "deepread": 0, "reason": "巨潮列表为空或不可用"}
    cninfo.remember_adjuncts(periodics)
    conn = get_materials_conn()
    new_docs = []
    try:
        for r in periodics:
            doc_id = "d_cninfo_" + r["announce_id"]
            mat_id = "m_cninfo_" + r["announce_id"]
            if conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone():
                continue
            report_period = parse_report_period(r["title"], r.get("pub_date") or "")
            adjunct = r.get("adjunct") or ""
            conn.execute(
                "INSERT INTO documents (id, code, title, source, pub_date, pages,"
                " pdf_path, ocr_used, broker, source_url, pdf_url, platform,"
                " author, report_period) VALUES (?,?,?,?,?,?,NULL,0,?,?,?,?,?,?)",
                (doc_id, code, r["title"], "periodic_report", r["pub_date"], 0,
                 None,  # 定期报告发布方是公司自身
                 f"http://www.cninfo.com.cn/new/disclosure/detail?announcementId={r['announce_id']}",
                 f"http://static.cninfo.com.cn/{adjunct}" if adjunct else None,
                 "巨潮资讯网", None, report_period))
            conn.execute(
                "INSERT OR IGNORE INTO materials (id, doc_id, status, tokens, processed_at)"
                " VALUES (?,?,'pending',0,NULL)", (mat_id, doc_id))
            new_docs.append({"material_id": mat_id, "doc_id": doc_id, **r,
                             "report_period": report_period})
        conn.commit()
    finally:
        conn.close()
    _log(f"新登记 {len(new_docs)} 份（其余已存在，跳过）")

    # 深读优先级：年报 > 半年报 > 季报（年报含完整年度数据，做多 年趋势最有价值）
    def prio(r):
        t = r["title"]
        for kw, rank in (("年度报告", 0), ("年报", 0), ("半年度", 1), ("一季度", 2), ("三季度", 2)):
            if kw in t:
                return rank
        return 3
    todo = sorted(new_docs, key=prio)[:max(0, min(max_deepread, 4))]
    processed, failed = [], []
    for i, r in enumerate(todo, 1):
        _log(f"[{i}/{len(todo)}] 深读 《{r['title'][:40]}》…")
        try:
            result = extract.process_material(r["material_id"], r["announce_id"],
                                              r["title"], "periodic_report")
            (processed if result["status"] == "done" else failed).append(result)
            _log(f"  {'✓' if result['status']=='done' else '✗'} {result.get('status')}", "ok" if result["status"] == "done" else "err")
        except Exception as exc:
            failed.append({"material_id": r["material_id"], "reason": str(exc)[:200]})
            _log(f"  ✗ {str(exc)[:120]}", "err")
    return {"code": code, "registered": len(new_docs), "deepread": len(processed),
            "failed": len(failed), "processed": processed}


def backfill_sources(log=None) -> dict:
    """V2.1 存量回填：给旧 documents 补发布机构/采集平台/原始链接。

    - 券商研报：用 doc_id 里的 info_code 反查东财研报列表（真实接口），
      匹配到才写 broker；匹配不到保持 NULL（展示层显示「机构未识别」）。
    - 定期报告：platform 固定巨潮资讯网；pdf_url 从本地 adjunct 缓存反查。
    幂等：只更新对应列为空的行。
    """
    _log = log or (lambda *a, **k: None)
    conn = get_materials_conn()
    stats = {"broker_filled": 0, "platform_filled": 0, "pdf_url_filled": 0, "period_filled": 0}
    try:
        codes = [r["code"] for r in conn.execute(
            "SELECT DISTINCT code FROM documents WHERE source = 'broker_report'"
            " AND broker IS NULL").fetchall()]
    finally:
        conn.close()
    # 每家公司拉一次研报列表（真实接口，2023 年起），建 info_code → org 映射
    org_map: dict[str, dict] = {}
    for code in codes:
        try:
            for r in eastmoney.list_reports(code, max_reports=100, begin="2023-01-01"):
                org_map[r["info_code"]] = r
        except Exception as exc:
            _log(f"研报列表反查失败 {code}: {str(exc)[:80]}", "err")
    conn = get_materials_conn()
    try:
        for row in conn.execute(
                "SELECT id, code, title, source, pub_date, platform, report_period"
                " FROM documents"
                " WHERE broker IS NULL OR platform IS NULL OR pdf_url IS NULL"
                " OR report_period IS NULL").fetchall():
            d = dict(row)
            info_code = d["id"][2:] if d["id"].startswith("d_") and not d["id"].startswith("d_cninfo_") else None
            if d["source"] == "broker_report" and info_code and info_code in org_map:
                r = org_map[info_code]
                conn.execute(
                    "UPDATE documents SET broker = ?, platform = '东方财富',"
                    " source_url = ?, pdf_url = ?, author = COALESCE(author, ?)"
                    " WHERE id = ? AND broker IS NULL",
                    (r.get("org") or None,
                     f"https://data.eastmoney.com/report/info/{info_code}.html",
                     f"https://pdf.dfcfw.com/pdf/H3_{info_code}_1.pdf",
                     r.get("author"), d["id"]))
                if r.get("org"):
                    stats["broker_filled"] += 1
            elif d["source"] == "periodic_report" and d["platform"] is None:
                conn.execute(
                    "UPDATE documents SET platform = '巨潮资讯网' WHERE id = ?", (d["id"],))
                stats["platform_filled"] += 1
            # 定期报告 report_period 从标题解析（确定性规则，非编造）
            if d["source"] == "periodic_report" and not d["report_period"]:
                period = parse_report_period(d["title"], d["pub_date"] or "")
                if period:
                    conn.execute("UPDATE documents SET report_period = ? WHERE id = ?",
                                 (period, d["id"]))
                    stats["period_filled"] += 1
        conn.commit()
    finally:
        conn.close()
    # 定期报告 pdf_url：从 cninfo adjunct 缓存反查（真实登记过的链接）
    adjunct_map = {}
    try:
        map_file = cninfo.DOWNLOADS / "cninfo_adjunct_map.json"
        if map_file.exists():
            adjunct_map = __import__("json").loads(map_file.read_text(encoding="utf-8"))
    except Exception:
        adjunct_map = {}
    if adjunct_map:
        conn = get_materials_conn()
        try:
            for row in conn.execute(
                    "SELECT id FROM documents WHERE source = 'periodic_report'"
                    " AND pdf_url IS NULL").fetchall():
                aid = row["id"][len("d_cninfo_"):]
                adjunct = adjunct_map.get(aid)
                if adjunct:
                    conn.execute(
                        "UPDATE documents SET pdf_url = ? WHERE id = ?",
                        (f"http://static.cninfo.com.cn/{adjunct}", row["id"]))
                    stats["pdf_url_filled"] += 1
            conn.commit()
        finally:
            conn.close()
    return stats


# ---- V2.2 阶段2：分层采集与知识库扩容 --------------------------------------


def _register_cninfo_doc(conn, code: str, r: dict, doc_source: str) -> tuple[str, str]:
    """登记一份巨潮文档（定期报告或扩展公告），返回 (doc_id, material_id)。

    已存在则返回原 id（幂等）；doc_type 落列区分公告子类型。
    """
    doc_id = "d_cninfo_" + r["announce_id"]
    mat_id = "m_cninfo_" + r["announce_id"]
    if conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone():
        return doc_id, mat_id
    adjunct = r.get("adjunct") or ""
    report_period = parse_report_period(r["title"], r.get("pub_date") or "")
    conn.execute(
        "INSERT INTO documents (id, code, title, source, pub_date, pages,"
        " pdf_path, ocr_used, broker, source_url, pdf_url, platform,"
        " author, report_period, doc_type, doc_status)"
        " VALUES (?,?,?,?,?,0,NULL,0,NULL,?,?, '巨潮资讯网', NULL, ?, ?,"
        " 'registered')",
        (doc_id, code, r["title"], doc_source, r["pub_date"],
         ("http://www.cninfo.com.cn/new/disclosure/detail"
          f"?announcementId={r['announce_id']}"),
         (f"http://static.cninfo.com.cn/{adjunct}" if adjunct else None),
         report_period, r.get("doc_type")))
    conn.execute(
        "INSERT OR IGNORE INTO materials (id, doc_id, status, tokens, processed_at)"
        " VALUES (?,?,'pending',0,NULL)", (mat_id, doc_id))
    return doc_id, mat_id


def collect_l0(query: str, mode: str = "standard", log=None,
               years: int | None = None, doc_types: tuple = EXTRA_DOC_TYPES) -> dict:
    """L0：抓列表并登记元数据（零 LLM）。返回 {code, name, registered, by_type}。"""
    _log = log or (lambda *a, **k: None)
    cfg = MODES.get(mode, MODES["standard"])
    span = years or cfg["years"]
    begin = f"{datetime.date.today().year - max(1, min(span, 5))}-01-01"

    resolved = eastmoney.resolve_code(query)
    if not resolved:
        raise ValueError(f"无法识别的股票: {query}")
    code, name = resolved
    _log(f"解析: {code} {name}（模式 {mode}，{begin} 起）")

    conn = get_materials_conn()
    try:
        conn.execute("INSERT OR IGNORE INTO companies VALUES (?,?,?,?,?,NULL)",
                     (code, name, name, "", ""))
        conn.commit()
    finally:
        conn.close()

    # 研报（东财，翻页）
    _log("抓取券商研报列表（翻页）…")
    try:
        reports = eastmoney.list_reports_paged(code, cfg["broker"], begin=begin, log=_log)
    except Exception as exc:
        reports = []
        _log(f"研报列表失败: {str(exc)[:80]}", "err")
    _log(f"研报: {len(reports)} 份")

    # 定期报告（巨潮，宽窗口保证报告期连续）
    periodics = []
    try:
        periodics = cninfo.list_periodic_reports(code, max_reports=cfg["periodic"],
                                                 begin=begin)
        cninfo.remember_adjuncts(periodics)
        _log(f"定期报告: {len(periodics)} 份")
    except Exception as exc:
        _log(f"定期报告源失败: {str(exc)[:80]}", "err")

    # 扩展公告（巨潮多类别）
    extras: list[dict] = []
    for dt in doc_types:
        try:
            rows = cninfo.list_announcements(code, dt, max_items=max(2, cfg["extra"] // max(1, len(doc_types))),
                                             begin=begin)
            cninfo.remember_adjuncts(rows)
            extras.extend(rows)
            if rows:
                _log(f"公告[{dt}]: {len(rows)} 份")
        except Exception:
            continue  # 单类失败不阻塞

    # 统一登记（幂等）
    registered = {"broker_report": 0, "periodic_report": 0, "announcement": 0}
    conn = get_materials_conn()
    try:
        for r in reports:
            doc_id = "d_" + r["info_code"]
            if conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone():
                continue
            broker = (r.get("org") or "").strip() or None
            conn.execute(
                "INSERT INTO documents (id, code, title, source, pub_date, pages,"
                " pdf_path, ocr_used, broker, source_url, pdf_url, platform,"
                " author, report_period, doc_type, doc_status)"
                " VALUES (?,?,?,?,?,0,NULL,0,?,?,?,'东方财富',?,NULL,NULL,"
                " 'registered')",
                (doc_id, code, r["title"], "broker_report", r["pub_date"],
                 broker,
                 f"https://data.eastmoney.com/report/info/{r['info_code']}.html",
                 f"https://pdf.dfcfw.com/pdf/H3_{r['info_code']}_1.pdf",
                 (r.get("author") or "").strip() or None))
            conn.execute(
                "INSERT OR IGNORE INTO materials (id, doc_id, status, tokens, processed_at)"
                " VALUES (?,?,'pending',0,NULL)", ("m_" + r["info_code"], doc_id))
            registered["broker_report"] += 1
        for r in periodics:
            _, _ = _register_cninfo_doc(conn, code, r, "periodic_report")
            registered["periodic_report"] += 1
        for r in extras:
            _, _ = _register_cninfo_doc(conn, code, r, "announcement")
            registered["announcement"] += 1
        conn.execute("UPDATE companies SET last_processed = ? WHERE code = ?",
                     (datetime.datetime.now().isoformat(), code))
        conn.commit()
    finally:
        conn.close()
    _log(f"L0 登记完成: 研报+{registered['broker_report']}"
         f" 定报+{registered['periodic_report']} 公告+{registered['announcement']}")
    return {"code": code, "name": name, "mode": mode, "begin": begin,
            **registered}


def collect_l1(code: str, log=None, limit: int = 120) -> dict:
    """L1：批量下载未缓存 PDF + 免 LLM 建全文索引（原文底座）。

    逐份串行（上游限速），失败如实记数不中断。返回 {downloaded, indexed, failed}。
    """
    _log = log or (lambda *a, **k: None)
    from app.pipeline import docstore
    conn = get_materials_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, title FROM documents WHERE code = ?"
            " AND (doc_status IS NULL OR doc_status IN"
            " ('registered', 'pending_download', 'download_failed'))"
            " ORDER BY pub_date DESC LIMIT ?", (code, limit)).fetchall()]
    finally:
        conn.close()
    _log(f"L1 待处理 {len(rows)} 份")
    ok = idx_ok = failed = 0
    for i, r in enumerate(rows, 1):
        _log(f"[{i}/{len(rows)}] 下载 《{r['title'][:36]}》…")
        try:
            res = docstore.ensure_pdf(r["id"], log=_log)
            if res["status"] == "ok":
                ok += 1
                try:
                    p = extract.ensure_pages(r["id"])
                    if p.get("indexed"):
                        idx_ok += 1
                except Exception:
                    pass
                _log(f"  ✓ {res.get('pages', '?')} 页", "ok")
            else:
                failed += 1
                _log(f"  ✗ {res.get('reason', '')[:80]}", "err")
        except Exception as exc:
            failed += 1
            _log(f"  ✗ {str(exc)[:100]}", "err")
    _log(f"L1 完成: 下载 {ok}，索引 {idx_ok}，失败 {failed}")
    return {"code": code, "downloaded": ok, "indexed": idx_ok, "failed": failed,
            "total": len(rows)}


def _deepread_pick(code: str, budget: int) -> list[dict]:
    """L2 选材：定期报告（年报优先，保证报告期连续）> 研报 > 公告，按日期新→旧。"""
    conn = get_materials_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT d.id AS doc_id, m.id AS material_id, d.title, d.source,"
            " d.doc_type, d.report_period, d.pub_date, m.status"
            " FROM documents d LEFT JOIN materials m ON m.doc_id = d.id"
            " WHERE d.code = ? AND m.status = 'pending'"
            " ORDER BY d.pub_date DESC", (code,)).fetchall()]
    finally:
        conn.close()

    def prio(r):
        t = r["title"]
        if r["source"] == "periodic_report":
            for kw, rank in (("年度报告", 0), ("年报", 0), ("半年度", 1),
                             ("一季度", 2), ("三季度", 2)):
                if kw in t:
                    return rank
            return 3
        if r["source"] == "broker_report":
            return 4
        return 5  # 公告类密度低，放最后
    picked = sorted(rows, key=prio)[:max(0, min(budget, 8))]
    return picked


def collect_l2(code: str, log=None, budget: int | None = None) -> dict:
    """L2：按预算深读高价值材料（唯一消耗 LLM 的层）。"""
    _log = log or (lambda *a, **k: None)
    todo = _deepread_pick(code, budget if budget is not None else
                          MODES["standard"]["deepread"])
    processed, failed = [], []
    for i, r in enumerate(todo, 1):
        _log(f"[{i}/{len(todo)}] 深读 《{r['title'][:40]}》…")
        try:
            result = extract.process_material(
                r["material_id"],
                r["material_id"][2:], r["title"],
                r["source"] or "broker_report")
            (processed if result["status"] == "done" else failed).append(result)
            mark = "ok" if result["status"] == "done" else "err"
            _log(f"  {'✓' if result['status'] == 'done' else '✗'}"
                 f" tone={result.get('tone') or '—'}"
                 f" tokens={result.get('tokens') or 0}", mark)
        except Exception as exc:
            failed.append({"material_id": r["material_id"],
                           "reason": str(exc)[:200]})
            _log(f"  ✗ {str(exc)[:120]}", "err")
    return {"code": code, "deepread": len(processed), "failed": len(failed),
            "processed": processed}


def run_collection(query: str, mode: str = "standard", log=None,
                   years: int | None = None, deepread: int | None = None,
                   doc_types: tuple = EXTRA_DOC_TYPES) -> dict:
    """L0→L1→L2 全流程采集（后台任务入口）。如实返回各层统计与失败原因。"""
    _log = log or (lambda *a, **k: None)
    cfg = MODES.get(mode, MODES["standard"])
    l0 = collect_l0(query, mode, log=_log, years=years, doc_types=doc_types)
    code = l0["code"]
    l1 = collect_l1(code, log=_log)
    l2 = collect_l2(code, log=_log, budget=deepread if deepread is not None
                    else cfg["deepread"])
    return {"l0": l0, "l1": l1, "l2": {k: v for k, v in l2.items() if k != "processed"}}


def coverage_matrix(code: str) -> dict:
    """数据覆盖矩阵：公司 × 年份 × 材料类型，看哪些覆盖了、哪些缺失。"""
    conn = get_materials_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT source, doc_type, pub_date, report_period, doc_status,"
            " COUNT(*) AS n FROM documents WHERE code = ?"
            " GROUP BY source, doc_type, COALESCE(report_period,"
            "  substr(pub_date,1,4) || '-12-31'), doc_status",
            (code,)).fetchall()]
    finally:
        conn.close()
    matrix: dict[str, dict[str, int]] = {}
    for r in rows:
        year = (r["report_period"] or "")[:4] or (r["pub_date"] or "")[:4]
        if not year.isdigit():
            continue
        t = r["doc_type"] or r["source"] or "other"
        matrix.setdefault(year, {}).setdefault(t, 0)
        matrix[year][t] += r["n"]
    return {"code": code,
            "years": sorted(matrix.keys(), reverse=True),
            "types": sorted({t for y in matrix.values() for t in y}),
            "matrix": matrix}


def knowledge_stats() -> dict:
    """知识库规模总览（数据管理页）：公司/文档/页数/Token/缓存分布。"""
    from app.pipeline import docstore
    conn = get_materials_conn()
    try:
        n_comp = conn.execute("SELECT COUNT(*) AS n FROM companies").fetchone()["n"]
        n_docs = conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"]
        n_pages = conn.execute(
            "SELECT COUNT(*) AS n FROM document_pages").fetchone()["n"]
        n_indexed_docs = conn.execute(
            "SELECT COUNT(DISTINCT doc_id) AS n FROM document_pages").fetchone()["n"]
        tokens = conn.execute(
            "SELECT COALESCE(SUM(tokens),0) AS t FROM materials").fetchone()["t"]
        by_source = [dict(r) for r in conn.execute(
            "SELECT source, COUNT(*) AS n FROM documents"
            " GROUP BY source ORDER BY n DESC").fetchall()]
        pending_dl = conn.execute(
            "SELECT COUNT(*) AS n FROM documents WHERE doc_status IN"
            " ('registered','pending_download','download_failed')").fetchone()["n"]
        pending_l2 = conn.execute(
            "SELECT COUNT(*) AS n FROM materials WHERE status = 'pending'").fetchone()["n"]
    finally:
        conn.close()
    st = docstore.storage_stats()
    return {"companies": n_comp, "documents": n_docs,
            "indexed_docs": n_indexed_docs, "pages": n_pages,
            "tokens": tokens, "by_source": by_source,
            "pending_download": pending_dl, "pending_deepread": pending_l2,
            "storage": st}
