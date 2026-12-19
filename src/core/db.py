"""
Единое подключение к БД. Схема создаётся при старте оркестратора; недостающие колонки
в уже существующих таблицах добавляются автоматически (лёгкая миграция без Alembic).
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncGenerator

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

logger = logging.getLogger("basuni.db")

Base = declarative_base()

_engine = None
_session_factory = None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite возвращает naive datetime — считаем его UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _parse_database_url(url: str) -> str:
    """sqlite:///path -> sqlite+aiosqlite:///path для async; создаёт директорию для файла."""
    if url.startswith("sqlite"):
        if "+aiosqlite" not in url:
            url = url.replace("sqlite://", "sqlite+aiosqlite://", 1)
        if "///" in url and ":memory:" not in url:
            Path(url.split("///")[-1]).parent.mkdir(parents=True, exist_ok=True)
    return url


def init_db(database_url: str) -> None:
    """Создаёт движок и фабрику сессий. Таблицы — в async_init_db."""
    global _engine, _session_factory
    url = _parse_database_url(database_url)
    kwargs: dict = {"echo": False}
    if ":memory:" in url:
        # Одна общая in-memory БД на все соединения (тесты)
        kwargs.update(poolclass=StaticPool, connect_args={"check_same_thread": False})
    _engine = create_async_engine(url, **kwargs)
    _session_factory = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)


def _server_default_sql(col) -> str | None:
    default = col.server_default
    if default is None:
        return None
    arg = getattr(default, "arg", None)
    if isinstance(arg, str):
        return "'" + arg.replace("'", "''") + "'"
    txt = getattr(arg, "text", None)
    return str(txt) if txt else None


def _add_missing_columns(sync_conn) -> None:
    """Для существующих таблиц добавить колонки, которые есть в моделях, но нет в БД."""
    insp = inspect(sync_conn)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existing = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing:
                continue
            col_type = col.type.compile(dialect=sync_conn.dialect)
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col_type}"
            default_sql = _server_default_sql(col)
            if default_sql:
                ddl += f" DEFAULT {default_sql}"
            sync_conn.execute(text(ddl))
            logger.info("Миграция: добавлена колонка %s.%s", table.name, col.name)


async def async_init_db() -> None:
    """Создание таблиц и миграция колонок. Вызывать после init_db в async-контексте."""
    if _engine is None:
        raise RuntimeError("Сначала вызовите init_db(database_url)")
    import src.core.models  # noqa: F401 — регистрируем таблицы в Base.metadata
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
        # Уникальный индекс для старых БД, где таблица council_cases создана до появления ограничения
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_council_case_source "
            "ON council_cases (guild_id, source_channel_id, source_message_id)"
        ))
        # Номер дела для старых записей без guild_case_number
        await conn.execute(text("UPDATE elder_cases SET guild_case_number = id WHERE guild_case_number IS NULL"))
        await conn.execute(text("UPDATE elder_cases SET returned_to_court_count = 0 WHERE returned_to_court_count IS NULL"))
        # Стадия для дел, созданных до появления машины состояний (выводится из старых полей)
        await conn.execute(text(
            "UPDATE elder_cases SET stage = CASE "
            " WHEN sent_to_council_at IS NOT NULL THEN 'in_council'"
            " WHEN court_result = 'rejected' THEN 'court_rejected'"
            " WHEN returned_to_elder_at IS NOT NULL AND returned_decision IS NULL THEN 'returned'"
            " WHEN status = 'closed' THEN 'closed'"
            " WHEN court_result = 'approved' THEN 'court_approved'"
            " WHEN sent_to_court_at IS NOT NULL AND court_decided_at IS NULL THEN 'in_court'"
            " ELSE 'accepted' END "
            "WHERE stage IS NULL"
        ))


async def dispose_db() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


@asynccontextmanager
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Сессия БД: commit при успехе, rollback при ошибке."""
    if _session_factory is None:
        raise RuntimeError("Сначала вызовите init_db(database_url)")
    session = _session_factory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
