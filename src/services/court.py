"""
Суд: голоса судей (людей и ИИ), подсчёт, фиксация решения, возврат дела старейшинам.

Решение суда фиксируется атомарно (UPDATE ... WHERE court_decided_at IS NULL), поэтому если два бота
одновременно увидят решающий голос, исполнит последствия только один.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import delete, select, update

from src.core.db import get_db, utcnow
from src.core.models import ElderCase, ElderCaseCourtVote

APPROVED = "approved"
REJECTED = "rejected"
SPLIT = "split"


def tally_outcome(yes: int, no: int, required: int) -> str | None:
    """
    Решение суда по голосам. По конституции решение принимают двое судей (required=2):
    все «за» → одобрено, все «против» → отклонено, мнения разошлись → split (дело возвращается старейшинам).
    Пока голосов меньше required — решения нет.
    """
    if yes + no < max(1, required):
        return None
    if no == 0:
        return APPROVED
    if yes == 0:
        return REJECTED
    return SPLIT


@dataclass
class Tally:
    yes: int = 0
    no: int = 0
    votes: list[ElderCaseCourtVote] = field(default_factory=list)
    outcome: str | None = None

    @property
    def judge_ids(self) -> set[int]:
        return {v.judge_id for v in self.votes}


async def is_case_pending(case_id: int) -> bool:
    async with get_db() as session:
        case = (await session.execute(select(ElderCase).where(ElderCase.id == case_id))).scalars().first()
    return bool(case and case.status == "open" and case.sent_to_court_at and not case.court_decided_at
                and not case.returned_to_elder_at)


async def record_vote(
    guild_id: int,
    case_id: int,
    judge_id: int,
    vote: str,
    *,
    message_id: int | None = None,
    source: str = "human",
    reasoning: str | None = None,
) -> bool:
    """Записать (или заменить) голос судьи. False — дело уже не в суде или голос некорректен."""
    if vote not in ("yes", "no"):
        return False
    if not await is_case_pending(case_id):
        return False
    now = utcnow()
    async with get_db() as session:
        existing = (await session.execute(
            select(ElderCaseCourtVote).where(ElderCaseCourtVote.case_id == case_id, ElderCaseCourtVote.judge_id == judge_id)
        )).scalars().first()
        if existing:
            existing.vote = vote
            existing.message_id = message_id
            existing.voted_at = now
            existing.source = source
            existing.reasoning = reasoning
        else:
            session.add(ElderCaseCourtVote(
                case_id=case_id, guild_id=guild_id, judge_id=judge_id, vote=vote,
                message_id=message_id, voted_at=now, source=source, reasoning=reasoning,
            ))
    return True


async def get_votes(case_id: int) -> list[ElderCaseCourtVote]:
    async with get_db() as session:
        return list((await session.execute(
            select(ElderCaseCourtVote).where(ElderCaseCourtVote.case_id == case_id).order_by(ElderCaseCourtVote.voted_at.asc())
        )).scalars().all())


async def has_voted(case_id: int, judge_id: int) -> bool:
    async with get_db() as session:
        return (await session.execute(
            select(ElderCaseCourtVote.id).where(ElderCaseCourtVote.case_id == case_id, ElderCaseCourtVote.judge_id == judge_id)
        )).first() is not None


async def tally(case_id: int, required: int) -> Tally:
    votes = await get_votes(case_id)
    yes = sum(1 for v in votes if v.vote == "yes")
    no = sum(1 for v in votes if v.vote == "no")
    return Tally(yes=yes, no=no, votes=votes, outcome=tally_outcome(yes, no, required))


async def finalize(case_id: int, outcome: str) -> bool:
    """Зафиксировать решение суда. True — именно этот вызов зафиксировал (остальные получат False)."""
    now = utcnow()
    values: dict = {"court_decided_at": now, "court_result": outcome}
    if outcome == REJECTED:
        values["status"] = "closed"
    async with get_db() as session:
        res = await session.execute(
            update(ElderCase).where(ElderCase.id == case_id, ElderCase.court_decided_at.is_(None)).values(**values)
        )
        return (res.rowcount or 0) == 1


async def return_to_elder(case_id: int, reason: str, *, deadline_expired: bool = False) -> bool:
    """Вернуть дело старейшинам (судьи разошлись / срок истёк). True — если вернул именно этот вызов."""
    now = utcnow()
    values: dict = {"returned_to_elder_at": now, "returned_to_elder_reason": reason}
    if deadline_expired:
        values.update(court_deadline_expired_at=now, deadline_escalation_at=now)
    async with get_db() as session:
        res = await session.execute(
            update(ElderCase).where(ElderCase.id == case_id, ElderCase.returned_to_elder_at.is_(None)).values(**values)
        )
        return (res.rowcount or 0) == 1


async def reset_for_retrial(case_id: int) -> None:
    """Дело возвращено в суд повторно: голоса и решение сбрасываются, срок начнётся заново при отправке."""
    async with get_db() as session:
        await session.execute(delete(ElderCaseCourtVote).where(ElderCaseCourtVote.case_id == case_id))
        case = (await session.execute(select(ElderCase).where(ElderCase.id == case_id))).scalars().first()
        if case is None:
            return
        case.court_decided_at = None
        case.court_result = None
        case.court_deadline_expired_at = None
        case.deadline_escalation_at = None
        case.returned_to_elder_at = None
        case.returned_to_elder_reason = None
        # Решение «вернуть в суд» уже опубликовано; счётчик returned_to_court_count помнит, что возврат был
        case.returned_decision = None
        case.returned_decided_at = None
        case.last_reminder_at = None
        case.returned_to_court_count = (case.returned_to_court_count or 0) + 1
