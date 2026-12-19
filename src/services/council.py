"""
Совет: дела, голоса, подсчёт, исполнение. Только БД, без Discord.

Три места в совете; решение — большинством. Если срок голосования истёк и исход ещё не ясен,
старейшина занимает пустые места своим голосом (voter_kind="elder"), после чего голосование
завершается по обычным правилам.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from src.core.db import as_utc, get_db, utcnow
from src.core.models import CouncilCase, CouncilVote

SEATS = (1, 2, 3)

OPEN = "open"
APPROVED = "approved"
REJECTED = "rejected"
EXECUTING = "executing"
EXECUTED = "executed"
EXECUTION_FAILED = "execution_failed"

MEMBER = "member"
ELDER = "elder"


@dataclass
class CouncilTally:
    yes: int = 0
    no: int = 0
    votes: list[CouncilVote] = field(default_factory=list)

    @property
    def filled_seats(self) -> set[int]:
        return {v.member_index for v in self.votes}

    @property
    def missing_seats(self) -> list[int]:
        return [s for s in SEATS if s not in self.filled_seats]

    @property
    def majority(self) -> str | None:
        """approved / rejected, если большинство уже есть (2 из 3), иначе None."""
        need = len(SEATS) // 2 + 1
        if self.yes >= need:
            return APPROVED
        if self.no >= need:
            return REJECTED
        return None


async def get_or_create_case(guild_id: int, source: str, channel_id: int, message_id: int, content: str, *,
                             elder_case_id: int | None = None, deadline_minutes: int = 60) -> tuple[CouncilCase, bool]:
    """(дело, создано_сейчас). Одно дело на одно сообщение-источник."""
    async with get_db() as session:
        existing = (await session.execute(select(CouncilCase).where(
            CouncilCase.guild_id == guild_id, CouncilCase.source_channel_id == channel_id,
            CouncilCase.source_message_id == message_id,
        ))).scalars().first()
        if existing:
            return existing, False
    try:
        async with get_db() as session:
            case = CouncilCase(guild_id=guild_id, source=source, source_channel_id=channel_id, source_message_id=message_id,
                               elder_case_id=elder_case_id, content=(content or "")[:8000], status=OPEN,
                               deadline_at=utcnow() + timedelta(minutes=deadline_minutes))
            session.add(case)
            await session.flush()
            await session.refresh(case)
            return case, True
    except IntegrityError:
        async with get_db() as session:
            case = (await session.execute(select(CouncilCase).where(
                CouncilCase.guild_id == guild_id, CouncilCase.source_channel_id == channel_id,
                CouncilCase.source_message_id == message_id,
            ))).scalars().first()
            return case, False


async def get_case(case_id: int) -> CouncilCase | None:
    async with get_db() as session:
        return (await session.execute(select(CouncilCase).where(CouncilCase.id == case_id))).scalars().first()


async def case_for_elder_case(elder_case_id: int) -> CouncilCase | None:
    async with get_db() as session:
        return (await session.execute(
            select(CouncilCase).where(CouncilCase.elder_case_id == elder_case_id).order_by(CouncilCase.id.desc())
        )).scalars().first()


async def cases_with_status(guild_id: int, *statuses: str) -> list[CouncilCase]:
    async with get_db() as session:
        return list((await session.execute(
            select(CouncilCase).where(CouncilCase.guild_id == guild_id, CouncilCase.status.in_(statuses)).order_by(CouncilCase.id.asc())
        )).scalars().all())


async def get_votes(case_id: int) -> list[CouncilVote]:
    async with get_db() as session:
        return list((await session.execute(
            select(CouncilVote).where(CouncilVote.case_id == case_id).order_by(CouncilVote.member_index.asc())
        )).scalars().all())


async def tally(case_id: int) -> CouncilTally:
    votes = await get_votes(case_id)
    return CouncilTally(yes=sum(1 for v in votes if v.vote == "yes"), no=sum(1 for v in votes if v.vote == "no"), votes=votes)


async def has_voted(case_id: int, seat: int) -> bool:
    return seat in (await tally(case_id)).filled_seats


async def record_vote(guild_id: int, case_id: int, seat: int, vote: str, text: str | None, *, voter_kind: str = MEMBER) -> bool:
    """Голос на место seat. False — дело закрыто, место занято или голос некорректен."""
    if vote not in ("yes", "no") or seat not in SEATS:
        return False
    case = await get_case(case_id)
    if case is None or case.status != OPEN:
        return False
    try:
        async with get_db() as session:
            session.add(CouncilVote(case_id=case_id, guild_id=guild_id, member_index=seat, vote=vote,
                                    deliberation_text=(text or "")[:2000], voter_kind=voter_kind))
    except IntegrityError:
        return False
    return True


def is_deadline_passed(case: CouncilCase, now=None) -> bool:
    at = as_utc(case.deadline_at)
    return at is not None and (now or utcnow()) >= at


async def finalize(case_id: int, outcome: str) -> bool:
    """open → approved | rejected (атомарно)."""
    async with get_db() as session:
        res = await session.execute(
            update(CouncilCase).where(CouncilCase.id == case_id, CouncilCase.status == OPEN)
            .values(status=outcome, result_at=utcnow())
        )
        return (res.rowcount or 0) == 1


async def claim_execution(case_id: int, role_key: str) -> bool:
    """Только один член совета исполняет решение: approved → executing."""
    async with get_db() as session:
        res = await session.execute(
            update(CouncilCase).where(CouncilCase.id == case_id, CouncilCase.status == APPROVED)
            .values(status=EXECUTING, executor_role=role_key)
        )
        return (res.rowcount or 0) == 1


async def finish_execution(case_id: int, ok: bool, plan: Any, report: str) -> bool:
    async with get_db() as session:
        res = await session.execute(
            update(CouncilCase).where(CouncilCase.id == case_id, CouncilCase.status == EXECUTING)
            .values(status=EXECUTED if ok else EXECUTION_FAILED, execution_at=utcnow(),
                    plan=json.dumps(plan, ensure_ascii=False) if plan is not None else None, report=(report or "")[:8000])
        )
        return (res.rowcount or 0) == 1


async def update_case(case_id: int, **values: Any) -> None:
    async with get_db() as session:
        await session.execute(update(CouncilCase).where(CouncilCase.id == case_id).values(**values))


async def mark_once(case_id: int, column: str, *, older_than_minutes: int | None = None) -> bool:
    """Атомарно поставить отметку времени (например elder_vote_requested_at). False — уже стоит (и не устарела)."""
    col = getattr(CouncilCase, column)
    cond = col.is_(None)
    if older_than_minutes is not None:
        cond = cond | (col <= (utcnow() - timedelta(minutes=older_than_minutes)).replace(tzinfo=None))
    async with get_db() as session:
        res = await session.execute(update(CouncilCase).where(CouncilCase.id == case_id, cond).values({column: utcnow()}))
        return (res.rowcount or 0) == 1
