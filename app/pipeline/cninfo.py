"""巨潮资讯公开接口封装：定期报告（年报/中报/季报）列表与下载。

- 承诺事项章节在定期报告的"重要事项/承诺事项"部分，是承诺兑现追踪的数据源。
- 合规：仅抓公开接口，限速 0.5s，PDF 本体存 downloads/（不入 git）。
"""
from __future__ import annotations

import datetime
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
DOWNLOADS = BASE_DIR / "downloads"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "http://www.cninfo.com.cn/"}
STOCK_LIST_CACHE = DOWNLOADS / "cninfo_stock_list.json"

# 巨潮报告类别：年报 / 半年报 / 三季报 / 一季报
CATEGORIES = ("category_ndbg_szsh;category_bndbg_szsh;"
              "category_sjdbg_szsh;category_yjdbg_szsh")

# V2.2 扩展类别：业绩预告/快报、权益分派（分红回购）、股权激励、ESG
CATEGORY_MAP = {
    "periodic":  CATEGORIES,
    "forecast":  "category_yjygjxz_szsh;category_yjkb_szsh",   # 业绩预告/快报
    "dividend":  "category_qyfpxzcs_szsh",                     # 权益分派（分红/回购实施）
    "incentive": "category_gqjl_szsh",                         # 股权激励
    "esg":       "category_esg_szsh",                          # ESG/可持续发展
}
# 关键词检索类（无稳定类别号，用 searchkey）
KEYWORD_TYPES = {
    "ir_activity": "投资者关系活动记录表",
    "inquiry":     "问询函",
}


