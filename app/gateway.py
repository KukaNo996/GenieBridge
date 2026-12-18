"""天猫精灵自定义技能 Webhook 网关：协议解析、幂等、路由、超时降级与调用日志。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select

from .config import Settings
from .db import get_runtime_settings, session_scope
from .llm import LLMError, chat_completion, sanitize_reply
from .models import CallLog, Provider, SessionMessage, SkillRoute, utcnow
from .security import decrypt_secret, redact

logger = logging.getLogger("gateway")

router = APIRouter()


# --------------------------------------------------------------------------- #
# 协议解析（请求协议说明 2.0）
# --------------------------------------------------------------------------- #
@dataclass
class ExtractedRequest:
    request_id: str
    session_id: str
    skill_id: str
    intent_name: str
    query: str
    user_open_id: str


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_str(value: object, limit: int = 200) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def extract_request(payload: dict) -> ExtractedRequest:
    request = _as_dict(payload.get("request"))
    session = _as_dict(payload.get("session"))
    context = _as_dict(payload.get("context"))
    system = _as_dict(context.get("System") or context.get("system"))
    application = _as_dict(system.get("application"))
    user = _as_dict(system.get("user"))
    intent = _as_dict(request.get("intent"))
    input_obj = _as_dict(request.get("input"))
    return ExtractedRequest(
        request_id=_as_str(request.get("requestId"), 120),
        session_id=_as_str(session.get("sessionId"), 160),
        skill_id=_as_str(application.get("skillId"), 120),
        intent_name=_as_str(intent.get("name"), 160),
        query=input_obj.get("value") if isinstance(input_obj.get("value"), str) else "",
        user_open_id=_as_str(user.get("userOpenId"), 160),
    )


def make_reply_response(reply: str, result_type: str = "RESULT", execute_code: str = "SUCCESS") -> dict:
    """天猫精灵响应协议 2.0 必需字段；始终 returnCode="0" 以避免平台兜底报错。"""
    return {
        "returnCode": "0",
        "returnErrorSolution": "",
        "returnMessage": "",
        "returnValue": {
            "reply": reply,
            "resultType": result_type,
            "executeCode": execute_code,
        },
    }


def pseudonymize(user_open_id: str) -> str:
    if not user_open_id:
        return ""
    digest = hashlib.sha256(user_open_id.encode("utf-8")).hexdigest()[:16]
    return f"tg_{digest}"


def _preview(text: str, enabled: bool, limit: int) -> str:
    if not enabled:
        return ""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    return cleaned[:limit]


# --------------------------------------------------------------------------- #
# 幂等缓存：平台 2 秒超时后会重试一次，同一 requestId 只调用一次模型
# --------------------------------------------------------------------------- #
class _IdemEntry:
    __slots__ = ("task", "expires_at")

    def __init__(self, task: asyncio.Task, expires_at: float) -> None:
        self.task = task
        self.expires_at = expires_at


class IdempotencyStore:
    def __init__(self, ttl_seconds: float = 600.0, max_entries: int = 2048) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._cache: "OrderedDict[str, _IdemEntry]" = OrderedDict()

    def _gc(self, now: float) -> None:
        expired = [
            key for key, entry in self._cache.items() if entry.task.done() and entry.expires_at <= now
        ]
        for key in expired:
            self._cache.pop(key, None)
        while len(self._cache) > self._max:
            key, entry = self._cache.popitem(last=False)
            if not entry.task.done():
                # 仍在执行的条目放回尾部，避免丢失幂等保护
                self._cache[key] = entry
                break

    async def run_once(self, key: str, factory) -> dict:
        now = time.monotonic()
        self._gc(now)
        entry = self._cache.get(key)
        if entry is not None:
            if not entry.task.done():
                return await asyncio.shield(entry.task)
            if entry.expires_at > now:
                return entry.task.result()
        task = asyncio.get_running_loop().create_task(factory())
        entry = _IdemEntry(task=task, expires_at=now + self._ttl)
        self._cache[key] = entry
        self._cache.move_to_end(key)
        result = await asyncio.shield(task)
        entry.expires_at = time.monotonic() + self._ttl
        return result


# --------------------------------------------------------------------------- #
# 数据库辅助
# --------------------------------------------------------------------------- #
def _persist_log(log_data: dict) -> None:
    try:
        with session_scope() as db:
            db.add(CallLog(**log_data))
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入调用日志失败: %s", redact(str(exc)))


def _load_history(session_id: str, max_turns: int) -> list[dict[str, str]]:
    if not session_id:
        return []
    with session_scope() as db:
        rows = db.scalars(
            select(SessionMessage)
            .where(SessionMessage.session_id == session_id)
            .order_by(SessionMessage.id.desc())
            .limit(max_turns * 2)
        ).all()
    history = [
        {"role": row.role, "content": row.content}
        for row in reversed(rows)
        if row.role in ("user", "assistant") and row.content
    ]
    return history


def _save_history(session_id: str, query: str, reply: str, max_turns: int) -> None:
    if not session_id:
        return
    now = utcnow()
    with session_scope() as db:
        db.add(SessionMessage(session_id=session_id, role="user", content=query[:1000], created_at=now))
        db.add(
            SessionMessage(session_id=session_id, role="assistant", content=reply[:1000], created_at=now)
        )
        # 每个会话只保留最近 N 轮，避免无限增长
        keep = max_turns * 2
        ids = db.scalars(
            select(SessionMessage.id)
            .where(SessionMessage.session_id == session_id)
            .order_by(SessionMessage.id.desc())
            .limit(keep)
        ).all()
        if ids:
            db.execute(
                delete(SessionMessage).where(
                    SessionMessage.session_id == session_id, SessionMessage.id < min(ids)
                )
            )


def _choose_provider(db, runtime: dict, skill_id: str) -> tuple[Provider | None, str]:
    if skill_id:
        route = db.scalar(
            select(SkillRoute).where(SkillRoute.skill_id == skill_id, SkillRoute.enabled.is_(True))
        )
        if route is not None and route.provider_id is not None:
            provider = db.get(Provider, route.provider_id)
            if provider is not None and provider.enabled:
                return provider, f"route:{route.id}"

    default_id = runtime.get("default_provider_id")
    if isinstance(default_id, int):
        provider = db.get(Provider, default_id)
        if provider is not None and provider.enabled:
            return provider, "default"
    return None, "none"


# --------------------------------------------------------------------------- #
# 核心处理
# --------------------------------------------------------------------------- #
async def process_webhook(settings: Settings, http_client: httpx.AsyncClient, payload: dict) -> dict:
    started = time.perf_counter()
    extracted = extract_request(payload)

    log_data: dict[str, object] = {
        "request_id": extracted.request_id,
        "skill_id": extracted.skill_id,
        "intent_name": extracted.intent_name,
        "query_preview": _preview(extracted.query, settings.log_query_text, 120),
        "provider_id": None,
        "provider_name": "",
        "model": "",
        "status": "error",
        "latency_ms": 0,
        "http_status": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "reply_preview": "",
        "error_code": "",
        "error_message": "",
    }

    def finalize(status: str, reply: str, result_type: str = "RESULT", **extra: object) -> dict:
        log_data.update(extra)
        log_data["status"] = status
        log_data["latency_ms"] = int((time.perf_counter() - started) * 1000)
        log_data["reply_preview"] = _preview(reply, settings.log_query_text, 120)
        _persist_log(log_data)
        return make_reply_response(reply, result_type=result_type)

    try:
        with session_scope() as db:
            runtime = get_runtime_settings(db)
            fallback_reply = str(runtime["fallback_reply"])
            max_chars = int(runtime["reply_max_chars"])
            max_turns = int(runtime["context_max_turns"])
            system_prompt = str(runtime["system_prompt"])

            if not extracted.query.strip():
                return finalize(
                    "nodata",
                    "我没听清，能再说一遍吗？",
                    result_type="ASK_INF",
                    error_code="EMPTY_QUERY",
                )

            provider, route_source = _choose_provider(db, runtime, extracted.skill_id)
            if provider is None:
                return finalize(
                    "fallback",
                    fallback_reply,
                    error_code="NO_PROVIDER",
                    error_message="未配置可用的大模型 API（默认模型未设置或已停用）",
                )

            api_key = decrypt_secret(provider.api_key_enc, settings.encryption_key_b64)
            provider_snapshot = {
                "id": provider.id,
                "name": provider.name,
                "base_url": provider.base_url,
                "model": provider.model,
                "temperature": provider.temperature,
                "top_p": provider.top_p,
                "max_tokens": provider.max_tokens,
                "timeout_ms": provider.timeout_ms,
            }

        log_data.update(
            provider_id=provider_snapshot["id"],
            provider_name=provider_snapshot["name"],
            model=provider_snapshot["model"],
        )
        history = _load_history(extracted.session_id, max_turns)
        query = extracted.query.strip()
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": query[:1000]})

        budget_ms = min(
            int(provider_snapshot["timeout_ms"] or settings.llm_timeout_ms),
            max(200, settings.hard_deadline_ms - 150),
        )
        timeout_s = budget_ms / 1000.0
        user_ref = pseudonymize(extracted.user_open_id) or None

        try:
            result = await chat_completion(
                http_client,
                base_url=str(provider_snapshot["base_url"]),
                api_key=api_key,
                model=str(provider_snapshot["model"]),
                messages=messages,
                temperature=provider_snapshot["temperature"],  # type: ignore[arg-type]
                top_p=provider_snapshot["top_p"],  # type: ignore[arg-type]
                max_tokens=provider_snapshot["max_tokens"],  # type: ignore[arg-type]
                timeout_s=timeout_s,
                user_ref=user_ref,
            )
        except LLMError as err:
            logger.warning(
                "大模型调用失败 request_id=%s provider=%s code=%s msg=%s",
                extracted.request_id,
                provider_snapshot["name"],
                err.code,
                redact(err.message, [api_key]),
            )
            return finalize(
                "fallback",
                fallback_reply,
                http_status=err.http_status,
                error_code=err.code,
                error_message=redact(err.message, [api_key]),
            )
        except asyncio.TimeoutError:
            return finalize(
                "fallback",
                fallback_reply,
                error_code="UPSTREAM_TIMEOUT",
                error_message="大模型调用超过时间预算",
            )

        reply = sanitize_reply(result.content, max_chars)
        if not reply:
            return finalize(
                "fallback",
                fallback_reply,
                error_code="EMPTY_REPLY",
                error_message="模型回复为空",
            )

        try:
            _save_history(extracted.session_id, query, reply, max_turns)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入会话上下文失败: %s", redact(str(exc)))

        return finalize(
            "success",
            reply,
            http_status=200,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            total_tokens=result.total_tokens,
            model=result.model or str(provider_snapshot["model"]),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("Webhook 处理异常 request_id=%s", extracted.request_id)
        return finalize(
            "error",
            settings.fallback_reply,
            error_code="INTERNAL_ERROR",
            error_message=redact(str(exc)),
        )


def _persist_bad_payload(settings: Settings) -> None:
    _persist_log(
        {
            "request_id": "",
            "skill_id": "",
            "intent_name": "",
            "query_preview": "",
            "provider_id": None,
            "provider_name": "",
            "model": "",
            "status": "error",
            "latency_ms": 0,
            "http_status": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "reply_preview": "",
            "error_code": "BAD_PAYLOAD",
            "error_message": "请求体不是合法的 JSON 对象",
        }
    )


@router.post("/skill/webhook")
async def aligenie_webhook(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings

    if settings.webhook_shared_secret:
        provided = request.headers.get(settings.webhook_shared_secret_header, "")
        if not hmac.compare_digest(provided, settings.webhook_shared_secret):
            return JSONResponse(status_code=401, content={"error": "unauthorized"})

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        _persist_bad_payload(settings)
        return JSONResponse(make_reply_response(settings.fallback_reply))

    if not isinstance(payload, dict):
        _persist_bad_payload(settings)
        return JSONResponse(make_reply_response(settings.fallback_reply))

    extracted = extract_request(payload)
    idem_key = extracted.request_id or f"anon-{uuid4().hex}"
    idem: IdempotencyStore = request.app.state.idempotency
    http_client: httpx.AsyncClient = request.app.state.http

    try:
        response = await asyncio.wait_for(
            idem.run_once(
                idem_key,
                lambda: process_webhook(settings, http_client, payload),
            ),
            timeout=settings.hard_deadline_ms / 1000.0,
        )
    except asyncio.TimeoutError:
        logger.warning("网关硬截止时间触发 request_id=%s", idem_key)
        _persist_log(
            {
                "request_id": extracted.request_id,
                "skill_id": extracted.skill_id,
                "intent_name": extracted.intent_name,
                "query_preview": _preview(extracted.query, settings.log_query_text, 120),
                "provider_id": None,
                "provider_name": "",
                "model": "",
                "status": "fallback",
                "latency_ms": settings.hard_deadline_ms,
                "http_status": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "reply_preview": "",
                "error_code": "GATEWAY_DEADLINE_EXCEEDED",
                "error_message": "网关处理超过硬截止时间，返回降级话术",
            }
        )
        response = make_reply_response(settings.fallback_reply)

    return JSONResponse(content=response, headers={"Cache-Control": "no-store"})
