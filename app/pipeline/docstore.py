"""统一文档存储服务（V2.2 阶段1）：登记、下载、校验、状态机、缓存恢复。

职责：把 PDF 生命周期从"深读管道的副产品"中解耦出来——
下载成功即登记（不等 LLM），AI 分析失败不影响原文可读。

文档状态机（documents.doc_status）：
  registered      已登记（仅有元数据）
  pending_download 待下载
  downloading     下载中
  pdf_ready       原文可读（PDF 已缓存并校验通过）
  indexed         已索引（document_pages + FTS 就绪）
  analyzed        已分析（LLM 深读完成）
  download_failed / index_failed / analysis_failed

存储目录：环境变量 PDF_STORE_DIR（默认 <项目>/downloads），持久化，
重新部署后只需保证该目录不丢（或依赖 pdf_url 自动恢复）。

路径策略：documents.pdf_path 统一存相对路径（相对 STORE_DIR），
跨机器/部署环境迁移不再失效；读取时与 STORE_DIR 拼接。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib

from app.db.connection import get_materials_conn

STORE_DIR = pathlib.Path(
    os.environ.get("PDF_STORE_DIR",
                   str(pathlib.Path(__file__).resolve().parents[2] / "downloads"))
)

# 文档状态常量（也是允许写入的值白名单）
ST_REGISTERED = "registered"
ST_PENDING_DL = "pending_download"
ST_DOWNLOADING = "downloading"
ST_PDF_READY = "pdf_ready"
ST_INDEXED = "indexed"
ST_ANALYZED = "analyzed"
ST_DL_FAILED = "download_failed"
ST_IDX_FAILED = "index_failed"
ST_ANA_FAILED = "analysis_failed"

MIN_PDF_BYTES = 10_000


def resolve_path(pdf_path: str | None) -> pathlib.Path | None:
    """相对/旧绝对路径统一解析为当前 STORE_DIR 下的实际路径。

    兼容三种历史形态：
    - 相对路径（V2.2 起）：STORE_DIR / pdf_path
    - 绝对路径指向本机 STORE_DIR：直接用（迁移后一致性兜底）
    - 绝对路径指向其他机器/旧部署目录：按文件名回退到 STORE_DIR 下找
    """
    if not pdf_path:
        return None
    p = pathlib.Path(pdf_path)
    if not p.is_absolute():
        p = STORE_DIR / p
    if p.exists():
        return p
    # 旧部署绝对路径失效：按文件名在本库 STORE_DIR 下重找
    fallback = STORE_DIR / p.name
    if fallback.exists():
        return fallback
    return None


def validate_pdf(path: pathlib.Path) -> tuple[bool, str, int | None]:
    """缓存校验：不只看大小——魔数 + pypdf 可解析性。

    返回 (ok, reason, pages)。文件损坏时 reason 说明问题，可触发重下。
    """
    try:
        if not path.exists():
            return False, "file_missing", None
        size = path.stat().st_size
        if size < MIN_PDF_BYTES:
            return False, "corrupted(too small)", None
        with path.open("rb") as fh:
            head = fh.read(5)
        if head != b"%PDF-":
            return False, "corrupted(not pdf)", None
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        return True, "", len(reader.pages)
    except Exception as exc:
        return False, f"corrupted({str(exc)[:80]})", None


def _pdf_hash(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:32]


def classify_error(exc: Exception) -> str:
    """下载/读取异常 → 粗分类（前端据此展示对应重试操作）。"""
    s = str(exc).lower()
    if "401" in s or "403" in s or "forbidden" in s or "unauthorized" in s:
        return "auth_failed"
    if "timed out" in s or "timeout" in s or "urlopen error" in s or "connection" in s:
        return "network_error"
    if "corrupted" in s or "not pdf" in s:
        return "corrupted"
    return "upstream_error"


def set_status(doc_id: str, status: str, extra: dict | None = None) -> None:
    """状态机落库（extra 可带 pdf_path/pdf_size/pdf_hash/pdf_pages 等更新）。"""
    conn = get_materials_conn()
    try:
        sets = ["doc_status = ?"]
        vals: list = [status]
        for k, v in (extra or {}).items():
            if k in ("pdf_path", "pdf_size", "pdf_hash", "pages"):
                sets.append(f"{k} = ?")
                vals.append(v)
        if status == ST_PDF_READY:
            sets.append("downloaded_at = ?")
            vals.append(datetime.datetime.now().isoformat())
        vals.append(doc_id)
        conn.execute(f"UPDATE documents SET {', '.join(sets)} WHERE id = ?", vals)
        conn.commit()
    finally:
        conn.close()


def register_pdf(doc_id: str, path: pathlib.Path) -> dict:
    """下载完成即登记：校验 → 相对路径/大小/哈希/页数 → pdf_ready。

    与 LLM 完全解耦：这是"点获取原文后立即可读"的落库动作。
    校验失败时置 download_failed 并如实返回原因。
    """
    ok, reason, pages = validate_pdf(path)
    if not ok:
        set_status(doc_id, ST_DL_FAILED)
        return {"status": "failed", "doc_status": ST_DL_FAILED,
                "error_type": reason, "reason": reason}
    rel = path.resolve().relative_to(STORE_DIR.resolve()).as_posix()
    set_status(doc_id, ST_PDF_READY, extra={
        "pdf_path": rel,
        "pdf_size": path.stat().st_size,
        "pdf_hash": _pdf_hash(path),
        "pages": pages,
    })
    # documents.pages 此前只在深读后更新；下载成功即有真实页数
    conn = get_materials_conn()
    try:
        conn.execute(
            "UPDATE documents SET pages = COALESCE(NULLIF(pages,0), ?) WHERE id = ?",
            (pages, doc_id))
        conn.commit()
    finally:
        conn.close()
    return {"status": "ok", "doc_status": ST_PDF_READY,
            "pdf_path": rel, "pages": pages,
            "size": path.stat().st_size}


def _download_broker(doc_id: str, info_code: str) -> pathlib.Path:
    from app.pipeline import eastmoney
    return eastmoney.download_pdf(info_code)


def _download_periodic(doc_id: str, announce_id: str, pdf_url: str | None) -> pathlib.Path:
    from app.pipeline import cninfo
    # 恢复链路优先级：DB pdf_url > 本地映射缓存 > 重新拉列表反查
    adjunct = None
    if pdf_url:
        # http://static.cninfo.com.cn/finalpage/2025-03-28/xxx.PDF → 路径部分
        marker = "static.cninfo.com.cn/"
        if marker in pdf_url:
            adjunct = pdf_url.split(marker, 1)[1]
    return cninfo.download_pdf(announce_id, adjunct=adjunct, doc_id=doc_id)


def ensure_pdf(doc_id: str, log=None) -> dict:
    """确保文档 PDF 可读（缓存命中/恢复/重新下载统一入口）。

    返回 {status: ok|failed, doc_status, path?, pages?, reason?, error_type?}。
    """
    _log = log or (lambda *a, **k: None)
    conn = get_materials_conn()
    try:
        row = conn.execute(
            "SELECT id, source, pdf_path, pdf_url FROM documents WHERE id = ?",
            (doc_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"status": "failed", "error_type": "not_found", "reason": "doc not found"}

    STORE_DIR.mkdir(exist_ok=True)
    # 1) 缓存命中（含旧绝对路径按文件名恢复）：校验通过直接修复路径
    cached = resolve_path(row["pdf_path"])
    if cached:
        ok, reason, pages = validate_pdf(cached)
        if ok:
            rel = cached.resolve().relative_to(STORE_DIR.resolve()).as_posix()
            if (row["pdf_path"] or "") != rel or row["pdf_path"] == str(cached):
                set_status(doc_id, ST_PDF_READY, extra={"pdf_path": rel})
            cur = _current_status(doc_id)
            if cur not in (ST_INDEXED, ST_ANALYZED):
                set_status(doc_id, ST_PDF_READY)
            return {"status": "ok", "doc_status": cur or ST_PDF_READY,
                    "pdf_path": rel, "pages": pages, "path": str(cached)}
        _log(f"缓存校验失败（{reason}），尝试重新下载")
        set_status(doc_id, ST_PENDING_DL)

    # 2) 下载（状态 downloading → 成功即登记）
    set_status(doc_id, ST_DOWNLOADING)
    try:
        if (row["source"] or "") == "periodic_report":
            aid = doc_id[len("d_cninfo_"):] if doc_id.startswith("d_cninfo_") else doc_id
            path = _download_periodic(doc_id, aid, row["pdf_url"])
        else:
            path = _download_broker(doc_id, doc_id[2:])
    except Exception as exc:
        set_status(doc_id, ST_DL_FAILED)
        etype = classify_error(exc)
        return {"status": "failed", "doc_status": ST_DL_FAILED,
                "error_type": etype, "reason": str(exc)[:200]}

    result = register_pdf(doc_id, path)
    if result["status"] == "ok":
        result["path"] = str(path)
    return result


def _current_status(doc_id: str) -> str | None:
    conn = get_materials_conn()
    try:
        r = conn.execute(
            "SELECT doc_status FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return r["doc_status"] if r else None
    finally:
        conn.close()


def migrate_legacy_paths() -> int:
    """存量修复：旧绝对路径 → 相对路径；doc_status 按真实文件/索引/分析状态推导。

    幂等；返回修复的行数。推导规则（不编造，只按库内证据）：
    - PDF 在盘且校验通过 → pdf_ready
    - document_pages 有记录 → indexed
    - materials.status = done → analyzed
    - 其余 → registered / download_failed（原 pdf_path 有值但文件丢了）
    """
    conn = get_materials_conn()
    fixed = 0
    try:
        rows = conn.execute(
            "SELECT d.id, d.pdf_path, d.pages, m.status AS m_status,"
            " (SELECT COUNT(*) FROM document_pages p WHERE p.doc_id = d.id) AS npages"
            " FROM documents d LEFT JOIN materials m ON m.doc_id = d.id").fetchall()
    finally:
        conn.close()
    STORE_DIR.mkdir(exist_ok=True)
    store_resolved = STORE_DIR.resolve()
    for r in rows:
        doc_id = r["id"]
        updates: dict = {}
        p = resolve_path(r["pdf_path"]) if r["pdf_path"] else None
        if p and not p.exists():
            # 旧绝对路径（迁移部署后失效）→ 尝试 STORE_DIR 下同名文件兜底
            fallback = STORE_DIR / pathlib.Path(r["pdf_path"]).name
            p = fallback if fallback.exists() else None
        if p:
            # 文件在 STORE_DIR 外（如旧部署的绝对路径）→ 收编进 STORE_DIR
            try:
                p.resolve().relative_to(store_resolved)
            except ValueError:
                try:
                    import shutil
                    dest = STORE_DIR / p.name
                    if not dest.exists() and p.exists():
                        shutil.copyfile(p, dest)
                    p = dest if dest.exists() else None
                except Exception:
                    p = None
        if p:
            ok, _, pages = validate_pdf(p)
            if ok:
                try:
                    rel = p.resolve().relative_to(store_resolved).as_posix()
                except ValueError:
                    rel = p.name  # 收编失败时仍按文件名兜底（读取按 STORE_DIR 解析）
                if (r["pdf_path"] or "") != rel:
                    updates["pdf_path"] = rel
                if r["m_status"] == "done":
                    status = ST_ANALYZED
                elif r["npages"] > 0:
                    status = ST_INDEXED
                else:
                    status = ST_PDF_READY
            else:
                status = ST_DL_FAILED
        else:
            status = ST_DL_FAILED if r["pdf_path"] else ST_REGISTERED
        updates["doc_status"] = status
        conn = get_materials_conn()
        try:
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE documents SET {sets} WHERE id = ?",
                         (*updates.values(), doc_id))
            conn.commit()
            fixed += 1
        except Exception:
            pass  # 单行修复失败不阻塞其余
        finally:
            conn.close()
    return fixed


def storage_stats() -> dict:
    """数据管理页用：PDF 缓存规模与状态分布。"""
    conn = get_materials_conn()
    try:
        dist = [dict(r) for r in conn.execute(
            "SELECT doc_status AS status, COUNT(*) AS n FROM documents"
            " GROUP BY doc_status ORDER BY n DESC").fetchall()]
        total_size = conn.execute(
            "SELECT COALESCE(SUM(pdf_size),0) AS s FROM documents").fetchone()["s"]
        n_cached = conn.execute(
            "SELECT COUNT(*) AS n FROM documents WHERE doc_status IN"
            " ('pdf_ready','indexed','analyzed')").fetchone()["n"]
    finally:
        conn.close()
    disk = 0
    if STORE_DIR.exists():
        disk = sum(f.stat().st_size for f in STORE_DIR.glob("*.pdf")
                   if f.is_file())
    return {"by_status": dist, "registered_cached": n_cached,
            "tracked_size": total_size, "disk_size": disk,
            "store_dir": str(STORE_DIR)}
