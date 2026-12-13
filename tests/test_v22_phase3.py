"""V2.2 阶段3 测试：BYOK 密钥加密/SSRF 防护/用户会话隔离/结构化引用持久化。"""
from __future__ import annotations

import json
import socket  # noqa: F401  （monkeypatch 引用名）

from app import llm as llm_mod
from app.core import agent


def test_01_secret_roundtrip():
    """API Key 加密往返：解密一致、密文不含明文、同明文两次密文不同。"""
    enc1 = llm_mod.encrypt_secret("sk-test-1234567890")
    enc2 = llm_mod.encrypt_secret("sk-test-1234567890")
    assert llm_mod.decrypt_secret(enc1) == "sk-test-1234567890"
    assert enc1 != enc2  # 随机盐
    assert "sk-test" not in enc1  # 密文不含明文（hex 也无）
    assert llm_mod.decrypt_secret("garbage1234") is None  # 篡改拒绝
    assert llm_mod.mask_key("sk-abcdefgh1234") == "••••1234"


def test_02_ssrf_guard(monkeypatch):
    """私网/回环/保留地址拒绝，异常主机拒绝；公网域名无 DNS 环境下跳过正向例。"""
    # 127.0.0.1 与 10.x 直接解析（无 DNS）
    for url, host_part in [("http://127.0.0.1:8080/v1", "127.0.0.1"),
                           ("http://10.0.0.5/v1", "10.0.0.5")]:
        monkeypatch.setattr("socket.getaddrinfo",
                            lambda h, p: [(None, None, None, "", (host_part, 0))])
        err = llm_mod.validate_base_url(url)
        assert err and "SSRF" in err
    # 协议白名单
    assert "http" in llm_mod.validate_base_url("ftp://x/v1") or \
           llm_mod.validate_base_url("ftp://x/v1")
    assert llm_mod.validate_base_url("")
    # 显式放行（本地开发）
    monkeypatch.setenv("ALLOW_PRIVATE_LLM_BASE", "1")
    assert llm_mod.validate_base_url("http://127.0.0.1:8000/v1") is None


def test_03_profile_crud_and_assignment(monkeypatch):
    """BYOK CRUD + 任务分配 + resolve 回落。"""
    # 测试环境无 DNS：把任意主机解析为公网 IP
    monkeypatch.setattr("socket.getaddrinfo",
                        lambda h, p: [(None, None, None, "", ("8.8.8.8", 0))])
    user = "u_test1"
    r = llm_mod.upsert_profile(user, {
        "name": "我的配置", "provider": "custom",
        "base_url": "https://api.example.com/v1",
        "model": "m1", "api_key": "sk-xyz987654321"})
    assert r["ok"]
    pid = r["id"]
    profiles = llm_mod.list_profiles(user)
    assert any(p["id"] == pid and p["model"] == "m1" for p in profiles)
    # 响应不含明文 key，只有尾 4 位
    assert all("sk-xyz" not in json.dumps(p) for p in profiles)
    assert any(p.get("api_key_masked") == "••••4321" for p in profiles if p["id"] == pid)
    # 分配 chat → resolve 到用户配置
    assert llm_mod.set_assignment(user, "chat", pid)["ok"]
    cfg = llm_mod.resolve_config(user, "chat")
    assert cfg["source"] == "user" and cfg["api_key"] == "sk-xyz987654321"
    # 其他任务未分配 → 系统
    assert llm_mod.resolve_config(user, "extract")["source"] == "system"
    # 别的用户拿不到
    assert llm_mod.resolve_config("u_other", "chat")["source"] == "system"
    # 删除 + 解除分配
    assert llm_mod.delete_profile(user, pid)
    assert llm_mod.resolve_config(user, "chat")["source"] == "system"


def test_04_sessions_user_isolation():
    """会话按用户隔离：列表/详情/改名/删除不越权。"""
    u1, u2 = "iso_u1", "iso_u2"
    sid1 = agent._get_or_create_session("000338", None, u1, None, "会话1")
    agent._save_message(sid1, "user", "u1 的问题")
    agent._save_message(sid1, "assistant", "回答", 10,
                        citations=[{"material_id": "m_x", "pages": [1]}])
    # u2 看不到 u1 的会话
    assert agent.list_sessions(u2) == []
    assert all(s["id"] != sid1 for s in agent.list_sessions(u1, "000651"))
    assert agent.session_messages(u2, sid1) is None
    # u2 改不了/删不掉
    assert not agent.update_session(u2, sid1, {"title": "hack"})
    assert not agent.delete_session(u2, sid1)
    # u1 正常改名/结构化引用回读
    assert agent.update_session(u1, sid1, {"title": "改名后", "pinned": 1})
    data = agent.session_messages(u1, sid1)
    assert data["session"]["title"] == "改名后"
    assistant = [m for m in data["messages"] if m["role"] == "assistant"][0]
    assert assistant["citations"] == [{"material_id": "m_x", "pages": [1]}]
    # 清理
    assert agent.delete_session(u1, sid1)
