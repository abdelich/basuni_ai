"""
Дела: создание, поиск, сроки суда и машина состояний (стадии дела + журнал событий).

Стадии:
    accepted ─► in_court ─► court_approved ─► in_council ─► executed
                   │              │                 ├─► council_rejected
                   │              └─► closed        └─► execution_failed
                   ├─► court_rejected
                   └─► returned (судьи разошлись) ─► in_council | in_court (однократно) | closed
Апелляция по процедуре может вернуть решённое дело в суд (→ in_court), если оно ещё не исполняется советом.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update

from src.core.db import as_utc, get_db, utcnow
from src.core.models import CaseEvent, ElderCase

CASE_TYPE_LABELS = {
    "referendum_request": "референдум",
    "civil_initiative": "гражданская инициатива",
    "bill": "законопроект",
    "appeal_procedure": "апелляция по процедуре",
    "not_established_by_court": "не установлено судом",
}
# Типы обращений граждан, которые старейшина одобряет/отклоняет и передаёт в суд
PETITION_TYPES = ("referendum_request", "civil_initiative", "bill")

# --- Стадии ---
ACCEPTED = "accepted"
IN_COURT = "in_court"
COURT_APPROVED = "court_approved"
COURT_REJECTED = "court_rejected"
RETURNED = "returned"
IN_COUNCIL = "in_council"
EXECUTED = "executed"
COUNCIL_REJECTED = "council_rejected"
EXECUTION_FAILED = "execution_failed"
CLOSED = "closed"

TRANSITIONS: dict[str, set[str]] = {
    ACCEPTED: {IN_COURT},
    IN_COURT: {COURT_APPROVED, COURT_REJECTED, RETURNED},
    COURT_APPROVED: {IN_COUNCIL, CLOSED, IN_COURT},
    COURT_REJECTED: {IN_COURT},
    RETURNED: {IN_COUNCIL, IN_COURT, CLOSED},
    IN_COUNCIL: {EXECUTED, COUNCIL_REJECTED, EXECUTION_FAILED},
    CLOSED: {IN_COURT, IN_COUNCIL},  # апелляция: вернуть в суд / передать одобренное судом в совет
    COUNCIL_REJECTED: {IN_COURT},
    EXECUTION_FAILED: {IN_COURT},
    EXECUTED: set(),
}
# Стадии, на которых дело закрыто (status=closed)
CLOSED_STAGES = {COURT_REJECTED, EXECUTED, COUNCIL_REJECTED, EXECUTION_FAILED, CLOSED}
# Решённые судом стадии, по которым можно подать апелляцию
APPEALABLE_STAGES = {COURT_APPROVED, COURT_REJECTED, IN_COUNCIL, EXECUTED, COUNCIL_REJECTED, EXECUTION_FAILED, CLOSED}

STAGE_LABELS = {
    ACCEPTED: "принято старейшиной, в суд ещё не отправлено",
    IN_COURT: "в суде",
    COURT_APPROVED: "суд одобрил",
    COURT_REJECTED: "закрыто: суд отклонил",
    RETURNED: "возвращено старейшинам, ждёт их решения",
    IN_COUNCIL: "передано на исполнение в совет",
    EXECUTED: "исполнено советом",
    COUNCIL_REJECTED: "закрыто: совет постановил не исполнять",
    EXECUTION_FAILED: "закрыто: совет одобрил, но исполнение не удалось",
    CLOSED: "закрыто",
}


def case_number(case: ElderCase) -> int:
    """Номер дела для людей («дело №N»)."""
    return case.guild_case_number if case.guild_case_number is not None else case.id


def type_label(case_type: str | None) -> str:
    return CASE_TYPE_LABELS.get(case_type or "", case_type or "дело")


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace("ё", "е")).strip()


def can_transition(stage_from: str | None, stage_to: str) -> bool:
    return stage_to in TRANSITIONS.get(stage_from or ACCEPTED, set())


# --- Журнал ---

async def add_event(case: ElderCase | int, event: str, *, guild_id: int | None = None, actor_id: int | None = None,
                    actor_kind: str = "system", details: Any = None, stage_from: str | None = None,
                    stage_to: str | None = None) -> None:
    case_id = case if isinstance(case, int) else case.id
    gid = guild_id if guild_id is not None else (case.guild_id if not isinstance(case, int) else 0)
    if details is not None and not isinstance(details, str):
        details = json.dumps(details, ensure_ascii=False)
    async with get_db() as session:
        session.add(CaseEvent(guild_id=gid, case_id=case_id, at=utcnow(), event=event, stage_from=stage_from,
                              stage_to=stage_to, actor_id=actor_id, actor_kind=actor_kind, details=details))


async def history(case_id: int, limit: int = 50) -> list[CaseEvent]:
    async with get_db() as session:
        return list((await session.execute(
            select(CaseEvent).where(CaseEvent.case_id == case_id).order_by(CaseEvent.id.asc()).limit(limit)
        )).scalars().all())


async def transition(case_id: int, stage_to: str, *, event: str, actor_id: int | None = None, actor_kind: str = "system",
                     details: Any = None, **values: Any) -> bool:
    """
    Перевести дело в новую стадию. Атомарно: если стадия уже изменилась (другой обработчик успел раньше)
    или переход не разрешён — False, ничего не меняется. values — другие поля дела, обновляемые вместе со стадией.
    """
    async with get_db() as session:
        row = (await session.execute(select(ElderCase.stage, ElderCase.guild_id).where(ElderCase.id == case_id))).first()
        if row is None:
            return False
        stage_from, guild_id = row[0] or ACCEPTED, row[1]
        if not can_transition(stage_from, stage_to):
            return False
        now = utcnow()
        res = await session.execute(
            update(ElderCase)
            .where(ElderCase.id == case_id, or_(ElderCase.stage == stage_from, ElderCase.stage.is_(None)))
            .values(stage=stage_to, stage_changed_at=now, status="closed" if stage_to in CLOSED_STAGES else "open", **values)
        )
        if (res.rowcount or 0) != 1:
            return False
        if details is not None and not isinstance(details, str):
            details = json.dumps(details, ensure_ascii=False)
        session.add(CaseEvent(guild_id=guild_id, case_id=case_id, at=now, event=event, stage_from=stage_from,
                              stage_to=stage_to, actor_id=actor_id, actor_kind=actor_kind, details=details))
    return True


# --- Создание и поиск ---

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
    """Создать дело со следующим номером в гильдии (стадия accepted)."""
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
            stage=ACCEPTED,
            stage_changed_at=now,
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
        session.add(CaseEvent(guild_id=guild_id, case_id=case.id, at=now, event="accepted", stage_to=ACCEPTED,
                              actor_id=author_id, actor_kind="citizen", details=reasoning))
        return case


async def get_case(guild_id: int, case_id: int) -> ElderCase | None:
    async with get_db() as session:
        return (await session.execute(
            select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.id == case_id)
        )).scalars().first()


async def get_case_by_id(case_id: int) -> ElderCase | None:
    async with get_db() as session:
        return (await session.execute(select(ElderCase).where(ElderCase.id == case_id))).scalars().first()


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


async def recent_case_by_author(guild_id: int, author_id: int, minutes: int = 30) -> ElderCase | None:
    """Последнее дело автора, поданное за последние `minutes` минут (защита от повторной подачи того же другими словами)."""
    since = utcnow() - timedelta(minutes=minutes)
    async with get_db() as session:
        return (await session.execute(
            select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.author_id == author_id,
                                    ElderCase.created_at >= since.replace(tzinfo=None)).order_by(ElderCase.id.desc()).limit(1)
        )).scalars().first()


async def update_case(case_id: int, **values: Any) -> None:
    async with get_db() as session:
        await session.execute(update(ElderCase).where(ElderCase.id == case_id).values(**values))


async def cases_in_stage(guild_id: int, *stages: str) -> list[ElderCase]:
    async with get_db() as session:
        return list((await session.execute(
            select(ElderCase).where(ElderCase.guild_id == guild_id, ElderCase.stage.in_(stages)).order_by(ElderCase.id.asc())
        )).scalars().all())


async def pending_court_cases(guild_id: int) -> list[ElderCase]:
    """Дела в суде (включая просроченные, по которым ещё ждут голос старейшины)."""
    rows = await cases_in_stage(guild_id, IN_COURT)
    return sorted(rows, key=lambda c: as_utc(c.sent_to_court_at) or utcnow())


async def cases_awaiting_elder(guild_id: int) -> list[ElderCase]:
    """Дела, возвращённые старейшинам (судьи разошлись), по которым ещё нет решения."""
    return [c for c in await cases_in_stage(guild_id, RETURNED) if not c.returned_decision]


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
    stage = case.stage or ACCEPTED
    if stage == IN_COURT:
        if is_deadline_passed(case, now):
            return "в суде: срок истёк, недостающий голос подаёт старейшина"
        return f"в суде, {deadline_text(case, now)}"
    if stage == RETURNED:
        return f"возвращено старейшинам ({case.returned_to_elder_reason or 'судьи разошлись'}), ждёт решения старейшин"
    if stage == CLOSED and case.returned_decision == "confirm_process":
        return "закрыто: старейшины подтвердили процесс суда"
    return STAGE_LABELS.get(stage, stage)


def case_summary(case: ElderCase, votes: list[Any] | None = None, now: datetime | None = None,
                 events: list[CaseEvent] | None = None) -> dict[str, Any]:
    """Данные дела для агента (инструмент get_case)."""
    at = deadline_at(case)
    summary = {
        "number": case_number(case),
        "type": case.case_type,
        "type_ru": type_label(case.case_type),
        "stage": case.stage,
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
    if events:
        summary["history"] = [f"{e.at:%d.%m %H:%M} {e.event}" + (f" → {e.stage_to}" if e.stage_to else "") for e in events[-15:]]
    return summary
