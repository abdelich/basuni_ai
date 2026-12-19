"""
Дела старейшин: создание, поиск, сроки суда, состояние.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update

from src.core.db import as_utc, get_db, utcnow
from src.core.models import ElderCase

CASE_TYPE_LABELS = {
    "referendum_request": "референдум",
    "civil_initiative": "гражданская инициатива",
    "bill": "законопроект",
    "appeal_procedure": "апелляция по процедуре",
    "not_established_by_court": "не установлено судом",
}
# Типы обращений граждан, которые старейшина одобряет/отклоняет и передаёт в суд
PETITION_TYPES = ("referendum_request", "civil_initiative", "bill")


def case_number(case: ElderCase) -> int:
    """Номер дела для людей («дело №N»)."""
    return case.guild_case_number if case.guild_case_number is not None else case.id


def type_label(case_type: str | None) -> str:
    return CASE_TYPE_LABELS.get(case_type or "", case_type or "дело")


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace("ё", "е")).strip()


async def create_case(
    guild_id: int,
    author_id: int,
    channel_id: int,
    thread_id: int | None,
    content: str,
    case_type: str,
    *,
    decision: str | None = None,
    reasoning: str | None = None,
) -> ElderCase:
    """Создать дело со следующим номером в гильдии."""
    now = utcnow()
    async with get_db() as session:
        max_no = (await session.execute(
            select(func.coalesce(func.max(ElderCase.guild_case_number), 0)).where(ElderCase.guild_id == guild_id)
        )).scalar() or 0
        case = ElderCase(
            guild_id=guild_id,
            guild_case_number=int(max_no) + 1,
            case_type=case_type,
            status="open",
            author_id=author_id,
            channel_id=channel_id,
            thread_id=thread_id,
            initial_content=content,
            elder_decision=decision,
            elder_reasoning=reasoning,
            elder_decided_at=now if decision else None,
            elder_already_decided=bool(decision),
            returned_to_court_count=0,
        )
        session.add(case)
        await session.flush()
        await session.refresh(case)
        return case


async def get_case(guild_id: int, case_id: int) -> ElderCase | None:
    async with get_db() as session:
        return (await session.execute(
            select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.id == case_id)
        )).scalars().first()


async def get_case_by_number(guild_id: int, number: int | str) -> ElderCase | None:
    """По номеру дела «№N» (guild_case_number); если такого нет — по внутреннему id."""
    try:
        n = int(str(number).strip().lstrip("№#"))
    except (TypeError, ValueError):
        return None
    async with get_db() as session:
        case = (await session.execute(
            select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.guild_case_number == n)
        )).scalars().first()
        if case is None:
            case = (await session.execute(
                select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.id == n)
            )).scalars().first()
        return case


async def find_case_by_court_message(guild_id: int, message_id: int) -> ElderCase | None:
    async with get_db() as session:
        return (await session.execute(
            select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.court_message_id == message_id)
        )).scalars().first()


async def find_duplicate(guild_id: int, author_id: int, content: str, within_hours: int = 72) -> ElderCase | None:
    """Такое же обращение того же автора за последние within_hours (защита от двойной подачи)."""
    since = utcnow() - timedelta(hours=within_hours)
    target = _normalize_text(content)
    if not target:
        return None
    async with get_db() as session:
        rows = (await session.execute(
            select(ElderCase).where(
                ElderCase.guild_id == guild_id,
                ElderCase.author_id == author_id,
                ElderCase.created_at >= since.replace(tzinfo=None),
            )
        )).scalars().all()
    for case in rows:
        if _normalize_text(case.initial_content or "") == target:
            return case
    return None


async def update_case(case_id: int, **values: Any) -> None:
    async with get_db() as session:
        await session.execute(update(ElderCase).where(ElderCase.id == case_id).values(**values))


async def pending_court_cases(guild_id: int) -> list[ElderCase]:
    """Дела в суде без решения и без эскалации — «суд рассматривает»."""
    async with get_db() as session:
        return list((await session.execute(
            select(ElderCase).where(
                ElderCase.guild_id == guild_id,
                ElderCase.status == "open",
                ElderCase.sent_to_court_at.isnot(None),
                ElderCase.court_decided_at.is_(None),
                ElderCase.returned_to_elder_at.is_(None),
            ).order_by(ElderCase.sent_to_court_at.asc())
        )).scalars().all())


async def cases_awaiting_elder(guild_id: int) -> list[ElderCase]:
    """Дела, возвращённые старейшинам (срок истёк / судьи разошлись), по которым ещё нет решения."""
    async with get_db() as session:
        return list((await session.execute(
            select(ElderCase).where(
                ElderCase.guild_id == guild_id,
                ElderCase.status == "open",
                ElderCase.returned_to_elder_at.isnot(None),
                ElderCase.returned_decision.is_(None),
            ).order_by(ElderCase.returned_to_elder_at.asc())
        )).scalars().all())


async def list_cases(guild_id: int, status: str | None = None, limit: int = 30) -> list[ElderCase]:
    q = select(ElderCase).where(ElderCase.guild_id == guild_id)
    if status:
        q = q.where(ElderCase.status == status)
    async with get_db() as session:
        return list((await session.execute(q.order_by(ElderCase.id.desc()).limit(limit))).scalars().all())


async def cases_sent_to_court_or_council(guild_id: int, limit: int = 20) -> list[ElderCase]:
    async with get_db() as session:
        return list((await session.execute(
            select(ElderCase).where(
                ElderCase.guild_id == guild_id,
                or_(ElderCase.sent_to_court_at.isnot(None), ElderCase.sent_to_council_at.isnot(None)),
            ).order_by(ElderCase.id.desc()).limit(limit)
        )).scalars().all())


# --- Сроки ---

def deadline_for(case: ElderCase) -> timedelta:
    if case.court_deadline_minutes:
        return timedelta(minutes=int(case.court_deadline_minutes))
    return timedelta(hours=int(case.court_deadline_hours or 24))


def deadline_at(case: ElderCase) -> datetime | None:
    sent = as_utc(case.sent_to_court_at)
    return sent + deadline_for(case) if sent else None


def is_deadline_passed(case: ElderCase, now: datetime | None = None) -> bool:
    if case.court_deadline_expired_at is not None:
        return True
    at = deadline_at(case)
    return at is not None and (now or utcnow()) >= at


def format_duration(seconds: int) -> str:
    seconds = abs(int(seconds))
    if seconds >= 86400:
        return f"{seconds // 86400} дн. {(seconds % 86400) // 3600} ч"
    if seconds >= 3600:
        return f"{seconds // 3600} ч {(seconds % 3600) // 60} мин"
    if seconds >= 60:
        return f"{seconds // 60} мин"
    return "меньше минуты"


def deadline_text(case: ElderCase, now: datetime | None = None) -> str:
    at = deadline_at(case)
    if at is None:
        return "срок не начат"
    delta = int((at - (now or utcnow())).total_seconds())
    if delta <= 0 or case.court_deadline_expired_at is not None:
        return f"срок истёк {format_duration(delta)} назад" if delta < 0 else "срок истёк"
    return f"осталось {format_duration(delta)}"


def case_status_ru(case: ElderCase, now: datetime | None = None) -> str:
    """Человеческое описание, где сейчас дело."""
    if case.status == "closed":
        if case.sent_to_council_at:
            return "закрыто: передано на исполнение в совет"
        if case.court_result == "rejected":
            return "закрыто: суд отклонил"
        if case.returned_decision == "confirm_process":
            return "закрыто: старейшины подтвердили процесс суда"
        return "закрыто"
    if case.returned_to_elder_at and not case.returned_decision:
        return f"возвращено старейшинам ({case.returned_to_elder_reason or 'без причины'}), ждёт решения старейшин"
    if case.sent_to_court_at and not case.court_decided_at:
        return f"в суде, {deadline_text(case, now)}"
    if case.court_decided_at:
        return f"суд вынес решение: {case.court_result}"
    return "открыто"


def case_summary(case: ElderCase, votes: list[Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Данные дела для агента (инструмент get_case)."""
    at = deadline_at(case)
    return {
        "number": case_number(case),
        "type": case.case_type,
        "type_ru": type_label(case.case_type),
        "status": case.status,
        "where_now": case_status_ru(case, now),
        "author_id": case.author_id,
        "content": case.initial_content,
        "created_at": str(case.created_at),
        "elder_decision": case.elder_decision,
        "elder_reasoning": case.elder_reasoning,
        "sent_to_court_at": str(case.sent_to_court_at) if case.sent_to_court_at else None,
        "court_deadline_at": at.isoformat() if at else None,
        "court_deadline": deadline_text(case, now) if at else None,
        "court_deadline_passed": is_deadline_passed(case, now) if at else False,
        "court_result": case.court_result,
        "court_votes": [
            {"judge_id": v.judge_id, "vote": "за" if v.vote == "yes" else "против", "source": v.source or "human",
             "reasoning": (v.reasoning or "")[:300] or None}
            for v in (votes or [])
        ],
        "returned_to_elder_reason": case.returned_to_elder_reason,
        "returned_decision": case.returned_decision,
        "returned_reasoning": case.returned_reasoning,
        "returned_to_court_count": case.returned_to_court_count or 0,
        "sent_to_council_at": str(case.sent_to_council_at) if case.sent_to_council_at else None,
    }
