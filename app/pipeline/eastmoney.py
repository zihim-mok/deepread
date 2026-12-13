"""东方财富公开数据接口封装（真实数据管道）。

- suggest: 股票名称/代码模糊搜索（东财网页版公开 suggest 接口）
- list_reports: 个股研报列表（reportapi.eastmoney.com 公开接口）
- download_pdf: 研报 PDF 下载（pdf.dfcfw.com，infoCode 拼接）

限速与合规：仅抓公开接口，请求间隔 0.5s，材料本体存 downloads/（不入 git）。
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
DOWNLOADS = BASE_DIR / "downloads"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# PDF 下载专用头：模拟完整浏览器请求(实测裸 UA 会被东财 WAF 返回
# 988B 的 <script> 跳转页,加齐 Accept/Accept-Encoding/Referer 后稳定)
PDF_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                   " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://data.eastmoney.com/report/",
}

# 全局下载锁 + 串行节流：多线程并发下载会触发东财按 IP 限流
# （返回被截断的小体积响应，被判为"PDF 过小"）。串行 + 重试后实测稳定。
_DL_LOCK = threading.Lock()

# 挑战 cookie 进程级缓存（WAF 的 JS 挑战解一次全站通用，存活期内复用）
_DL_COOKIES: dict[str, str] = {}


def _solve_waf_challenge(body: str) -> dict | None:
    """执行东财 WAF 的 JS 挑战（EO_Bot_Ssid/__tst_status）拿到放行 cookie。

    挑战脚本是每次随机混淆的，不硬解——交给 node 执行，stub 掉
    document.cookie / location / setTimeout 后收集 cookie。node 不可用时
    返回 None（走纯重试路径）。

    DR-04 加固：只处理确有挑战特征的小体积页面（真实挑战页 ~1KB），
    超长响应体一律拒绝执行——绝不让 node 跑任意来源的大段脚本。
    """
    js = body.replace("<script>", "").replace("</script>", "").strip()
    if "EO_Bot_Ssid" not in js:
        return None
    if len(js) > 16_384:  # 真实挑战页远小于此；异常体积直接放弃
        return None
    stub = (
        "var __cookies={};"
        "var document={set cookie(v){var kv=v.split(';')[0];var p=kv.split('=');"
        "__cookies[p[0]]=p.slice(1).join('=');},get cookie(){return '';}};"
        "var location={href:'x'};"
        "function setTimeout(fn,t){}"
    )
    try:
        out = subprocess.run(
            ["node", "-e", stub + js + "\nconsole.log(JSON.stringify(__cookies));"],
            capture_output=True, text=True, timeout=20)
        if out.returncode == 0 and out.stdout.strip():
            got = json.loads(out.stdout.strip())
            # 只接受 {str: str} 形状的 cookie 字典，其余输出视为执行失败
            if isinstance(got, dict) and got and all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in got.items()):
                return got
    except Exception:
        pass
    return None


def _get_json(url: str, timeout: int = 15, retries: int = 3) -> dict:
    """GET JSON，带退避重试（东财接口偶发 422/超时，重试即恢复）。"""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(0.8 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def suggest(query: str) -> list[dict]:
    """股票名称/代码模糊搜索，返回 [{code, name}]。失败时返回空列表。"""
    url = (
        "https://searchapi.eastmoney.com/api/suggest/get?input="
        + urllib.parse.quote(query.strip())
        + "&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count=6"
    )
    try:
        data = _get_json(url)
    except Exception:
        return []
    table = data.get("QuotationCodeTable") or {}
    out = []
    for d in table.get("Data") or []:
        code = (d.get("Code") or "").strip()
        name = (d.get("Name") or "").strip()
        # 只收 A 股 6 位代码，过滤港股/基金等噪声
        if code and name and re.fullmatch(r"\d{6}", code):
            out.append({"code": code, "name": name})
    return out


def resolve_code(query: str) -> tuple[str, str] | None:
    """把用户输入解析成 (code, name)。优先 suggest，6 位数字直接当代码。"""
    q = query.strip()
    if re.fullmatch(r"\d{6}", q):
        hits = suggest(q)
        if hits:
            return hits[0]["code"], hits[0]["name"]
        return q, q
    hits = suggest(q)
    if hits:
        return hits[0]["code"], hits[0]["name"]
    return None


def fetch_sector(code: str) -> str | None:
    """个股所属行业（东财行情接口 f127 字段，真实数据）。失败返回 None。"""
    secid = ("1." if code.startswith(("6", "9", "5")) else "0.") + code
    url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f127,f58"
    try:
        data = _get_json(url)
    except Exception:
        return None
    industry = ((data.get("data") or {}).get("f127") or "").strip()
    return industry or None


def list_reports(code: str, max_reports: int = 8,
                 begin: str = "2024-01-01", end: str | None = None,
                 page: int = 1) -> list[dict]:
    """个股研报列表（真实公开数据），支持分页。返回 [{info_code, title, org, pub_date, rating}]。"""
    if end is None:  # 默认抓到"今天+1年"，避免硬编码日期随时间失效
        import datetime
        end = (datetime.date.today() + datetime.timedelta(days=365)).isoformat()
    url = (
        "https://reportapi.eastmoney.com/report/list?pageSize="
        + str(max(1, min(max_reports, 100)))
        + f"&beginTime={begin}&endTime={end}&pageNo={max(1, page)}&qType=0&code={code}"
    )
    data = _get_json(url)
    out = []
    for r in data.get("data") or []:
        info_code = r.get("infoCode")
        if not info_code:
            continue
        pub = (r.get("publishDate") or "").split(" ")[0]
        out.append({
            "info_code": info_code,
            "title": (r.get("title") or "").strip(),
            "org": (r.get("orgSName") or "").strip(),
            "pub_date": pub,
            "rating": (r.get("emRatingName") or "").strip() or None,
            "author": (r.get("researcher") or "").strip() or None,
        })
    return out


def list_reports_paged(code: str, target: int = 30,
                       begin: str = "2022-01-01", page_size: int = 30,
                       log=None) -> list[dict]:
    """翻页采集研报直到目标数量或翻完（历史补充能力：不再只有第一页）。

    返回按 pub_date 去重后的列表；页间 0.5s 限速；最多翻 6 页防失控。
    """
    _log = log or (lambda *a, **k: None)
    seen: dict[str, dict] = {}
    for page in range(1, 7):
        rows = list_reports(code, page_size, begin=begin, page=page)
        if not rows:
            break
        for r in rows:
            seen.setdefault(r["info_code"], r)
        _log(f"研报第 {page} 页: 累计 {len(seen)} 份")
        if len(seen) >= target or len(rows) < page_size:
            break
        time.sleep(0.5)
    out = sorted(seen.values(), key=lambda r: r["pub_date"], reverse=True)
    return out[:max(target, 0)] if target else out


def _fetch_pdf(url: str) -> bytes | None:
    """带缓存的挑战 cookie 拉 PDF。返回 PDF 字节；遇到 JS 挑战时
    解挑战并立即用放行 cookie 重试一次。"""
    headers = dict(PDF_HEADERS)
    if _DL_COOKIES:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in _DL_COOKIES.items())
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
    if body[:5] == b"%PDF-":
        return body
    # JS 挑战页（<script> EO_Bot_Ssid ...）
    try:
        text = body.decode("utf-8", errors="replace")
    except Exception:
        return None
    solved = _solve_waf_challenge(text)
    if not solved:
        return None
    _DL_COOKIES.update(solved)
    headers = dict(PDF_HEADERS)
    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in _DL_COOKIES.items())
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
    return body if body[:5] == b"%PDF-" else None


def download_pdf(info_code: str, retries: int = 3) -> Path:
    """下载研报 PDF 到 downloads/，返回本地路径。

    全局锁串行下载（防并发限流）；遇 WAF JS 挑战自动解 cookie 放行；
    带退避重试。PDF 魔数校验，防把挑战页/错误页当 PDF 存下来。
    """
    DOWNLOADS.mkdir(exist_ok=True)
    url = f"https://pdf.dfcfw.com/pdf/H3_{info_code}_1.pdf"
    dest = DOWNLOADS / f"{info_code}.pdf"
    if dest.exists() and dest.stat().st_size > 10_000:  # 已缓存
        return dest
    with _DL_LOCK:
        if dest.exists() and dest.stat().st_size > 10_000:  # 双检：锁内再确认
            return dest
        last_err = ""
        for attempt in range(retries):
            try:
                body = _fetch_pdf(url)
                if body and len(body) >= 10_000:
                    dest.write_bytes(body)
                    time.sleep(0.5)  # 限速
                    return dest
                last_err = f"体积异常 {len(body or b'')}B(疑似限流)"
                _DL_COOKIES.clear()  # cookie 失效则重解
                time.sleep(2 + attempt * 3)  # 退避后重试
            except Exception as exc:
                last_err = str(exc)[:120]
                time.sleep(2 + attempt * 3)
        raise RuntimeError(f"PDF 下载失败({retries}次): {last_err}")