def _post_form(url: str, form: dict, timeout: int = 20) -> dict:
    body = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=body, headers={
        **UA, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _query_announcements(code: str, org: str, column: str, category: str,
                         searchkey: str, begin: str, end: str,
                         max_items: int, log=None) -> list[dict]:
    """巨潮公告查询（分页）：返回 [{announce_id, title, pub_date, adjunct}]。"""
    _log = log or (lambda *a, **k: None)
    out: list[dict] = []
    seen: set[str] = set()
    for page_num in range(1, 8):  # 上限 7 页防失控
        data = _post_form(
            "http://www.cninfo.com.cn/new/hisAnnouncement/query",
            {"pageNum": page_num, "pageSize": 30, "column": column,
             "tabName": "fulltext", "plate": "", "stock": f"{code},{org}",
             "searchkey": searchkey, "secid": "", "category": category,
             "trade": "", "seDate": f"{begin}~{end}", "sortName": "",
             "sortType": "", "isHLtitle": "true"})
        anns = data.get("announcements") or []
        if not anns:
            break
        for a in anns:
            title = _clean_title(a.get("announcementTitle"))
            adjunct = a.get("adjunctUrl") or ""
            aid = (a.get("announcementId") or adjunct.split("/")[-1].split(".")[0])
            if not title or not adjunct or _skip_title(title):
                continue
            if aid in seen:
                continue
            seen.add(aid)
            ts = a.get("announcementTime")
            pub = (datetime.datetime.fromtimestamp(ts / 1000).date().isoformat()
                   if isinstance(ts, (int, float)) else "")
            out.append({"announce_id": str(aid), "title": title,
                        "pub_date": pub, "adjunct": adjunct})
            if len(out) >= max_items:
                return out
        _log(f"巨潮第 {page_num} 页: 累计 {len(out)} 份")
        time.sleep(0.5)
    return out


def list_periodic_reports(code: str, max_reports: int = 2,
                          begin: str = "2024-01-01") -> list[dict]:
    """定期报告列表（真实公开数据）。返回 [{announce_id, title, pub_date}]。"""
    org = _org_id(code)
    if not org:
        return []
    column = "sse" if code.startswith(("6", "9", "688")) else "szse"
    end = datetime.date.today().isoformat()
    rows = _query_announcements(code, org, column, CATEGORIES, "", begin, end,
                                max_reports)
    time.sleep(0.5)
    return rows


def list_announcements(code: str, doc_type: str, max_items: int = 10,
                       begin: str = "2022-01-01") -> list[dict]:
    """按类型采集扩展公告（业绩预告/分红/激励/ESG/调研/问询函）。

    doc_type ∈ CATEGORY_MAP ∪ KEYWORD_TYPES；返回 [{announce_id, title, pub_date, adjunct, doc_type}]。
    """
    org = _org_id(code)
    if not org:
        return []
    column = "sse" if code.startswith(("6", "9", "688")) else "szse"
    end = datetime.date.today().isoformat()
    if doc_type in CATEGORY_MAP:
        rows = _query_announcements(code, org, column, CATEGORY_MAP[doc_type],
                                    "", begin, end, max_items)
    elif doc_type in KEYWORD_TYPES:
        rows = _query_announcements(code, org, column, "",
                                    KEYWORD_TYPES[doc_type], begin, end, max_items)
        # 关键词检索可能带出回复类噪声，过滤明显非正文版本已由 _skip_title 兜底
    else:
        return []
    time.sleep(0.5)
    return [{**r, "doc_type": doc_type} for r in rows]


def _org_id(code: str) -> str | None:
    """从巨潮全量股票表（缓存 7 天）查 orgId。"""
    DOWNLOADS.mkdir(exist_ok=True)
    need_fetch = (not STOCK_LIST_CACHE.exists()
                  or time.time() - STOCK_LIST_CACHE.stat().st_mtime > 7 * 86400)
    if need_fetch:
        req = urllib.request.Request(
            "http://www.cninfo.com.cn/new/data/szse_stock.json", headers=UA)
        with urllib.request.urlopen(req, timeout=30) as resp:
            STOCK_LIST_CACHE.write_bytes(resp.read())
        time.sleep(0.5)
    data = json.loads(STOCK_LIST_CACHE.read_text(encoding="utf-8"))
    for s in data.get("stockList") or []:
        if s.get("code") == code:
            return s.get("orgId")
    return None


def _clean_title(title: str) -> str:
    title = re.sub(r"</?em>", "", title or "")
    return title.strip()


def _skip_title(title: str) -> bool:
    """过滤摘要/英文版/废止/意见回复等非正文版本。"""
    return any(k in title for k in ("摘要", "英文", "已取消", "意见", "提示公告",
                                    "公告格式", "H股", "H 股"))


def download_pdf(announce_id: str, adjunct: str | None = None,
                 doc_id: str | None = None) -> Path:
    """下载定期报告 PDF 到 downloads/，返回本地路径。

    adjunct 恢复链路（V2.2 阶段1）：调用方传入的 adjunct（通常来自
    documents.pdf_url 反解）优先；其次本地映射缓存；最后重新拉公告列表反查。
    """
    aid = announce_id[7:] if announce_id.startswith("cninfo_") else announce_id
    DOWNLOADS.mkdir(exist_ok=True)
    cached = adjunct or _adjunct_from_cache(aid)
    if not cached:
        cached = _adjunct_from_listing(aid, doc_id)
    if not cached:
        raise RuntimeError(f"未找到公告 {aid} 的 PDF 路径（映射缺失且列表反查失败）")
    dest = DOWNLOADS / f"cninfo_{aid}.pdf"
    if dest.exists() and dest.stat().st_size > 10_000 and dest.read_bytes()[:5] == b"%PDF-":
        return dest
    body = None
    last_err = ""
    for attempt in range(3):
        for url in (f"https://static.cninfo.com.cn/{cached}",
                    f"http://static.cninfo.com.cn/{cached}"):
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = resp.read()
                if body and len(body) >= 10_000 and body[:5] == b"%PDF-":
                    break
                last_err = f"体积异常 {len(body or b'')}B(疑似限流)"
                body = None
            except Exception as exc:
                last_err = str(exc)[:120]
        if body:
            break
        time.sleep(2 + attempt * 3)  # 退避重试
    if not body or len(body) < 10_000:
        raise RuntimeError(f"PDF 下载失败({last_err}): {cached}")
    dest.write_bytes(body)
    time.sleep(0.5)
    return dest


def _adjunct_from_cache(aid: str) -> str | None:
    """按 downloads 缓存的 adjunct 映射文件反查。"""
    map_file = DOWNLOADS / "cninfo_adjunct_map.json"
    if map_file.exists():
        mapping = json.loads(map_file.read_text(encoding="utf-8"))
        return mapping.get(aid)
    return None


def _adjunct_from_listing(aid: str, doc_id: str | None = None) -> str | None:
    """映射缺失时的兜底：重新拉公告列表按 announce_id 反查 adjunct。

    需要 code 才能查列表——doc_id 里只有 announce_id，因此从数据库
    documents.pdf_url（注册时写入的 static.cninfo.com.cn 完整链接）之外，
    再借助 companies：按 doc_id 反查 code。
    """
    if not doc_id:
        return None
    try:
        from app.db.connection import get_materials_conn
        conn = get_materials_conn()
        try:
            row = conn.execute(
                "SELECT code, title FROM documents WHERE id = ?", (doc_id,)).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        year_begin = "2020-01-01"  # 宽窗口反查
        reports = list_periodic_reports(row["code"], max_reports=40,
                                        begin=year_begin)
        for r in reports:
            if r["announce_id"] == aid:
                return r.get("adjunct")
    except Exception:
        return None
    return None


def remember_adjuncts(reports: list[dict]) -> None:
    """把 announce_id -> adjunct 写入映射缓存，供下载时反查。"""
    DOWNLOADS.mkdir(exist_ok=True)
    map_file = DOWNLOADS / "cninfo_adjunct_map.json"
    mapping = json.loads(map_file.read_text(encoding="utf-8")) if map_file.exists() else {}
    for r in reports:
        mapping[r["announce_id"]] = r["adjunct"]
    map_file.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
