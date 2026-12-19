"""
Апелляции по процедуре суда (конституция, ст. IV). Только БД, без Discord.

Апелляцию подаёт гражданин с ПМЖ на решённое судом дело в течение appeals.window_hours.
Старейшины проверяют только процедуру (срок, кворум, конфликт интересов, кто голосовал) и выносят одно из решений:
confirm_process — процесс корректен, решение суда в силе;
return_to_court — однократно вернуть дело в суд с указанием нарушения;
send_to_council — процесс корректен, решение суда (одобрено) передаётся на исполнение.
По одному делу старейшины вмешиваются один раз.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from src.core.db import as_utc, get_db, utcnow
from src.core.models import CaseAppeal, ElderCase
from src.services import cases as case_svc
from src.services import court as court_svc

CONFIRM = "confirm_process"
RETURN = "return_to_court"
SEND = "send_to_council"
DECISIONS = (CONFIRM, RETURN, SEND)
DECISION_LABELS = {
    CONFIRM: "процесс суда корректен, решение суда остаётся в силе",
    RETURN: "дело возвращается в суд на повторное рассмотрение",
    SEND: "процесс корректен, решение суда передаётся на исполнение в совет",
}
# Конституция: срок рассмотрения дела судом — не более 16 часов
MAX_COURT_DEADLINE_MINUTES = 16 * 60


async def get_appeal(appeal_id: int) -> CaseAppeal | None:
    async with get_db() as session:
        return (await session.execute(select(CaseAppeal).where(CaseAppeal.id == appeal_id))).scalars().first()


async def appeal_for_case(case_id: int) -> CaseAppeal | None:
    async with get_db() as session:
        return (await session.execute(select(CaseAppeal).where(CaseAppeal.case_id == case_id))).scalars().first()


async def undecided(guild_id: int) -> list[CaseAppeal]:
    async with get_db() as session:
        return list((await session.execute(
            select(CaseAppeal).where(CaseAppeal.guild_id == guild_id, CaseAppeal.decided_at.is_(None)).order_by(CaseAppeal.id.asc())
        )).scalars().all())


def admissibility_problem(case: ElderCase | None, existing: CaseAppeal | None, window_hours: int, now=None) -> str | None:
    """None — апелляцию можно принять; иначе причина отказа (формальная)."""
    if case is None:
        return "Дело не найдено."
    n = case_svc.case_number(case)
    if case.stage == case_svc.IN_COURT:
        return f"Дело №{n} ещё в суде: апелляция по процедуре подаётся после решения суда."
    if case.stage in (case_svc.ACCEPTED, case_svc.RETURNED) or case.court_result not in (court_svc.APPROVED, court_svc.REJECTED):
        return f"По делу №{n} нет решения суда, которое можно обжаловать (судьи разошлись — дело и так у старейшин)."
    if existing is not None:
        return f"Апелляция по делу №{n} уже подана" + (" и рассмотрена." if existing.decided_at else " и рассматривается.")
    if case.returned_decision or (case.returned_to_court_count or 0) >= 1:
        return f"Старейшины уже вмешивались в дело №{n}. Повторное вмешательство запрещено (ст. IV)."
    decided = as_utc(case.court_decided_at)
    if decided and (now or utcnow()) - decided > timedelta(hours=window_hours):
        return f"Срок подачи апелляции по делу №{n} истёк ({window_hours} ч после решения суда)."
    return None


async def file(case: ElderCase, appellant_id: int, grounds: str) -> CaseAppeal | None:
    """Зарегистрировать апелляцию (None — по делу уже есть апелляция)."""
    try:
        async with get_db() as session:
            appeal = CaseAppeal(guild_id=case.guild_id, case_id=case.id, appellant_id=appellant_id,
                                grounds=(grounds or "").strip()[:4000], filed_at=utcnow(), decision_requested_at=utcnow())
            session.add(appeal)
            await session.flush()
            await session.refresh(appeal)
    except IntegrityError:
        return None
    await case_svc.add_event(case, "appeal_filed", actor_id=appellant_id, actor_kind="citizen", details=grounds[:500])
    return appeal


async def decide(appeal_id: int, decision: str, reasoning: str) -> bool:
    """Зафиксировать решение (атомарно, один раз)."""
    async with get_db() as session:
        res = await session.execute(
            update(CaseAppeal).where(CaseAppeal.id == appeal_id, CaseAppeal.decided_at.is_(None))
            .values(decision=decision, reasoning=reasoning, decided_at=utcnow())
        )
        return (res.rowcount or 0) == 1


async def mark_requested(appeal_id: int) -> None:
    async with get_db() as session:
        await session.execute(update(CaseAppeal).where(CaseAppeal.id == appeal_id).values(decision_requested_at=utcnow()))


def decision_problem(case: ElderCase, decision: str) -> str | None:
    """Допустимо ли решение по апелляции для текущей стадии дела."""
    if decision not in DECISIONS:
        return f"Решение: {', '.join(DECISIONS)}."
    n = case_svc.case_number(case)
    if decision == RETURN:
        if (case.returned_to_court_count or 0) >= 1:
            return f"Дело №{n} уже возвращалось в суд старейшинами — повторно нельзя."
        if case.stage in (case_svc.IN_COUNCIL, case_svc.EXECUTED):
            return f"Дело №{n} уже исполняется или исполнено советом — вернуть его в суд нельзя."
    if decision == SEND:
        if case.court_result != court_svc.APPROVED:
            return f"Суд не одобрил дело №{n} — передавать в совет нечего."
        if case.stage != case_svc.CLOSED and case.stage != case_svc.COURT_APPROVED:
            return f"Дело №{n} уже передано в совет или закрыто иначе."
    return None


async def procedural_facts(case: ElderCase, required_judges: int, judge_role_member_ids: set[int] | None = None) -> dict[str, Any]:
    """Факты процедуры суда, которые проверяет старейшина. Считаются кодом, а не моделью."""
    votes = await court_svc.get_votes(case.id)
    events = await case_svc.history(case.id)
    sent = as_utc(case.sent_to_court_at)
    decided = as_utc(case.court_decided_at)
    deadline = case_svc.deadline_for(case)
    judge_votes = [v for v in votes if v.source != court_svc.ELDER]
    facts: dict[str, Any] = {
        "case_number": case_svc.case_number(case),
        "court_result": case.court_result,
        "deadline_minutes": int(deadline.total_seconds() // 60),
        "deadline_within_constitution": deadline.total_seconds() <= MAX_COURT_DEADLINE_MINUTES * 60,
        "decided_in_time": bool(sent and decided and decided - sent <= deadline),
        "decided_after_minutes": int((decided - sent).total_seconds() // 60) if sent and decided else None,
        "judges_required": required_judges,
        "judge_votes": len(judge_votes),
        "elder_voted_instead_of_absent_judge": any(v.source == court_svc.ELDER for v in votes),
        "votes": [{"voter_id": v.judge_id, "source": v.source, "vote": v.vote, "reasoning": (v.reasoning or "")[:200]} for v in votes],
        "petitioner_voted_as_judge": any(v.judge_id == case.author_id for v in judge_votes),
        "judge_mentioned_in_petition": [v.judge_id for v in judge_votes if str(v.judge_id) in (case.initial_content or "")],
        "history": [f"{e.at:%d.%m %H:%M} {e.event}" for e in events[-12:]],
    }
    if judge_role_member_ids is not None:
        facts["human_votes_without_judge_role"] = [
            v.judge_id for v in judge_votes if v.source == court_svc.HUMAN and v.judge_id not in judge_role_member_ids
        ]
    return facts
