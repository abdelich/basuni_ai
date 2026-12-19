"""
Прецеденты и статьи закона в канале судебных прецедентов: нумерация и учёт.

Номер берётся только из ЗАГОЛОВКА сообщения («**Судебный прецедент №N**», «**Статья №N. …**»),
а не из ссылок внутри текста («по ст. 19»), иначе нумерация сбивается.
"""
from __future__ import annotations

import re
from typing import Iterable

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from src.core.db import get_db
from src.core.models import Precedent

PRECEDENT_HEADER_RE = re.compile(r"^[\s*_#>]*судебный\s+прецедент\s*№\s*(\d+)", re.IGNORECASE)
ARTICLE_HEADER_RE = re.compile(r"^[\s*_#>]*стать[яи]\s*№?\s*(\d+)", re.IGNORECASE)


def max_header_number(texts: Iterable[str], pattern: re.Pattern) -> int:
    best = 0
    for text in texts:
        m = pattern.match(text or "")
        if m:
            best = max(best, int(m.group(1)))
    return best


async def max_db_number(guild_id: int) -> int:
    async with get_db() as session:
        return int((await session.execute(
            select(func.coalesce(func.max(Precedent.number), 0)).where(Precedent.guild_id == guild_id)
        )).scalar() or 0)


async def for_case(guild_id: int, case_id: int) -> Precedent | None:
    async with get_db() as session:
        return (await session.execute(
            select(Precedent).where(Precedent.guild_id == guild_id, Precedent.case_id == case_id)
        )).scalars().first()


async def reserve(guild_id: int, case_id: int, number: int, outcome: str) -> Precedent | None:
    """Зарезервировать прецедент по делу (None — по делу прецедент уже есть)."""
    try:
        async with get_db() as session:
            p = Precedent(guild_id=guild_id, case_id=case_id, number=number, outcome=outcome)
            session.add(p)
            await session.flush()
            await session.refresh(p)
            return p
    except IntegrityError:
        return None


async def set_message(precedent_id: int, message_id: int | None) -> None:
    async with get_db() as session:
        p = (await session.execute(select(Precedent).where(Precedent.id == precedent_id))).scalars().first()
        if p is not None:
            p.message_id = message_id
