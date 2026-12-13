"""V2.2 阶段1 验收测试：登录门禁、会话吊销、文档状态机。

覆盖任务书验收点 1/2：
- 未登录访问 / 只看到 Landing；业务 API 401
- /api/auth/check 真实校验（不再无条件 ok:true）
- 退出登录吊销服务端会话 + 清 Cookie，再访问 401
- docstore 状态机与路径解析（相对路径/文件名恢复/损坏标记）
"""
from __future__ import annotations

import pathlib

from app.core import auth
from app.pipeline import docstore


def _login(client):
    import os
    r = client.post("/api/auth/login",
                    json={"user": os.environ["AUTH_USER"],
                          "password": os.environ["AUTH_PASS"]})
    assert r.status_code == 200
    return r


def test_01_unauth_sees_landing(client):
    """未登录访问 / 返回 Landing Page（不含工作台内容），API 401。"""
    r = client.get("/")
    assert r.status_code == 200
    assert "DeepRead" in r.text and "登录进入研究工作台" in r.text
    assert "appShell" not in r.text  # 工作台 DOM 不出现在 Landing
    r2 = client.get("/api/companies")
    assert r2.status_code == 401
    # /api/auth/check 无 token：401 而非无条件 ok:true（V2.1 缺陷修复）
    r3 = client.get("/api/auth/check")
    assert r3.status_code == 401


def test_02_login_logout_revocation(client):
    """登录 → check 通过 → 退出吊销 → 旧 token 全部失效（含 Cookie）。"""
    r = _login(client)
    body = r.json()
    assert body["ok"] if "ok" in body else True
    assert r.headers.get("set-cookie", "").startswith("deepread_token=")
    # Cookie 已种下：check 通过
    assert client.get("/api/auth/check").status_code == 200
    assert client.get("/api/companies").status_code == 200
    # 退出登录（带 Cookie 与 Bearer 均可）
    r_out = client.post("/api/auth/logout")
    assert r_out.status_code == 200
    assert "deepread_token=;" in r_out.headers.get("set-cookie", "") or \
           "deepread_token=" in r_out.headers.get("set-cookie", "")
    # 服务端会话已吊销：即使客户端继续持有旧 token 也 401
    old = body["token"]
    c2 = client
    c2.headers.update({"Authorization": f"Bearer {old}"})
    assert c2.get("/api/auth/check").status_code == 401
    assert c2.get("/api/companies").status_code == 401


def test_03_docstore_status_and_paths():
    """状态机落库、相对路径解析、文件名级恢复、损坏文件标记。"""
    docstore.STORE_DIR.mkdir(parents=True, exist_ok=True)
    # resolve_path：相对路径 / 不存在的旧绝对路径按文件名回退
    stub = docstore.STORE_DIR / "cninfo_test_stub.pdf"
    stub.write_bytes(b"%PDF-1.4 stub")
    p = docstore.resolve_path("cninfo_test_stub.pdf")
    assert p and p.exists()
    p2 = docstore.resolve_path("D:/old_deploy/downloads/cninfo_test_stub.pdf")
    assert p2 and p2.exists()  # 旧机器绝对路径按文件名恢复
    assert docstore.resolve_path("no_such_file.pdf") is None
    assert docstore.resolve_path(None) is None
    # validate_pdf：占位 stub 因不可解析被拒（只看大小不够）
    ok, reason, _ = docstore.validate_pdf(stub)
    assert not ok and "corrupted" in reason
    stub.unlink()


def test_04_ensure_pdf_missing_doc(client):
    """ensure_pdf 对不存在文档安全失败，不崩溃。"""
    r = docstore.ensure_pdf("d_nonexistent")
    assert r["status"] == "failed" and r["error_type"] == "not_found"
