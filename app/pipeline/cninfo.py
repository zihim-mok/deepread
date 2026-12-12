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


def _post_form(url: str, form: dict, timeout: int = 20) -> dict:
    body = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=body, headers={
        **UA, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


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


def list_periodic_reports(code: str, max_reports: int = 2,
                          begin: str = "2024-01-01") -> list[dict]:
    """定期报告列表（真实公开数据）。返回 [{announce_id, title, pub_date}]。"""
    org = _org_id(code)
    if not org:
        return []
    column = "sse" if code.startswith(("6", "9", "688")) else "szse"
    end = datetime.date.today().isoformat()
    data = _post_form(
        "http://www.cninfo.com.cn/new/hisAnnouncement/query",
        {"pageNum": 1, "pageSize": 30, "column": column, "tabName": "fulltext",
         "plate": "", "stock": f"{code},{org}", "searchkey": "", "secid": "",
         "category": CATEGORIES, "trade": "",
         "seDate": f"{begin}~{end}", "sortName": "", "sortType": "",
         "isHLtitle": "true"})
    out = []
    for a in data.get("announcements") or []:
        title = _clean_title(a.get("announcementTitle"))
        adjunct = a.get("adjunctUrl") or ""
        aid = (a.get("announcementId") or adjunct.split("/")[-1].split(".")[0])
        if not title or not adjunct or _skip_title(title):
            continue
        ts = a.get("announcementTime")
        pub = (datetime.datetime.fromtimestamp(ts / 1000).date().isoformat()
               if isinstance(ts, (int, float)) else "")
        out.append({"announce_id": str(aid), "title": title,
                    "pub_date": pub, "adjunct": adjunct})
        if len(out) >= max_reports:
            break
    time.sleep(0.5)
    return out


def download_pdf(announce_id: str) -> Path:
    """下载定期报告 PDF 到 downloads/（announce_id 兼容 m_cninfo_xxx 前缀）。"""
    aid = announce_id[7:] if announce_id.startswith("cninfo_") else announce_id
    DOWNLOADS.mkdir(exist_ok=True)
    # adjunct 路径必须从公告列表反查：先查本地缓存，无则按 id 拼常见路径失败时报错
    cached = _adjunct_from_cache(aid)
    if not cached:
        raise RuntimeError(f"未找到公告 {aid} 的 PDF 路径，请重新运行研究以刷新列表")
    dest = DOWNLOADS / f"cninfo_{aid}.pdf"
    if dest.exists() and dest.stat().st_size > 10_000:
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
    """从数据库 documents.pdf_path 之外，按 downloads 缓存与最近列表匹配 adjunct。

    这里简化：研报列表落库时把 adjunct 记入 documents.pdf_path 为空、
    以 announce_id 反查由调用方传入列表缓存。实现上直接扫描最近一次列表查询
    保存的 adjunct 映射文件。
    """
    map_file = DOWNLOADS / "cninfo_adjunct_map.json"
    if map_file.exists():
        mapping = json.loads(map_file.read_text(encoding="utf-8"))
        return mapping.get(aid)
    return None


def remember_adjuncts(reports: list[dict]) -> None:
    """把 announce_id -> adjunct 写入映射缓存，供下载时反查。"""
    DOWNLOADS.mkdir(exist_ok=True)
    map_file = DOWNLOADS / "cninfo_adjunct_map.json"
    mapping = json.loads(map_file.read_text(encoding="utf-8")) if map_file.exists() else {}
    for r in reports:
        mapping[r["announce_id"]] = r["adjunct"]
    map_file.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
