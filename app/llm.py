"""模型接入层（OpenAI 兼容协议，供抽取/审计/对话管道使用）。

.env 或环境变量配置；未配置 key 时服务照常运行，调用方自行降级。
"""
from __future__ import annotations

import json
import urllib.request

from app.core.config import load_dotenv

load_dotenv()

import os  # noqa: E402  （load_dotenv 之后再读环境变量）


def get_provider_config() -> dict:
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


def chat(messages: list[dict], temperature: float = 0.2) -> dict:
    """统一对话入口，返回 {content, tokens}。未配置 key 时抛 RuntimeError。"""
    cfg = get_provider_config()
    if not cfg["configured"]:
        raise RuntimeError("LLM_API_KEY 未配置")
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps({
            "model": cfg["model"],
            "messages": messages,
            "temperature": temperature,
        }).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    usage = data.get("usage") or {}
    return {
        "content": data["choices"][0]["message"]["content"],
        "tokens": int(usage.get("total_tokens", 0)),
    }
