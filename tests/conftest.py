"""pytest 全局夹具：数据目录隔离 + 测试凭据。

必须在导入 app.* 之前设置 DEEPREAD_DATA_DIR（connection.py 导入时求值），
保证测试永远落在临时目录，绝不触碰真实 data/ 双库。
"""
from __future__ import annotations

import os
import pathlib
import tempfile

_TMP_DATA = pathlib.Path(tempfile.mkdtemp(prefix="deepread_test_"))
os.environ["DEEPREAD_DATA_DIR"] = str(_TMP_DATA)
# PDF 存储同样隔离到临时目录（docstore 在导入时读该环境变量）
os.environ["PDF_STORE_DIR"] = str(_TMP_DATA / "downloads")
# 测试凭据（.env 的 load_dotenv 默认不覆盖已存在变量）
os.environ.setdefault("AUTH_USER", "tuser")
os.environ.setdefault("AUTH_PASS", "tpass")
os.environ.pop("DEEPSEEK_API_KEY", None)  # 测试绝不调用付费 LLM

import pytest  # noqa: E402

# 测试库 schema + 幂等列迁移（与 app 启动同路径）
from app.db.connection import ensure_data_dir, get_materials_conn  # noqa: E402
from app.db.migrate import migrate_sources  # noqa: E402
from app.db.seed import _apply_schema  # noqa: E402
import sqlite3  # noqa: E402

ensure_data_dir()
try:
    from app.db.connection import MEMORY_DB
    _apply_schema(get_materials_conn(), "materials_schema.sql")
    _apply_schema(sqlite3.connect(MEMORY_DB), "memory_schema.sql")
    migrate_sources()
except Exception:
    pass  # 个别测试自建库时再迁移


@pytest.fixture()
def client():
    """已建空 schema 的 FastAPI TestClient（未认证，用于门禁测试）。"""
    from fastapi.testclient import TestClient
    from app.main import app

    return TestClient(app)


@pytest.fixture()
def auth_client():
    """带登录 token 的 TestClient（用户名口令来自 conftest 环境变量）。"""
    from fastapi.testclient import TestClient
    from app.main import app

    c = TestClient(app)
    r = c.post("/api/auth/login",
               json={"user": os.environ["AUTH_USER"], "password": os.environ["AUTH_PASS"]})
    assert r.status_code == 200
    c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
    return c
