"""
Суд: голоса судей, подсчёт, решение. Только БД, без Discord.

Решение принимают judges_required судей единогласно. Если срок истёк, а голосов не хватает,
недостающий голос подаёт старейшина (source="elder"), и решение считается по всем поданным голосам
по тем же правилам: все «за» — одобрено, все «против» — отклонено, разошлись — дело к старейшинам.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import delete, select

from src.core.db import get_db, utcnow
from src.core.models import ElderCase, ElderCaseCourtVote
from src.services import cases as case_svc

APPROVED = "approved"
REJECTED = "rejected"
SPLIT = "split"

HUMAN = "human"
AI = "ai"
ELDER = "elder"


def tally_outcome(yes: int, no: int, required: int) -> str | None:
    """Пока голосов меньше required — решения нет; иначе все «за» / все «против» / разошлись."""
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

    @property
    def elder_voted(self) -> bool:
        return any(v.source == ELDER for v in self.votes)

    @property
    def judge_votes(self) -> int:
        return sum(1 for v in self.votes if v.source != ELDER)


async def _case(case_id: int) -> ElderCase | None:
    return await case_svc.get_case_by_id(case_id)


async def is_case_pending(case_id: int) -> bool:
    case = await _case(case_id)
    return bool(case and case.stage == case_svc.IN_COURT)


async def record_vote(
    guild_id: int,
    case_id: int,
    judge_id: int,
    vote: str,
    *,
    message_id: int | None = None,
    source: str = HUMAN,
    reasoning: str | None = None,
) -> bool:
    """
    Записать (или заменить) голос. False — дело не в суде, голос некорректен или срок истёк
    (после срока голос принимается только от старейшины).
    """
    if vote not in ("yes", "no"):
        return False
    case = await _case(case_id)
    if case is None or case.stage != case_svc.IN_COURT:
        return False
    if source != ELDER and case_svc.is_deadline_passed(case):
        return False
    now = utcnow()
    async with get_db() as session:
        existing = (await session.execute(
            select(ElderCaseCourtVote).where(ElderCaseCourtVote.case_id == case_id, ElderCaseCourtVote.judge_id == judge_id)
        )).scalars().first()
        if existing:
            existing.vote, existing.message_id, existing.voted_at = vote, message_id, now
            existing.source, existing.reasoning = source, reasoning
        else:
            session.add(ElderCaseCourtVote(
                case_id=case_id, guild_id=guild_id, judge_id=judge_id, vote=vote,
                message_id=message_id, voted_at=now, source=source, reasoning=reasoning,
            ))
    await case_svc.add_event(case, "vote", actor_id=judge_id,
                             actor_kind={HUMAN: "judge", AI: "ai_judge", ELDER: "elder"}.get(source, source),
                             details={"vote": vote})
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
    """
    Подсчёт. Если старейшина уже проголосовал (срок истёк), решение — по всем поданным голосам.
    """
    votes = await get_votes(case_id)
    yes = sum(1 for v in votes if v.vote == "yes")
    no = sum(1 for v in votes if v.vote == "no")
    t = Tally(yes=yes, no=no, votes=votes)
    effective_required = len(votes) if t.elder_voted else required
    t.outcome = tally_outcome(yes, no, effective_required)
    return t


async def finalize(case_id: int, outcome: str, *, summary: str | None = None) -> bool:
    """Зафиксировать решение суда (атомарно). split — дело уходит к старейшинам (стадия returned)."""
    now = utcnow()
    details = {"outcome": outcome, "votes": summary}
    if outcome == APPROVED:
        return await case_svc.transition(case_id, case_svc.COURT_APPROVED, event="court_decision", details=details,
                                         court_decided_at=now, court_result=APPROVED)
    if outcome == REJECTED:
        return await case_svc.transition(case_id, case_svc.COURT_REJECTED, event="court_decision", details=details,
                                         court_decided_at=now, court_result=REJECTED)
    reason = f"Судьи разошлись во мнениях ({summary})." if summary else "Судьи разошлись во мнениях."
    return await case_svc.transition(case_id, case_svc.RETURNED, event="court_split", details=details,
                                     court_decided_at=now, court_result=SPLIT,
                                     returned_to_elder_at=now, returned_to_elder_reason=reason)


async def reset_for_retrial(case_id: int) -> None:
    """Повторное рассмотрение: голоса и прежнее решение суда сбрасываются; стадию меняет отправка в суд."""
    async with get_db() as session:
        await session.execute(delete(ElderCaseCourtVote).where(ElderCaseCourtVote.case_id == case_id))
        case = (await session.execute(select(ElderCase).where(ElderCase.id == case_id))).scalars().first()
        if case is None:
            return
        case.returned_to_court_count = (case.returned_to_court_count or 0) + 1
        case.court_decided_at = None
        case.court_result = None
        case.court_deadline_expired_at = None
        case.deadline_escalation_at = None
        case.returned_to_elder_at = None
        case.returned_to_elder_reason = None
        case.returned_decision = None
        case.returned_decided_at = None
        case.returned_reasoning = None
        case.court_message_id = None
        case.last_reminder_at = None
        case.sent_to_council_at = None
