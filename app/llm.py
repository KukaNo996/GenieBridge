"""OpenAI 兼容 Chat Completions 客户端（httpx 异步）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from .security import redact


class LLMError(Exception):
    def __init__(self, code: str, message: str, http_status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass
class LLMResult:
    content: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


def endpoint_for(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _extract_content(data: dict) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    # 少数兼容实现直接返回 text 字段
    if isinstance(first.get("text"), str):
        return first["text"]
    return ""


def _extract_error_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("code") or err.get("type")
            if msg:
                return str(msg)
        if isinstance(err, str):
            return err
        if isinstance(data.get("message"), str):
            return data["message"]
    return response.text[:300]


async def chat_completion(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = None,
    timeout_s: float = 1.5,
    user_ref: str | None = None,
) -> LLMResult:
    payload: dict[str, object] = {"model": model, "messages": messages, "stream": False}
    if temperature is not None:
        payload["temperature"] = temperature
    # top_p：部分 OpenAI 兼容网关（如部分 DeepSeek 接入）将 top_p 视为必填，
    # 未配置时发送协议默认值 1.0，避免 400 "top_p is invalid or missing"。
    payload["top_p"] = 1.0 if top_p is None else top_p
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if user_ref:
        # 仅传递假名化标识，不把天猫精灵用户 ID 原样发给第三方模型
        payload["user"] = user_ref

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    url = endpoint_for(base_url)

    try:
        response = await client.post(
            url, json=payload, headers=headers, timeout=httpx.Timeout(timeout_s)
        )
    except httpx.TimeoutException as exc:
        raise LLMError("UPSTREAM_TIMEOUT", "大模型接口响应超时") from exc
    except httpx.HTTPError as exc:
        raise LLMError(
            "UPSTREAM_CONNECT_ERROR", redact(f"连接大模型接口失败: {type(exc).__name__}", [api_key])
        ) from exc

    if response.status_code >= 400:
        detail = redact(_extract_error_message(response), [api_key])
        raise LLMError(
            f"UPSTREAM_HTTP_{response.status_code}",
            f"大模型接口返回 {response.status_code}: {detail}",
            response.status_code,
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise LLMError("UPSTREAM_BAD_RESPONSE", "大模型接口返回了非 JSON 内容", response.status_code) from exc
    if not isinstance(data, dict):
        raise LLMError("UPSTREAM_BAD_RESPONSE", "大模型接口响应结构异常", response.status_code)

    content = _extract_content(data)
    if not content or not content.strip():
        raise LLMError("UPSTREAM_EMPTY_REPLY", "大模型接口返回了空回复", response.status_code)

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    prompt_tokens = _as_int(usage.get("prompt_tokens")) or _as_int(usage.get("input_tokens"))
    completion_tokens = _as_int(usage.get("completion_tokens")) or _as_int(
        usage.get("output_tokens")
    )
    total_tokens = _as_int(usage.get("total_tokens"))
    if total_tokens is None and (prompt_tokens is not None or completion_tokens is not None):
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    used_model = data.get("model") if isinstance(data.get("model"), str) else model
    return LLMResult(
        content=content,
        model=used_model or model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


_MD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"```.*?```", re.S), " "),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), ""),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"^\s{0,3}(#{1,6}\s+|[-*+]\s+|\d+[.)、]\s*)", re.M), ""),
    (re.compile(r"[*_`~|>#]+"), ""),
]


def sanitize_reply(text: str, max_chars: int) -> str:
    """清理 Markdown 与换行，截断到适合 TTS 播报的字数上限。"""
    out = str(text or "").replace("\r", "\n")
    for pattern, repl in _MD_PATTERNS:
        out = pattern.sub(repl, out)
    out = re.sub(r"\s+", " ", out).strip()
    out = out.strip(" \"'“”‘’")
    if not out:
        return ""
    if len(out) > max_chars:
        cut = out[: max_chars - 1]
        matches = list(re.finditer(r"[。！？!?；;，,]", cut))
        if matches and matches[-1].end() >= max_chars * 0.6:
            cut = cut[: matches[-1].end()]
        cut = cut.rstrip("，,、；;：: ")
        if cut and cut[-1] not in "。！？!?":
            cut += "。"
        out = cut
        if len(out) > max_chars:
            out = out[: max_chars - 1] + "。"
    return out
