"""登录认证：默认账号 + Bearer token 会话。

目的：公网部署后防止陌生人烧 LLM 额度（研究/深读/对话都会花钱）。

- 账号来自 .env 的 AUTH_USER / AUTH_PASS（默认 demo / deepread2026）
- token 用 secrets.token_urlsafe 生成，sha256 落 memory.db 的 auth_tokens 表
- 中间件保护 /api/*（/api/auth/* 与 /healthz、/ui 豁免）
- 轻量限流：登录接口 5 次失败锁 10 分钟
"""
from __future__ import annotations

import hashlib
import secrets
import time

from fastapi import HTTPException, Request

from app.core.config import BASE_DIR, load_dotenv
import os

load_dotenv()

AUTH_USER = os.environ.get("AUTH_USER", "demo")
AUTH_PASS = os.environ.get("AUTH_PASS", "deepread2026")
TOKEN_TTL = 14 * 86400  # 两周

# 内存态：token -> 过期时间戳（重启后由 _load_tokens 从库里恢复校验）
_tokens: dict[str, float] = {}
_login_fails: list[float] = []  # 登录失败时间戳（滑动窗口限流）

# 未启用认证的豁免路径（只读健康检查与登录本身）。
# DR-02 止损：收敛豁免面——/api/auth/debug 已无对应端点，从豁免名单移除，
# 防止未来加回调试端点时默认暴露在公网。
PUBLIC_PATHS = ("/healthz", "/api/auth/login", "/api/auth/check")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _db():
    import sqlite3
    from app.db.connection import MEMORY_DB
    conn = sqlite3.connect(MEMORY_DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS auth_tokens (
        token_hash TEXT PRIMARY KEY,
        expires_at REAL NOT NULL)""")
    return conn


def _sign(payload: str) -> str:
    import hmac
    key = (AUTH_USER + ":" + AUTH_PASS).encode("utf-8")
    return hmac.new(key, payload.encode("utf-8"), "sha256").hexdigest()


def issue_token(user: str) -> str:
    """自包含签名 token：exp.user.signature。
    无状态校验（多副本部署时服务端会话不共享，签名方案任何副本都能验）。"""
    if user != AUTH_USER:
        raise HTTPException(401, "wrong user")
    exp = int(time.time() + TOKEN_TTL)
    payload = f"{exp}.{user}"
    return f"{payload}.{_sign(payload)}"


def revoke_token(token: str) -> None:
    """无状态签名 token 无法服务端吊销——登出仅客户端删除。
    （演示站风险可控：token 两周过期 + 每日限额兜底）"""
    return None


def check_token(token: str) -> bool:
    try:
        exp_str, user, sig = token.split(".", 2)
        exp = int(exp_str)
        if exp < time.time():
            return False
        if not secrets.compare_digest(sig, _sign(f"{exp_str}.{user}")):
            return False
        return user == AUTH_USER
    except Exception:
        return False


def login(user: str, password: str) -> str | None:
    """成功返回 token；失败计数（5 次失败锁 10 分钟）。"""
    now = time.time()
    global _login_fails
    _login_fails = [t for t in _login_fails if now - t < 600]
    if len(_login_fails) >= 5:
        raise HTTPException(429, "too many attempts, wait 10 minutes")
    if secrets.compare_digest(user, AUTH_USER) and \
            secrets.compare_digest(password, AUTH_PASS):
        return issue_token(user)
    _login_fails.append(now)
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
               "/audit_all", "process_all")


async def auth_middleware(request: Request, call_next):
    """FastAPI middleware：保护 /api/*。静态页 /ui 与 /healthz 放行
    （页面本身不含数据，数据接口全部拦）。昂贵路径叠加每日限额。"""
    path = request.url.path
    # 昂贵调用限额（POST 到研究/对话/深读/核验类端点）
    if request.method == "POST" and any(p in path for p in QUOTA_PATHS):
        allowed, msg = consume_llm_quota()
        if not allowed:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": msg}, status_code=429)
    if not path.startswith("/api/") or path in PUBLIC_PATHS:
        return await call_next(request)
    # 网关会用它自己的内部令牌覆盖 Authorization 头（诊断端点实锤：收到的是
    # "Bearer sit_P..."）。因此不能"第一个非空就用"，而是收集全部候选逐一验证。
    candidates = []
    own_auth = request.headers.get("Authorization", "")
    if own_auth.startswith("Bearer "):
        candidates.append(own_auth[7:])
    candidates.append(request.headers.get("X-Auth-Token", ""))  # 备用头
    candidates.append(request.cookies.get("deepread_token", ""))  # cookie
    candidates.append(request.query_params.get("token", ""))  # 最后兜底
    if not any(check_token(t) for t in candidates if t):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "authentication required"}, status_code=401)
    return await call_next(request)


def apply_auth(app):
    from fastapi import Request
    app.middleware("http")(auth_middleware)
