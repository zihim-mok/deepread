"""用户认证（V2.2 阶段1 重构）：真实用户表 + 可吊销服务端会话。

升级点（相对 V2.1 的 HMAC 自包含 token）：
- users 表：多账号（admin/user/demo 三角色），scrypt加盐哈希，永不明文落库
- auth_sessions 表：token sha256 落库，支持服务端吊销（退出登录真正失效）
- 限流按 账号+来源IP 组合，一个用户被锁不影响其他人
- 兼容公网网关覆盖 Authorization 头的环境：候选头逐一验证
- Cookie 属性按部署环境设置（HTTPS 下 Secure）

演示账号不硬编码生产凭据：demo/deepread2026 仅为公开演示入口，
生产环境通过 ADMIN_USER/ADMIN_PASS 环境变量启用管理员。
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time

from fastapi import HTTPException, Request

from app.core.config import load_dotenv

load_dotenv()

TOKEN_TTL = 14 * 86400  # 两周
DEMO_USER = os.environ.get("AUTH_USER", "demo")
DEMO_PASS = os.environ.get("AUTH_PASS", "deepread2026")
ADMIN_USER = os.environ.get("ADMIN_USER", "")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
ALLOW_REGISTER = os.environ.get("ALLOW_REGISTER", "1") == "1"  # 默认开放注册

# (user, ip) -> [失败时间戳]
_login_fails: dict[tuple[str, str], list[float]] = {}
_FAIL_LIMIT, _FAIL_WINDOW = 5, 600


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_password(password: str) -> str:
    """scrypt（OpenSSL 提供的成熟 KDF，stdlib）：scrypt$salt_b64$hash_b64。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, hash_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                            n=2**14, r=8, p=1, dklen=32)
        return secrets.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def _mem_db() -> sqlite3.Connection:
    from app.db.connection import MEMORY_DB
    conn = sqlite3.connect(MEMORY_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS users (
        username  TEXT PRIMARY KEY,
        pass_hash TEXT NOT NULL,
        role      TEXT NOT NULL DEFAULT 'user',   -- admin / user / demo
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS auth_sessions (
        token_hash TEXT PRIMARY KEY,
        username   TEXT NOT NULL,
        expires_at REAL NOT NULL,
        revoked    INTEGER NOT NULL DEFAULT 0,
        created_at TEXT)""")
    return conn


def seed_users() -> None:
    """启动时幂等建种子账号：demo（演示）+ ADMIN_USER（可选）。"""
    conn = _mem_db()
    try:
        if not conn.execute("SELECT 1 FROM users WHERE username = ?",
                            (DEMO_USER,)).fetchone():
            conn.execute(
                "INSERT INTO users VALUES (?,?,?,1,?)",
                (DEMO_USER, _hash_password(DEMO_PASS), "demo",
                 time.strftime("%Y-%m-%d %H:%M:%S")))
        if ADMIN_USER and ADMIN_PASS and not conn.execute(
                "SELECT 1 FROM users WHERE username = ?", (ADMIN_USER,)).fetchone():
            conn.execute(
                "INSERT INTO users VALUES (?,?,?,1,?)",
                (ADMIN_USER, _hash_password(ADMIN_PASS), "admin",
                 time.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    finally:
        conn.close()


def register_user(username: str, password: str, role: str = "user") -> str | None:
    """开放注册（ALLOW_REGISTER=0 可关）。返回错误信息或 None。"""
    if not ALLOW_REGISTER:
        return "当前未开放注册"
    username = (username or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff-]{2,32}", username):
        return "用户名限 2-32 位：字母/数字/中文/下划线/连字符"
    if len(password) < 6 or len(password) > 72:
        return "密码长度需在 6-72 位之间"
    conn = _mem_db()
    try:
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            return "用户名已存在"
        conn.execute("INSERT INTO users VALUES (?,?,?,1,?)",
                     (username, _hash_password(password), role,
                      time.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
        return None
    finally:
        conn.close()


def get_user(username: str) -> dict | None:
    conn = _mem_db()
    try:
        r = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def issue_token(username: str) -> str:
    """服务端会话 token：随机 32 字节，sha256 落 auth_sessions，可吊销。"""
    token = secrets.token_urlsafe(32)
    conn = _mem_db()
    try:
        conn.execute(
            "INSERT INTO auth_sessions VALUES (?,?,?,0,?)",
            (_sha(token), username, time.time() + TOKEN_TTL,
             time.strftime("%Y-%m-%d %H:%M:%S")))
        # 顺带清理过期会话
        conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (time.time(),))
        conn.commit()
    finally:
        conn.close()
    return token


def revoke_token(token: str) -> None:
    """退出登录：服务端会话立即失效（V2.1 空操作问题的修复）。"""
    if not token:
        return
    conn = _mem_db()
    try:
        conn.execute("UPDATE auth_sessions SET revoked = 1 WHERE token_hash = ?",
                     (_sha(token),))
        conn.commit()
    finally:
        conn.close()


def check_token(token: str) -> str | None:
    """有效返回 username，无效返回 None。"""
    if not token:
        return None
    conn = _mem_db()
    try:
        r = conn.execute(
            "SELECT s.username, s.expires_at, s.revoked, u.is_active"
            " FROM auth_sessions s JOIN users u ON u.username = s.username"
            " WHERE s.token_hash = ?", (_sha(token),)).fetchone()
        if not r or r["revoked"] or r["expires_at"] < time.time() or not r["is_active"]:
            return None
        return r["username"]
    finally:
        conn.close()


def token_role(token: str) -> str | None:
    """当前 token 所属角色（demo 受限账号的展示/接口判断用）。"""
    username = check_token(token)
    if not username:
        return None
    u = get_user(username)
    return u["role"] if u else None


def _client_ip(request: Request) -> str:
    # 公网网关会带 X-Forwarded-For；直连时取 host
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd
            else (request.client.host if request.client else "?"))


def login(username: str, password: str, ip: str = "?") -> str | None:
    """成功返回 token；失败按 账号+IP 组合计数（5 次失败锁 10 分钟，只锁该组合）。"""
    key = (username, ip)
    now = time.time()
    fails = [t for t in _login_fails.get(key, []) if now - t < _FAIL_WINDOW]
    _login_fails[key] = fails
    if len(fails) >= _FAIL_LIMIT:
        raise HTTPException(429, "该账号尝试次数过多，请 10 分钟后再试")
    user = get_user(username)
    if user and user["is_active"] and _verify_password(password, user["pass_hash"]):
        _login_fails.pop(key, None)
        return issue_token(username)
    fails.append(now)
    return None


# ---- 演示站用量限额（demo-deploy 防护四件套之一） ----
def consume_llm_quota() -> tuple[bool, str]:
    """昂贵调用（研究/深读/对话/核验）每日全局限额。超额返回 (False, 提示)。"""
    try:
        from app.core import usage_guard
        allowed, msg = usage_guard.consume_quota()
        return allowed, msg
    except Exception:
        return True, ""  # guard 缺失时不阻塞(本地开发模式)


QUOTA_PATHS = ("/api/research", "/api/chat", "/process", "/verify_promises",
               "/audit_all", "process_all", "/api/collect", "/batch_download")

# 昂贵路径 → llm 任务类型（BYOK 用户用自己的 key 不耗系统额度）
_QUOTA_TASK = {
    "/api/chat": "chat", "/process": "extract", "/verify_promises": "verify",
    "/api/research": "extract", "/api/collect": "extract",
    "/audit_all": "extract", "process_all": "extract",
    "/batch_download": "extract",
}


def _quota_task_for(path: str) -> str | None:
    for p, task in _QUOTA_TASK.items():
        if p in path:
            return task
    return None

# 认证豁免（页面门禁由路由层负责；这里只管 /api/*）
PUBLIC_API_PATHS = ("/api/auth/login", "/api/auth/register", "/api/auth/check")


def cookie_secure(request: Request) -> bool:
    """HTTPS 部署（含网关转发）下 Cookie 才加 Secure。"""
    proto = request.headers.get("X-Forwarded-Proto", "")
    return request.url.scheme == "https" or proto == "https"


def extract_token(request: Request) -> str | None:
    """从候选位置收集 token。

    优先级：Cookie > Authorization > X-Auth-Token。
    Cookie 优先是公网网关兼容的关键——部分网关会给所有上游请求注入/改写
    自己的 Authorization 头（如 sit_* 会话），若 Bearer 优先则真实 token
    永远被覆盖；浏览器登录后 Cookie（deepread_token）不会被网关动。
    """
    candidates = []
    own_cookie = request.cookies.get("deepread_token", "")
    if own_cookie:
        candidates.append(own_cookie)
    own = request.headers.get("Authorization", "")
    if own.startswith("Bearer "):
        candidates.append(own[7:])
    candidates.append(request.headers.get("X-Auth-Token", ""))
    for t in candidates:
        if t:
            return t
    return None


async def auth_middleware(request: Request, call_next):
    """FastAPI middleware：保护 /api/*。

    顺序修正（V2.2）：先认证、再额度——未登录请求不再消耗额度计数。
    页面（/ /ui /index.html /reader.html）由路由层做登录门禁。
    """
    path = request.url.path
    if not path.startswith("/api/") or path in PUBLIC_API_PATHS:
        return await call_next(request)
    token = extract_token(request)
    username = check_token(token or "")
    if not username:
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "authentication required"}, status_code=401)
    # 认证通过后才做昂贵调用限额；用户自带模型时不消耗系统额度
    if request.method == "POST":
        task = _quota_task_for(path)
        if task:
            try:
                from app.llm import user_has_own_key
                own = user_has_own_key(username, task)
            except Exception:
                own = False
            if not own:
                allowed, msg = consume_llm_quota()
                if not allowed:
                    from fastapi.responses import JSONResponse
                    return JSONResponse({"detail": msg}, status_code=429)
    request.state.username = username
    return await call_next(request)


def apply_auth(app):
    app.middleware("http")(auth_middleware)
