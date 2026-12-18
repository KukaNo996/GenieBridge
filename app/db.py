"""数据库引擎、会话与全局设置读写。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import timedelta
from typing import Iterator

from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.orm import Session, sessionmaker

from .config import (
    DEFAULT_FALLBACK_REPLY,
    DEFAULT_SYSTEM_PROMPT,
    Settings,
)
from .models import Base, CallLog, SessionMessage, Setting, utcnow

_engine = None
_SessionLocal: sessionmaker[Session] | None = None

SETTING_DEFAULTS: dict[str, object] = {
    "default_provider_id": None,
    "system_prompt": DEFAULT_SYSTEM_PROMPT,
    "reply_max_chars": 90,
    "context_max_turns": 4,
    "fallback_reply": DEFAULT_FALLBACK_REPLY,
}


def init_db(settings: Settings) -> None:
    global _engine, _SessionLocal
    connect_args: dict[str, object] = {}
    is_sqlite = settings.database_url.startswith("sqlite")
    if is_sqlite:
        connect_args["check_same_thread"] = False
    _engine = create_engine(
        settings.database_url,
        connect_args=connect_args,
        pool_pre_ping=True,
        future=True,
    )
    if is_sqlite:

        @event.listens_for(_engine, "connect")
        def _sqlite_pragma(dbapi_connection, _connection_record):  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(_engine)

    with session_scope() as db:
        for key, value in SETTING_DEFAULTS.items():
            existing = db.get(Setting, key)
            if existing is None:
                db.add(Setting(key=key, value=json.dumps(value, ensure_ascii=False)))


@contextmanager
def session_scope() -> Iterator[Session]:
    if _SessionLocal is None:
        raise RuntimeError("数据库尚未初始化")
    db = _SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_runtime_settings(db: Session) -> dict[str, object]:
    """读取全局设置，缺失键回退默认值并做类型收敛。"""
    values: dict[str, object] = dict(SETTING_DEFAULTS)
    for row in db.scalars(select(Setting)):
        if row.key not in values:
            continue
        try:
            values[row.key] = json.loads(row.value)
        except (ValueError, TypeError):
            continue

    max_chars = values.get("reply_max_chars")
    if not isinstance(max_chars, int) or not (20 <= max_chars <= 100):
        max_chars = 90
    turns = values.get("context_max_turns")
    if not isinstance(turns, int) or not (1 <= turns <= 10):
        turns = 4
    prompt = values.get("system_prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        prompt = DEFAULT_SYSTEM_PROMPT
    fallback = values.get("fallback_reply")
    if not isinstance(fallback, str) or not fallback.strip():
        fallback = DEFAULT_FALLBACK_REPLY
    default_provider = values.get("default_provider_id")
    if not isinstance(default_provider, int):
        default_provider = None

    return {
        "default_provider_id": default_provider,
        "system_prompt": prompt.strip(),
        "reply_max_chars": max_chars,
        "context_max_turns": turns,
        "fallback_reply": fallback.strip(),
    }


def write_setting(db: Session, key: str, value: object) -> None:
    if key not in SETTING_DEFAULTS:
        raise KeyError(key)
    row = db.get(Setting, key)
    payload = json.dumps(value, ensure_ascii=False)
    if row is None:
        db.add(Setting(key=key, value=payload))
    else:
        row.value = payload


def purge_expired(settings: Settings) -> tuple[int, int]:
    """清理超出保留期的调用日志与会话上下文，返回 (日志条数, 消息条数)。"""
    now = utcnow()
    log_cutoff = now - timedelta(days=settings.call_log_retention_days)
    msg_cutoff = now - timedelta(minutes=max(settings.context_ttl_minutes * 2, 120))
    with session_scope() as db:
        logs = db.execute(delete(CallLog).where(CallLog.ts < log_cutoff)).rowcount or 0
        msgs = (
            db.execute(delete(SessionMessage).where(SessionMessage.created_at < msg_cutoff)).rowcount
            or 0
        )
    return int(logs), int(msgs)
