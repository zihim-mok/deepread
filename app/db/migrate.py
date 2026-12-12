"""非破坏性数据库迁移：V2.1 来源信息贯穿（发布机构/原始链接/采集平台等）。

幂等：启动时检查列是否存在，缺失才 ALTER TABLE ADD COLUMN。
旧数据列值为 NULL（真实回填由 backfill_sources 完成，无法确认时
展示层显示「机构未识别」，数据库不编造）。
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
