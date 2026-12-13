"""非破坏性数据库迁移。

V2.1：来源信息贯穿（发布机构/原始链接/采集平台等）。
V2.2 阶段1：文档状态机列（doc_status/pdf_size/pdf_hash/downloaded_at）。

幂等：启动时检查列是否存在，缺失才 ALTER TABLE ADD COLUMN。
旧数据列值为 NULL（真实回填由 backfill_sources / docstore.migrate_legacy_paths
完成，无法确认时展示层显示"机构未识别"，数据库不编造）。
"""
from __future__ import annotations

import sqlite3

from app.db.connection import get_materials_conn

# (表, 列, 类型)
_NEW_COLUMNS = [
    ("documents", "broker", "TEXT"),          # 发布机构：中信证券 / 公司自身（定期报告）
    ("documents", "source_url", "TEXT"),      # 原始报告页链接
    ("documents", "pdf_url", "TEXT"),         # 原始 PDF 链接
    ("documents", "platform", "TEXT"),        # 采集平台：东方财富 / 巨潮资讯网
    ("documents", "author", "TEXT"),          # 分析师（来源确实提供时才填）
    ("documents", "report_period", "TEXT"),   # 财务报告期 YYYY-12-31 等
    # V2.2 阶段1：文档状态机（docstore.py 状态常量）
    ("documents", "doc_status", "TEXT"),      # registered/pending_download/downloading/pdf_ready/indexed/analyzed/*_failed
    ("documents", "pdf_size", "INTEGER"),     # 缓存文件字节数
    ("documents", "pdf_hash", "TEXT"),        # sha256 前 32 位（去重/完整性）
    ("documents", "downloaded_at", "TEXT"),   # 最近一次 PDF 落盘时间
    # V2.2 阶段2：扩展公告子类型（forecast/dividend/incentive/esg/ir_activity/inquiry）
    ("documents", "doc_type", "TEXT"),
]


def migrate_sources() -> list[str]:
    """返回本次实际新增的列名（用于日志/测试断言）。"""
    added: list[str] = []
    conn = get_materials_conn()
    try:
        existing = {r["name"] for r in conn.execute(
            "PRAGMA table_info(documents)").fetchall()}
        for table, col, typ in _NEW_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                added.append(col)
        conn.commit()
    finally:
        conn.close()
    return added


# memory.db 列迁移（V2.2 阶段3）：用户归属会话 + 结构化引用记录
_MEMORY_COLUMNS = [
    ("sessions", "username", "TEXT"),     # 会话归属用户（隔离）
    ("sessions", "title", "TEXT"),        # 会话标题（自动生成/可改）
    ("sessions", "pinned", "INTEGER DEFAULT 0"),
    ("sessions", "archived", "INTEGER DEFAULT 0"),
    ("sessions", "doc_id", "TEXT"),       # 文档范围会话（Reader 内提问）
    ("messages", "citations", "TEXT"),    # 结构化引用 JSON（刷新后不再猜）
    ("messages", "meta", "TEXT"),         # 模式/token/模型等 JSON
    ("messages", "model", "TEXT"),
]


def migrate_memory() -> list[str]:
    """memory 库幂等列迁移。返回本次新增的列名。"""
    import sqlite3

    from app.db.connection import MEMORY_DB

    added: list[str] = []
    conn = sqlite3.connect(MEMORY_DB)
    conn.row_factory = sqlite3.Row
    try:
        for table, col, typ in _MEMORY_COLUMNS:
            cols = {r["name"] for r in conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
            if cols and col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                added.append(f"{table}.{col}")
        conn.commit()
    finally:
        conn.close()
    return added
