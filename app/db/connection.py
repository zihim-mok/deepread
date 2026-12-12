"""双库连接管理：材料库（materials.db）与记忆库（memory.db）分离。

材料库可随时重建，记忆库是长期积累状态，备份与生命周期策略各自独立。

环境变量 DEEPREAD_DATA_DIR 可重定向数据目录（测试隔离用，默认项目 data/）。
"""
from __future__ import annotations

import os
import pathlib
import sqlite3

BASE_DIR = pathlib.Path(__file__).resolve().parents[2]

# DR-01 止损：数据目录启动时自动创建（首次 clone 后直接 uvicorn 启动不再报错）。
# 支持环境变量重定向，pytest 用临时目录隔离，绝不触碰真实库。
DATA_DIR = pathlib.Path(
    os.environ.get("DEEPREAD_DATA_DIR") or (BASE_DIR / "data"))

MATERIALS_DB = DATA_DIR / "materials.db"
MEMORY_DB = DATA_DIR / "memory.db"


def ensure_data_dir() -> None:
    """确保数据目录存在（幂等）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _connect(db_path: pathlib.Path) -> sqlite3.Connection:
    ensure_data_dir()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_materials_conn() -> sqlite3.Connection:
    """材料库连接：文档索引、抽取记录、承诺/语气/问答/审计统计。

    轻量迁移随连接执行（幂等：列已存在则跳过），空库由 main 启动时建 schema。
    """
    conn = _connect(MATERIALS_DB)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    if cols and "read_pages" not in cols:
        conn.execute("ALTER TABLE documents ADD COLUMN read_pages TEXT")
        conn.commit()
    return conn


def get_memory_conn() -> sqlite3.Connection:
    """记忆库连接：公司档案事实、信用分历史、会话、错题本。"""
    return _connect(MEMORY_DB)
