"""管理后台 REST API：登录、模型 API 配置、路由与提示词、日志与统计。"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque
from datetime import timedelta
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from .config import Settings
from .db import get_runtime_settings, session_scope, write_setting
from .llm import LLMError, chat_completion
from .models import CallLog, Provider, SkillRoute, utcnow
from .security import (
    cookie_name,
    create_session_token,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
    redact,
    secret_last4,
    verify_session_token,
)

router = APIRouter(prefix="/admin/api")

_login_failures: dict[str, deque[float]] = defaultdict(deque)
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_FAILURES = 8


# --------------------------------------------------------------------------- #
# 依赖与工具
# --------------------------------------------------------------------------- #
def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def require_admin(request: Request) -> dict:
    settings = request.app.state.settings
    token = request.cookies.get(cookie_name())
    payload = verify_session_token(token, settings.session_secret)
    if not payload or payload.get("u") != settings.admin_username:
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    return payload


def require_csrf(request: Request, admin: dict = Depends(require_admin)) -> dict:
    # 自定义请求头 + SameSite Cookie 双保险：跨站表单无法携带该请求头
    if request.headers.get("X-Requested-With") != "fetch":
        raise HTTPException(status_code=403, detail="缺少防跨站请求头")
    return admin


def _iso(value) -> str:
    if value is None:
        return ""
    return value.isoformat(timespec="seconds") + "Z"


def _cookie_secure(request: Request, settings: Settings) -> bool:
    if settings.cookie_secure == "true":
        return True
    if settings.cookie_secure == "false":
        return False
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _normalize_base_url(value: str) -> str:
    url = value.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("接口地址必须是 http:// 或 https:// 开头的完整 URL")
    if parts.username or parts.password:
        raise ValueError("接口地址中不允许包含用户名或密码")
    return url.rstrip("/")


def _provider_out(p: Provider) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "base_url": p.base_url,
        "model": p.model,
        "api_key_masked": mask_secret(p.api_key_last4),
        "api_key_set": bool(p.api_key_enc),
        "temperature": p.temperature,
        "top_p": p.top_p,
        "max_tokens": p.max_tokens,
        "timeout_ms": p.timeout_ms,
        "enabled": bool(p.enabled),
        "notes": p.notes or "",
        "created_at": _iso(p.created_at),
        "updated_at": _iso(p.updated_at),
    }


def _route_out(db, route: SkillRoute) -> dict:
    provider = db.get(Provider, route.provider_id) if route.provider_id else None
    return {
        "id": route.id,
        "skill_id": route.skill_id,
        "provider_id": route.provider_id,
        "provider_name": provider.name if provider else "",
        "provider_enabled": bool(provider.enabled) if provider else False,
        "enabled": bool(route.enabled),
        "created_at": _iso(route.created_at),
    }


def _log_out(row: CallLog) -> dict:
    return {
        "id": row.id,
        "ts": _iso(row.ts),
        "request_id": row.request_id,
        "skill_id": row.skill_id,
        "intent_name": row.intent_name,
        "query_preview": row.query_preview,
        "provider_id": row.provider_id,
        "provider_name": row.provider_name,
        "model": row.model,
        "status": row.status,
        "latency_ms": row.latency_ms,
        "http_status": row.http_status,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "total_tokens": row.total_tokens,
        "reply_preview": row.reply_preview,
        "error_code": row.error_code,
        "error_message": row.error_message,
    }


# --------------------------------------------------------------------------- #
# Pydantic 模型
# --------------------------------------------------------------------------- #
class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)


class ProviderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    base_url: str = Field(min_length=8, max_length=400)
    api_key: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=120)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_tokens: int | None = Field(default=None, ge=1, le=8192)
    timeout_ms: int | None = Field(default=None, ge=200, le=1800)
    enabled: bool = True
    notes: str | None = Field(default=None, max_length=200)

    @field_validator("name", "model", "api_key")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return _normalize_base_url(value)

    @field_validator("notes")
    @classmethod
    def _strip_notes(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class ProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    base_url: str | None = Field(default=None, min_length=8, max_length=400)
    api_key: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, min_length=1, max_length=120)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_tokens: int | None = Field(default=None, ge=1, le=8192)
    timeout_ms: int | None = Field(default=None, ge=200, le=1800)
    enabled: bool | None = None
    notes: str | None = Field(default=None, max_length=200)

    @field_validator("name", "model")
    @classmethod
    def _strip_optional_required(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value

    @field_validator("api_key")
    @classmethod
    def _strip_optional_key(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) else value

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_base_url(value)

    @field_validator("notes")
    @classmethod
    def _strip_notes(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class SettingsIn(BaseModel):
    default_provider_id: int | None = None
    system_prompt: str = Field(min_length=1, max_length=4000)
    reply_max_chars: int = Field(ge=20, le=100)
    context_max_turns: int = Field(ge=1, le=10)
    fallback_reply: str = Field(min_length=1, max_length=100)

    @field_validator("system_prompt", "fallback_reply")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class RouteCreate(BaseModel):
    skill_id: str = Field(min_length=1, max_length=64)
    provider_id: int
    enabled: bool = True

    @field_validator("skill_id")
    @classmethod
    def _check_skill(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("技能 ID 不能为空")
        if any(ch.isspace() for ch in value):
            raise ValueError("技能 ID 不能包含空白字符")
        return value


class RouteUpdate(BaseModel):
    provider_id: int | None = None
    enabled: bool | None = None


# --------------------------------------------------------------------------- #
# 登录 / 会话
# --------------------------------------------------------------------------- #
@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response) -> dict:
    settings: Settings = request.app.state.settings
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    attempts = _login_failures[client_ip]
    while attempts and attempts[0] < now - _LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    if len(attempts) >= _LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="登录失败次数过多，请 5 分钟后再试")

    ok_user = hmac.compare_digest(body.username.encode("utf-8"), settings.admin_username.encode("utf-8"))
    ok_pass = hmac.compare_digest(body.password.encode("utf-8"), settings.admin_password.encode("utf-8"))
    if not (ok_user and ok_pass):
        attempts.append(now)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    attempts.clear()
    ttl_seconds = settings.session_ttl_hours * 3600
    token = create_session_token(settings.admin_username, settings.session_secret, ttl_seconds)
    response.set_cookie(
        cookie_name(),
        token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request, settings),
        path="/",
    )
    return {"username": settings.admin_username, "expires_in": ttl_seconds}


@router.post("/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(cookie_name(), path="/", httponly=True, samesite="lax")
    return {"ok": True}


@router.get("/me")
def me(request: Request, admin: dict = Depends(require_admin)) -> dict:
    settings: Settings = request.app.state.settings
    return {"username": admin.get("u"), "env": settings.env}


# --------------------------------------------------------------------------- #
# 模型 API 管理
# --------------------------------------------------------------------------- #
@router.get("/providers")
def list_providers(_: dict = Depends(require_admin)) -> dict:
    with session_scope() as db:
        rows = db.scalars(select(Provider).order_by(Provider.id.asc())).all()
        return {"items": [_provider_out(p) for p in rows]}


@router.post("/providers", status_code=201)
def create_provider(
    body: ProviderCreate, request: Request, _: dict = Depends(require_csrf)
) -> dict:
    settings: Settings = request.app.state.settings
    with session_scope() as db:
        if db.scalar(select(Provider.id).where(Provider.name == body.name)):
            raise HTTPException(status_code=409, detail="已存在同名模型 API，请更换名称")
        provider = Provider(
            name=body.name,
            base_url=body.base_url,
            api_key_enc=encrypt_secret(body.api_key, settings.encryption_key_b64),
            api_key_last4=secret_last4(body.api_key),
            model=body.model,
            temperature=body.temperature,
            top_p=body.top_p,
            max_tokens=body.max_tokens,
            timeout_ms=body.timeout_ms,
            enabled=body.enabled,
            notes=body.notes,
        )
        db.add(provider)
        db.flush()
        return _provider_out(provider)


@router.put("/providers/{provider_id}")
def update_provider(
    provider_id: int, body: ProviderUpdate, request: Request, _: dict = Depends(require_csrf)
) -> dict:
    settings: Settings = request.app.state.settings
    data = body.model_dump(exclude_unset=True)
    with session_scope() as db:
        provider = db.get(Provider, provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="模型 API 不存在")

        if "name" in data and data["name"] is not None:
            duplicate = db.scalar(
                select(Provider.id).where(Provider.name == data["name"], Provider.id != provider_id)
            )
            if duplicate:
                raise HTTPException(status_code=409, detail="已存在同名模型 API，请更换名称")
            provider.name = data["name"]

        if "base_url" in data and data["base_url"] is not None:
            provider.base_url = data["base_url"]
        if "model" in data and data["model"] is not None:
            provider.model = data["model"]
        if "enabled" in data and data["enabled"] is not None:
            provider.enabled = bool(data["enabled"])
        if "notes" in data:
            provider.notes = data["notes"]

        # 数值字段：显式传 null 表示清空（使用全局默认），未传表示不变
        for field in ("temperature", "top_p", "max_tokens", "timeout_ms"):
            if field in data:
                setattr(provider, field, data[field])

        api_key = data.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            key = api_key.strip()
            provider.api_key_enc = encrypt_secret(key, settings.encryption_key_b64)
            provider.api_key_last4 = secret_last4(key)

        db.flush()
        return _provider_out(provider)


@router.delete("/providers/{provider_id}")
def delete_provider(provider_id: int, _: dict = Depends(require_csrf)) -> dict:
    with session_scope() as db:
        provider = db.get(Provider, provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="模型 API 不存在")
        for route in db.scalars(select(SkillRoute).where(SkillRoute.provider_id == provider_id)):
            route.provider_id = None
            route.enabled = False
        runtime = get_runtime_settings(db)
        if runtime.get("default_provider_id") == provider_id:
            write_setting(db, "default_provider_id", None)
        db.delete(provider)
        return {"ok": True}


@router.post("/providers/{provider_id}/test")
async def test_provider(
    provider_id: int, request: Request, _: dict = Depends(require_csrf)
) -> dict:
    """后台诊断用连通性测试：放宽到 12 秒超时，仅发送一条极短消息。"""
    settings: Settings = request.app.state.settings
    with session_scope() as db:
        provider = db.get(Provider, provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="模型 API 不存在")
        snapshot = {
            "id": provider.id,
            "name": provider.name,
            "base_url": provider.base_url,
            "model": provider.model,
            "api_key_enc": provider.api_key_enc,
            "temperature": provider.temperature,
            "max_tokens": provider.max_tokens,
        }
    try:
        api_key = decrypt_secret(snapshot["api_key_enc"], settings.encryption_key_b64)
    except Exception:  # noqa: BLE001
        raise HTTPException(
            status_code=500, detail="密钥解密失败：APP_ENCRYPTION_KEY 可能与写入时不一致"
        ) from None

    started = time.perf_counter()
    client = request.app.state.http
    try:
        result = await chat_completion(
            client,
            base_url=snapshot["base_url"],
            api_key=api_key,
            model=snapshot["model"],
            messages=[{"role": "user", "content": "请只回复：pong"}],
            temperature=0 if snapshot["temperature"] is None else snapshot["temperature"],
            max_tokens=16,
            timeout_s=12.0,
        )
        return {
            "ok": True,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "model": result.model,
            "reply": redact(result.content, [api_key], 60),
            "total_tokens": result.total_tokens,
        }
    except LLMError as err:
        return {
            "ok": False,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "error_code": err.code,
            "error_message": redact(err.message, [api_key], 200),
        }


# --------------------------------------------------------------------------- #
# 全局设置：默认模型、系统提示词、字数、多轮轮数、降级话术
# --------------------------------------------------------------------------- #
def _settings_out(settings: Settings) -> dict:
    with session_scope() as db:
        runtime = get_runtime_settings(db)
    return {
        **runtime,
        "llm_timeout_ms": settings.llm_timeout_ms,
        "hard_deadline_ms": settings.hard_deadline_ms,
        "call_log_retention_days": settings.call_log_retention_days,
        "context_ttl_minutes": settings.context_ttl_minutes,
        "log_query_text": settings.log_query_text,
        "webhook_shared_secret_enabled": bool(settings.webhook_shared_secret),
        "webhook_shared_secret_header": settings.webhook_shared_secret_header,
    }


@router.get("/settings")
def get_settings_api(request: Request, _: dict = Depends(require_admin)) -> dict:
    settings: Settings = request.app.state.settings
    return _settings_out(settings)


@router.put("/settings")
def update_settings(body: SettingsIn, request: Request, _: dict = Depends(require_csrf)) -> dict:
    settings: Settings = request.app.state.settings
    with session_scope() as db:
        if body.default_provider_id is not None:
            provider = db.get(Provider, body.default_provider_id)
            if provider is None:
                raise HTTPException(status_code=400, detail="默认模型 API 不存在")
            if not provider.enabled:
                raise HTTPException(status_code=400, detail="默认模型 API 当前已停用，请先启用")
        write_setting(db, "default_provider_id", body.default_provider_id)
        write_setting(db, "system_prompt", body.system_prompt)
        write_setting(db, "reply_max_chars", body.reply_max_chars)
        write_setting(db, "context_max_turns", body.context_max_turns)
        write_setting(db, "fallback_reply", body.fallback_reply)
    return _settings_out(settings)


# --------------------------------------------------------------------------- #
# 技能路由
# --------------------------------------------------------------------------- #
@router.get("/routes")
def list_routes(_: dict = Depends(require_admin)) -> dict:
    with session_scope() as db:
        rows = db.scalars(select(SkillRoute).order_by(SkillRoute.id.asc())).all()
        return {"items": [_route_out(db, r) for r in rows]}


@router.post("/routes", status_code=201)
def create_route(body: RouteCreate, _: dict = Depends(require_csrf)) -> dict:
    with session_scope() as db:
        provider = db.get(Provider, body.provider_id)
        if provider is None:
            raise HTTPException(status_code=400, detail="所选模型 API 不存在")
        if db.scalar(select(SkillRoute.id).where(SkillRoute.skill_id == body.skill_id)):
            raise HTTPException(status_code=409, detail="该技能 ID 已存在路由规则")
        route = SkillRoute(
            skill_id=body.skill_id, provider_id=body.provider_id, enabled=body.enabled
        )
        db.add(route)
        db.flush()
        return _route_out(db, route)


@router.put("/routes/{route_id}")
def update_route(route_id: int, body: RouteUpdate, _: dict = Depends(require_csrf)) -> dict:
    data = body.model_dump(exclude_unset=True)
    with session_scope() as db:
        route = db.get(SkillRoute, route_id)
        if route is None:
            raise HTTPException(status_code=404, detail="路由规则不存在")
        if "enabled" in data and data["enabled"] is not None:
            route.enabled = bool(data["enabled"])
        if "provider_id" in data and data["provider_id"] is not None:
            provider = db.get(Provider, data["provider_id"])
            if provider is None:
                raise HTTPException(status_code=400, detail="所选模型 API 不存在")
            route.provider_id = data["provider_id"]
        db.flush()
        return _route_out(db, route)


@router.delete("/routes/{route_id}")
def delete_route(route_id: int, _: dict = Depends(require_csrf)) -> dict:
    with session_scope() as db:
        route = db.get(SkillRoute, route_id)
        if route is None:
            raise HTTPException(status_code=404, detail="路由规则不存在")
        db.delete(route)
        return {"ok": True}


# --------------------------------------------------------------------------- #
# 调用日志与统计
# --------------------------------------------------------------------------- #
@router.get("/logs")
def list_logs(
    request: Request,
    limit: int = 100,
    status: str = "",
    _: dict = Depends(require_admin),
) -> dict:
    settings: Settings = request.app.state.settings
    limit = max(1, min(limit, 300))
    allowed_status = {"", "success", "fallback", "error", "nodata"}
    if status not in allowed_status:
        raise HTTPException(status_code=400, detail="不支持的状态筛选")
    with session_scope() as db:
        stmt = select(CallLog).order_by(CallLog.id.desc()).limit(limit)
        if status:
            stmt = stmt.where(CallLog.status == status)
        rows = db.scalars(stmt).all()
        return {
            "items": [_log_out(r) for r in rows],
            "retention_days": settings.call_log_retention_days,
        }


@router.get("/stats")
def stats(request: Request, _: dict = Depends(require_admin)) -> dict:
    settings: Settings = request.app.state.settings
    since = utcnow() - timedelta(hours=24)
    with session_scope() as db:
        total_providers = db.scalar(select(func.count(Provider.id))) or 0
        enabled_providers = (
            db.scalar(select(func.count(Provider.id)).where(Provider.enabled.is_(True))) or 0
        )
        route_count = db.scalar(select(func.count(SkillRoute.id))) or 0
        rows = db.execute(
            select(
                CallLog.status,
                func.count(CallLog.id),
                func.sum(CallLog.total_tokens),
                func.sum(CallLog.latency_ms),
            )
            .where(CallLog.ts >= since)
            .group_by(CallLog.status)
        ).all()

    counts: dict[str, int] = {}
    tokens = 0
    latency_sum = 0
    calls = 0
    for status_value, count, token_sum, latency_sum_value in rows:
        counts[str(status_value)] = int(count)
        calls += int(count)
        tokens += int(token_sum or 0)
        latency_sum += int(latency_sum_value or 0)

    success = counts.get("success", 0)
    return {
        "providers_total": int(total_providers),
        "providers_enabled": int(enabled_providers),
        "routes_total": int(route_count),
        "calls_24h": calls,
        "success_24h": success,
        "fallback_24h": counts.get("fallback", 0),
        "error_24h": counts.get("error", 0),
        "nodata_24h": counts.get("nodata", 0),
        "success_rate": round(success / calls, 4) if calls else None,
        "avg_latency_ms": int(latency_sum / calls) if calls else None,
        "tokens_24h": tokens,
        "call_log_retention_days": settings.call_log_retention_days,
        "llm_timeout_ms": settings.llm_timeout_ms,
        "hard_deadline_ms": settings.hard_deadline_ms,
        "webhook_shared_secret_enabled": bool(settings.webhook_shared_secret),
    }
