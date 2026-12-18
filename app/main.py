"""FastAPI 应用入口：生命周期、安全响应头、管理页与健康检查。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from . import __version__
from .admin_api import router as admin_router
from .config import ConfigError, Settings, load_settings
from .db import init_db, purge_expired, session_scope
from .gateway import IdempotencyStore, router as webhook_router
from .models import utcnow

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("gateway")

try:
    SETTINGS: Settings = load_settings()
except ConfigError as exc:  # fail-fast：缺少必填环境变量时拒绝启动
    raise RuntimeError(f"启动配置错误：{exc}") from exc

STATIC_DIR = Path(__file__).resolve().parent / "static" / "admin"
_VERIFY_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.txt$")
_MAX_WEBHOOK_BYTES = 64 * 1024


async def _maintenance_loop(settings: Settings) -> None:
    """定期清理过期日志与上下文；异常不中断循环。"""
    while True:
        await asyncio.sleep(1800)
        try:
            logs, msgs = purge_expired(settings)
            if logs or msgs:
                logger.info("维护任务：清理过期调用日志 %s 条、会话消息 %s 条", logs, msgs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("维护任务执行失败：%s", type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = SETTINGS
    app.state.settings = settings
    app.state.idempotency = IdempotencyStore(ttl_seconds=600.0, max_entries=2048)
    init_db(settings)
    purge_expired(settings)
    app.state.http = httpx.AsyncClient(
        follow_redirects=False,
        limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
        headers={"User-Agent": f"tmall-llm-gateway/{__version__}"},
    )
    maintenance = asyncio.create_task(_maintenance_loop(settings))
    logger.info(
        "网关已启动 env=%s storage=%s timeout_ms=%s deadline_ms=%s",
        settings.env,
        "postgresql" if settings.database_url.startswith("postgresql") else "sqlite",
        settings.llm_timeout_ms,
        settings.hard_deadline_ms,
    )
    try:
        yield
    finally:
        maintenance.cancel()
        with suppress(asyncio.CancelledError):
            await maintenance
        await app.state.http.aclose()


app = FastAPI(
    title="灵桥 · 天猫精灵大模型技能网关",
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.url.path == "/skill/webhook":
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > _MAX_WEBHOOK_BYTES:
            return JSONResponse(status_code=413, content={"error": "payload too large"})

    response = await call_next(request)
    path = request.url.path
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if path.startswith("/admin") or path.startswith("/skill"):
        response.headers.setdefault("Cache-Control", "no-store")
    if path.startswith("/admin"):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
    return response


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    loc = [str(x) for x in first.get("loc", []) if x not in ("body", "query", "path")]
    field = ".".join(loc) or "参数"
    msg = str(first.get("msg", "参数不合法"))
    msg = msg.replace("Value error, ", "")
    return JSONResponse(status_code=422, content={"detail": f"{field}: {msg}"})


# --------------------------------------------------------------------------- #
# 健康检查与认证文件
# --------------------------------------------------------------------------- #
@app.get("/healthz")
def healthz() -> dict:
    try:
        with session_scope() as db:
            db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="database unavailable") from None
    return {"status": "ok", "version": __version__, "time": utcnow().isoformat(timespec="seconds") + "Z"}


@app.get("/aligenie/{filename}", include_in_schema=False)
def aligenie_verification_file(filename: str):
    """输出天猫精灵平台下载的技能认证文件（域名/aligenie/<hash>.txt）。"""
    if not _VERIFY_FILE_RE.fullmatch(filename):
        raise HTTPException(status_code=404, detail="not found")
    path = SETTINGS.data_dir / "aligenie" / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, media_type="text/plain; charset=utf-8")


# --------------------------------------------------------------------------- #
# 管理后台静态页与 API
# --------------------------------------------------------------------------- #
app.mount("/admin/assets", StaticFiles(directory=STATIC_DIR), name="admin-assets")


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/admin", status_code=307)


@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
def admin_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")


app.include_router(webhook_router)
app.include_router(admin_router)
