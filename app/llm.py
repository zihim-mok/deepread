"""模型接入层（V2.2 阶段3 重构）：BYOK 多服务商 + 按任务分配 + 密钥加密。

- Provider Adapter：DeepSeek / OpenAI 兼容 / 智谱 GLM / 通义千问 / 硅基流动 /
  自定义——全部走 OpenAI 兼容协议，但各平台默认 Base URL 不同，
  模型列表能力也不一样，不假装它们完全相同。
- 用户配置存 memory.db（llm_profiles），API Key 用服务端密钥加密落库，
  不进 localStorage/URL/日志/响应明文。
- 按任务分配：chat / extract / verify / ocr 可分别指定模型配置；
  未分配时回落系统环境变量配置（.env LLM_*）。
- SSRF 防护：自定义 Base URL 只允许 http(s) 且解析到公网地址
  （本地开发用 ALLOW_PRIVATE_LLM_BASE=1 显式放行）。
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import urllib.error
import urllib.request

from app.core.config import BASE_DIR, load_dotenv

load_dotenv()

import secrets  # noqa: E402


# ---- Provider 定义 -----------------------------------------------------------

PROVIDERS = {
    "system":      {"label": "系统默认", "base": None, "models_api": False},
    "deepseek":    {"label": "DeepSeek", "base": "https://api.deepseek.com/v1", "models_api": True},
    "openai":      {"label": "OpenAI 兼容", "base": "", "models_api": True},
    "glm":         {"label": "智谱 GLM", "base": "https://open.bigmodel.cn/api/paas/v4", "models_api": True},
    "qwen":        {"label": "通义千问（兼容模式）", "base": "https://dashscope.aliyuncs.com/compatible-mode/v1", "models_api": True},
    "siliconflow": {"label": "硅基流动", "base": "https://api.siliconflow.cn/v1", "models_api": True},
    "custom":      {"label": "自定义 OpenAI 兼容", "base": "", "models_api": True},
}
TASKS = ("chat", "extract", "verify", "ocr")


def get_provider_config() -> dict:
    """系统默认模型配置（.env）。保持 V2.1 兼容。"""
    provider = os.getenv("LLM_PROVIDER", "deepseek")
    defaults = {
        "deepseek": "https://api.deepseek.com/v1",
        "glm": "https://open.bigmodel.cn/api/paas/v4",
    }
    return {
        "provider": provider,
        "model": os.getenv("LLM_MODEL", "deepseek-chat"),
        "base_url": os.getenv("LLM_API_BASE", defaults.get(provider, "")),
        "api_key": os.getenv("LLM_API_KEY", ""),
        "configured": bool(os.getenv("LLM_API_KEY")),
    }


# ---- 密钥加密（HMAC-CTR 流加密 + HMAC-SHA256 认证）---------------------------

def _master_secret() -> bytes:
    """服务端主密钥：SECRET_KEY env 优先；否则生成 data/secret.key 持久化。"""
    env = os.getenv("SECRET_KEY")
    if env:
        return hashlib.sha256(env.encode()).digest()
    key_file = BASE_DIR / "data" / "secret.key"
    try:
        if key_file.exists():
            return key_file.read_bytes()[:32]
        key_file.parent.mkdir(exist_ok=True)
        key = secrets.token_bytes(32)
        key_file.write_bytes(key)
        return key
    except Exception:
        return hashlib.sha256(b"deepread-fallback").digest()


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def encrypt_secret(plain: str) -> str:
    """enc = salt(8) || ciphertext || tag(32)；密钥流 = HMAC_K(salt||counter)。"""
    k = _master_secret()
    salt = secrets.token_bytes(8)
    data = plain.encode("utf-8")
    stream = b""
    counter = 0
    while len(stream) < len(data):
        stream += _hmac(k, salt + counter.to_bytes(4, "big"))
        counter += 1
    ct = bytes(a ^ b for a, b in zip(data, stream[: len(data)]))
    tag = _hmac(k, salt + ct)
    return (salt + ct + tag).hex()


def decrypt_secret(enc_hex: str) -> str | None:
    try:
        blob = bytes.fromhex(enc_hex)
        salt, ct, tag = blob[:8], blob[8:-32], blob[-32:]
        if not hmac.compare_digest(_hmac(_master_secret(), salt + ct), tag):
            return None
        stream = b""
        counter = 0
        while len(stream) < len(ct):
            stream += _hmac(_master_secret(), salt + counter.to_bytes(4, "big"))
            counter += 1
        return bytes(a ^ b for a, b in zip(ct, stream[: len(ct)])).decode("utf-8")
    except Exception:
        return None


def mask_key(plain: str | None) -> str | None:
    """响应里只允许出现尾 4 位。"""
    if not plain:
        return None
    return "••••" + plain[-4:] if len(plain) >= 8 else "••••"


# ---- SSRF 防护 ---------------------------------------------------------------

def validate_base_url(url: str) -> str | None:
    """校验失败返回错误说明，合法返回 None。"""
    u = url.strip().rstrip("/")
    if not u:
        return "Base URL 不能为空"
    if not (u.startswith("http://") or u.startswith("https://")):
        return "Base URL 只允许 http/https 协议"
    if os.environ.get("ALLOW_PRIVATE_LLM_BASE") == "1":
        return None  # 本地开发/测试显式放行
    from urllib.parse import urlparse
    host = urlparse(u).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return f"无法解析主机: {host}"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast):
            return f"禁止私网/保留地址: {ip}（SSRF 防护）"
    return None


# ---- 用户配置存储 ------------------------------------------------------------

def _db():
    from app.db.connection import get_memory_conn
    conn = get_memory_conn()
    conn.execute("""CREATE TABLE IF NOT EXISTS llm_profiles (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        username    TEXT NOT NULL,
        name        TEXT NOT NULL,
        provider    TEXT NOT NULL DEFAULT 'openai',
        base_url    TEXT NOT NULL,
        model       TEXT NOT NULL,
        api_key_enc TEXT NOT NULL,
        params      TEXT,
        enabled     INTEGER NOT NULL DEFAULT 1,
        created_at  TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS llm_assignments (
        username   TEXT NOT NULL,
        task       TEXT NOT NULL,
        profile_id INTEGER,
        PRIMARY KEY (username, task))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS llm_usage (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        username   TEXT NOT NULL,
        profile_id INTEGER,
        task       TEXT,
        tokens     INTEGER NOT NULL DEFAULT 0,
        created_at TEXT)""")
    return conn


def list_profiles(username: str) -> list[dict]:
    conn = _db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM llm_profiles WHERE username = ? ORDER BY id",
            (username,)).fetchall()]
    finally:
        conn.close()
    out = []
    for r in rows:
        enc = r.pop("api_key_enc", None)
        r["api_key_masked"] = mask_key(decrypt_secret(enc) or "") if enc else None
        out.append(r)
    return out


def upsert_profile(username: str, data: dict, profile_id: int | None = None) -> dict:
    """创建/更新配置。返回 {ok, id?, error?}。Key 留空表示沿用旧值。"""
    provider = data.get("provider") or "openai"
    if provider not in PROVIDERS or provider == "system":
        return {"ok": False, "error": "未知服务商"}
    base = (data.get("base_url") or PROVIDERS[provider]["base"] or "").strip()
    if not base:
        return {"ok": False, "error": "该服务商需要填写 Base URL"}
    err = validate_base_url(base)
    if err:
        return {"ok": False, "error": err}
    model = (data.get("model") or "").strip()
    if not model:
        return {"ok": False, "error": "模型名称不能为空"}
    key = (data.get("api_key") or "").strip()
    conn = _db()
    try:
        if profile_id:
            row = conn.execute(
                "SELECT * FROM llm_profiles WHERE id = ? AND username = ?",
                (profile_id, username)).fetchone()
            if not row:
                return {"ok": False, "error": "配置不存在"}
            enc = (encrypt_secret(key) if key else row["api_key_enc"])
            conn.execute(
                "UPDATE llm_profiles SET name=?, provider=?, base_url=?, model=?,"
                " api_key_enc=?, params=?, enabled=? WHERE id=?",
                ((data.get("name") or row["name"]).strip(),
                 provider, base, model, enc,
                 json.dumps(data.get("params") or {}),
                 1 if data.get("enabled", True) else 0, profile_id))
            conn.commit()
            return {"ok": True, "id": profile_id}
        if not key:
            return {"ok": False, "error": "API Key 不能为空"}
        cur = conn.execute(
            "INSERT INTO llm_profiles (username, name, provider, base_url, model,"
            " api_key_enc, params, enabled, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (username, (data.get("name") or provider).strip(), provider, base,
             model, encrypt_secret(key), json.dumps(data.get("params") or {}),
             1, datetime.datetime.now().isoformat()))
        conn.commit()
        return {"ok": True, "id": int(cur.lastrowid)}
    finally:
        conn.close()


def delete_profile(username: str, profile_id: int) -> bool:
    conn = _db()
    try:
        cur = conn.execute("DELETE FROM llm_profiles WHERE id = ? AND username = ?",
                           (profile_id, username))
        conn.execute("UPDATE llm_assignments SET profile_id = NULL"
                     " WHERE profile_id = ?", (profile_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_assignment(username: str, task: str, profile_id: int | None) -> dict:
    """任务级模型分配（profile_id=None 表示用系统默认）。"""
    if task not in TASKS:
        return {"ok": False, "error": "未知任务类型"}
    conn = _db()
    try:
        if profile_id is not None:
            row = conn.execute(
                "SELECT 1 FROM llm_profiles WHERE id = ? AND username = ?",
                (profile_id, username)).fetchone()
            if not row:
                return {"ok": False, "error": "配置不存在"}
        conn.execute(
            "INSERT OR REPLACE INTO llm_assignments VALUES (?,?,?)",
            (username, task, profile_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def get_assignments(username: str) -> dict:
    conn = _db()
    try:
        rows = conn.execute("SELECT task, profile_id FROM llm_assignments"
                            " WHERE username = ?", (username,)).fetchall()
    finally:
        conn.close()
    return {r["task"]: r["profile_id"] for r in rows}


def resolve_config(username: str | None, task: str = "chat") -> dict:
    """解析某用户某任务的生效模型配置。

    返回 {source: 'user'|'system', profile_id?, base_url, model, api_key,
    provider, configured}。用户配置不存在/禁用/未分配时回落系统。
    """
    if username:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT p.* FROM llm_assignments a JOIN llm_profiles p ON p.id = a.profile_id"
                " WHERE a.username = ? AND a.task = ? AND p.enabled = 1",
                (username, task)).fetchone()
        finally:
            conn.close()
        if row:
            return {
                "source": "user", "profile_id": row["id"], "provider": row["provider"],
                "base_url": row["base_url"], "model": row["model"],
                "api_key": decrypt_secret(row["api_key_enc"]) or "",
                "configured": True,
            }
    syscfg = get_provider_config()
    return {"source": "system", "profile_id": None, **syscfg}


def user_has_own_key(username: str | None, task: str = "chat") -> bool:
    """额度判断：用户自带模型时不消耗系统额度。"""
    if not username:
        return False
    return resolve_config(username, task)["source"] == "user"


def record_usage(username: str, profile_id: int | None, task: str,
                 tokens: int) -> None:
    try:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO llm_usage (username, profile_id, task, tokens, created_at)"
                " VALUES (?,?,?,?,?)",
                (username or "", profile_id, task, tokens,
                 datetime.datetime.now().isoformat()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ---- 实际调用 ----------------------------------------------------------------

def chat(messages: list[dict], temperature: float = 0.2,
         username: str | None = None, task: str = "chat",
         web_search: bool = False) -> dict:
    """统一对话入口。返回 {content, tokens, source, model, web_search}。

    web_search=True 时按服务商能力附加联网检索参数：
    - 智谱 GLM：tools=[{type: web_search}]（服务端搜索，结果注入上下文）
    - 通义千问：enable_search=True（DashScope 兼容模式）
    其余服务商（DeepSeek/硅基流动/OpenAI 兼容等）不支持原生联网，返回
    web_search=False 由调用方如实提示，不假装搜过。
    未配置时抛 RuntimeError；HTTP 错误转可读信息但不回显 key。
    """
    cfg = resolve_config(username, task)
    if not cfg["configured"]:
        raise RuntimeError("未配置模型 API（系统与个人配置均无可用 Key）")
    payload = {"model": cfg["model"], "messages": messages,
               "temperature": temperature}
    web_applied = False
    if web_search:
        provider = cfg.get("provider")
        if provider == "glm":
            payload["tools"] = [{"type": "web_search",
                                 "web_search": {"enable": True, "search_result": True}}]
            web_applied = True
        elif provider == "qwen":
            payload["enable_search"] = True
            web_applied = True
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
            msg = (body.get("error") or {}).get("message") or body.get("message") or ""
        except Exception:
            msg = ""
        raise RuntimeError(f"模型服务返回 {exc.code}: {msg[:160] or exc.reason}") from None
    except Exception as exc:
        raise RuntimeError(f"模型连接失败: {str(exc)[:160]}") from None
    usage = data.get("usage") or {}
    tokens = int(usage.get("total_tokens", 0))
    record_usage(username, cfg.get("profile_id"), task, tokens)
    return {"content": data["choices"][0]["message"]["content"],
            "tokens": tokens, "source": cfg["source"],
            "model": cfg["model"], "profile_id": cfg.get("profile_id"),
            "web_search": web_applied}


def test_connection(cfg: dict) -> dict:
    """连接测试：发一条 1 token 请求。错误信息不回显 key。"""
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps({"model": cfg["model"],
                         "messages": [{"role": "user", "content": "ping"}],
                         "max_tokens": 1}).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg['api_key']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        model = ((data.get("model") or "") or cfg["model"])
        return {"ok": True, "model": model}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
            msg = (body.get("error") or {}).get("message") or body.get("message") or ""
        except Exception:
            msg = ""
        return {"ok": False, "error": f"服务返回 {exc.code}: {msg[:160] or exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": f"连接失败: {str(exc)[:160]}"}


def list_models(cfg: dict) -> dict:
    """拉模型列表（服务端支持 /models 时）。"""
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/models",
        headers={"Authorization": f"Bearer {cfg['api_key']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ids = [m.get("id") for m in data.get("data") or [] if m.get("id")]
        return {"ok": True, "models": ids[:50]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:120], "models": []}
