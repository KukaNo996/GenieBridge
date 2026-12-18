"""应用配置：全部来自环境变量（可选本地 .env，仅用于开发，不提交版本库）。

安全原则：
- 任何密钥、口令、会话签名密钥、加密主密钥都只从环境变量读取；
- 代码、数据库、前端、日志中都不出现明文凭据；
- 必填项缺失或格式错误时启动即失败（fail-fast），不提供不安全的默认值。
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(RuntimeError):
    """配置缺失或非法。"""


def _load_dotenv(path: Path) -> None:
    """极简 .env 加载器：不覆盖已存在的环境变量（平台注入优先）。"""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"环境变量 {name} 必须是整数，当前值非法") from exc
    if value < lo or value > hi:
        raise ConfigError(f"环境变量 {name}={value} 超出允许范围 {lo}..{hi}")
    return value


@dataclass(frozen=True)
class Settings:
    env: str
    data_dir: Path
    database_url: str
    admin_username: str
    admin_password: str
    session_secret: str
    encryption_key_b64: str
    cookie_secure: str
    session_ttl_hours: int
    webhook_shared_secret: str
    webhook_shared_secret_header: str
    llm_timeout_ms: int
    hard_deadline_ms: int
    fallback_reply: str
    call_log_retention_days: int
    context_ttl_minutes: int
    log_query_text: bool


DEFAULT_FALLBACK_REPLY = "抱歉，我刚刚没想好怎么回答，请稍后再问我一次。"
DEFAULT_SYSTEM_PROMPT = (
    "你是天猫精灵的语音助手。请用自然、口语化的中文直接回答用户，控制在80个字以内；"
    "不要使用 Markdown、列表、表情符号或括号注释，只输出适合朗读的纯文本。"
)


def _normalize_database_url(raw: str) -> str:
    url = raw.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _validate_encryption_key(raw: str) -> str:
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(
            "APP_ENCRYPTION_KEY 必须是 base64 编码的 32 字节随机数；"
            "生成命令：python -c \"import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())\""
        ) from exc
    if len(key) != 32:
        raise ConfigError("APP_ENCRYPTION_KEY 解码后必须恰好为 32 字节（AES-256）")
    return raw.strip()


def load_settings() -> Settings:
    # 仅开发便利：读取工作目录下的 .env（已存在的环境变量优先）
    if os.getenv("ENV_FILE"):
        _load_dotenv(Path(os.environ["ENV_FILE"]))
    else:
        _load_dotenv(Path.cwd() / ".env")

    missing: list[str] = []
    admin_username = (os.getenv("ADMIN_USERNAME") or "").strip()
    admin_password = os.getenv("ADMIN_PASSWORD") or ""
    session_secret = (os.getenv("SESSION_SECRET") or "").strip()
    encryption_key = (os.getenv("APP_ENCRYPTION_KEY") or "").strip()

    if not admin_username:
        missing.append("ADMIN_USERNAME")
    if not admin_password:
        missing.append("ADMIN_PASSWORD")
    if not session_secret:
        missing.append("SESSION_SECRET")
    if not encryption_key:
        missing.append("APP_ENCRYPTION_KEY")
    if missing:
        raise ConfigError(
            "缺少必填环境变量：" + "、".join(missing) + "。请参考 .env.example 通过部署平台环境变量注入。"
        )

    if len(admin_password) < 10:
        raise ConfigError("ADMIN_PASSWORD 长度至少 10 位")
    if len(session_secret) < 32:
        raise ConfigError("SESSION_SECRET 长度至少 32 位（建议 secrets.token_urlsafe(48)）")
    encryption_key = _validate_encryption_key(encryption_key)

    cookie_secure = (os.getenv("COOKIE_SECURE") or "auto").strip().lower()
    if cookie_secure not in ("auto", "true", "false"):
        raise ConfigError("COOKIE_SECURE 只能是 auto / true / false")

    env = (os.getenv("APP_ENV") or "production").strip().lower()
    data_dir = Path(os.getenv("DATA_DIR") or "./data").expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "aligenie").mkdir(parents=True, exist_ok=True)

    raw_db = (os.getenv("DATABASE_URL") or "").strip()
    database_url = (
        _normalize_database_url(raw_db)
        if raw_db
        else f"sqlite:///{(data_dir / 'gateway.db').as_posix()}"
    )

    llm_timeout_ms = _env_int("LLM_TIMEOUT_MS", 1500, 200, 1850)
    hard_deadline_ms = _env_int("HARD_DEADLINE_MS", 1900, 500, 2000)
    if hard_deadline_ms <= llm_timeout_ms:
        # 给 DB 日志与序列化留出余量，而不是直接拒绝启动
        hard_deadline_ms = min(2000, llm_timeout_ms + 300)

    return Settings(
        env=env,
        data_dir=data_dir,
        database_url=database_url,
        admin_username=admin_username,
        admin_password=admin_password,
        session_secret=session_secret,
        encryption_key_b64=encryption_key,
        cookie_secure=cookie_secure,
        session_ttl_hours=_env_int("SESSION_TTL_HOURS", 12, 1, 72),
        webhook_shared_secret=(os.getenv("WEBHOOK_SHARED_SECRET") or "").strip(),
        webhook_shared_secret_header=(
            os.getenv("WEBHOOK_SHARED_SECRET_HEADER") or "X-Webhook-Token"
        ).strip(),
        llm_timeout_ms=llm_timeout_ms,
        hard_deadline_ms=hard_deadline_ms,
        fallback_reply=(os.getenv("FALLBACK_REPLY") or DEFAULT_FALLBACK_REPLY).strip()
        or DEFAULT_FALLBACK_REPLY,
        call_log_retention_days=_env_int("CALL_LOG_RETENTION_DAYS", 3, 1, 30),
        context_ttl_minutes=_env_int("CONTEXT_TTL_MINUTES", 60, 1, 1440),
        log_query_text=_env_bool("LOG_QUERY_TEXT", True),
    )
