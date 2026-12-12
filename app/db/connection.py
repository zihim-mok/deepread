"""双库连接管理：材料库（materials.db）与记忆库（memory.db）分离。

材料库可随时重建，记忆库是长期积累状态，备份与生命周期策略各自独立。
"""
from __future__ import annotations

import pathlib
import sqlite3

BASE_DIR = pathlib.Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"

MATERIALS_DB = DATA_DIR / "materials.db"
MEMORY_DB = DATA_DIR / "memory.db"


def _connect(db_path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_materials_conn() -> sqlite3.Connection:
    """材料库连接：文档索引、抽取记录、承诺/语气/问答/审计统计。"""
    conn = _connect(MATERIALS_DB)
    # 轻量迁移：documents.read_pages（智能选页的入选页码 JSON）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    if "read_pages" not in cols:
        conn.execute("ALTER TABLE documents ADD COLUMN read_pages TEXT")
        conn.commit()
    return conn


def get_memory_conn() -> sqlite3.Connection:
    """记忆库连接：公司档案事实、信用分历史、会话、错题本。"""
    return _connect(MEMORY_DB)
