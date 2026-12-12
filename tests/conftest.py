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
# 测试凭据（.env 的 load_dotenv 默认不覆盖已存在变量）
os.environ.setdefault("AUTH_USER", "tuser")
os.environ.setdefault("AUTH_PASS", "tpass")
os.environ.pop("DEEPSEEK_API_KEY", None)  # 测试绝不调用付费 LLM

import pytest  # noqa: E402


@pytest.fixture()
def client():
    """已建空 schema 的 FastAPI TestClient。"""
    from fastapi.testclient import TestClient
    from app.main import app

    return TestClient(app)
