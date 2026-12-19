"""
Апелляции в канцелярии: приём (проверка допустимости кодом), запрос решения старейшины, исполнение решения.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from src.core.db import as_utc, utcnow
from src.core.runtime import APPEAL_FILED, bus
from src.services import appeals as appeals_svc
from src.services import cases as case_svc
from src.services import court as court_svc

if TYPE_CHECKING:
    from src.office import Office

logger = logging.getLogger("basuni.office.appeals")

RETRY_MINUTES = 10


class AppealProcess:
    def __init__(self, office: "Office") -> None:
        self.office = office

    async def file(self, guild_id: int, case_number: Any, appellant_id: int, grounds: str) -> str:
        """Подать апелляцию. Возвращает текст для старейшины/гражданина."""
        grounds = (grounds or "").strip()
        if len(grounds) < 10:
            return "Укажи доводы апелляции: какое нарушение процедуры суда допущено (срок, кворум, конфликт интересов, кто голосовал)."
        case = await case_svc.get_case_by_number(guild_id, case_number)
        existing = await appeals_svc.appeal_for_case(case.id) if case else None
        problem = appeals_svc.admissibility_problem(case, existing, self.office.config.appeal_settings().window_hours)
        if problem:
            return f"Апелляция не принята: {problem}"
        appeal = await appeals_svc.file(case, appellant_id, grounds)
        if appeal is None:
            return f"Апелляция по делу №{case_svc.case_number(case)} уже подана."
        n = case_svc.case_number(case)
        await self.office.post_elder_decision(
            f"**Апелляция по делу №{n}** от <@{appellant_id}> принята к рассмотрению старейшинами.\nДоводы: {grounds[:1500]}"
        )
        if bus.has_subscribers(APPEAL_FILED):
            bus.publish(APPEAL_FILED, guild_id=guild_id, appeal_id=appeal.id)
        else:
            logger.warning("Апелляция по делу №%s подана, но бот-старейшина не запущен", n)
        return (f"Апелляция по делу №{n} зарегистрирована. Старейшины проверят процедуру суда и опубликуют решение "
                "в канале решений. Сообщи гражданину коротко своими словами.")

    async def facts(self, appeal_id: int) -> tuple[Any, Any, dict[str, Any]] | None:
        appeal = await appeals_svc.get_appeal(appeal_id)
        if appeal is None:
            return None
        case = await case_svc.get_case_by_id(appeal.case_id)
        if case is None:
            return None
        guild = self.office.guild()
        judge_rid = int(self.office.config.role_ids().get("judge") or 0)
        role = guild.get_role(judge_rid) if (guild is not None and judge_rid) else None
        judge_ids = {m.id for m in role.members} if role is not None else None
        facts = await appeals_svc.procedural_facts(case, self.office.config.court_settings().judges_required, judge_ids)
        return appeal, case, facts

    async def decide(self, appeal_id: int, decision: str, reasoning: str, actor_id: int | None = None) -> str:
        appeal = await appeals_svc.get_appeal(appeal_id)
        if appeal is None:
            return "Апелляция не найдена."
        case = await case_svc.get_case_by_id(appeal.case_id)
        if case is None:
            return "Дело не найдено."
        if appeal.decided_at is not None:
            return "По этой апелляции решение уже принято."
        problem = appeals_svc.decision_problem(case, decision)
        if problem:
            return problem
        reasoning = (reasoning or "").strip() or "без обоснования"
        if not await appeals_svc.decide(appeal_id, decision, reasoning):
            return "По этой апелляции решение уже принято."
        n = case_svc.case_number(case)
        await case_svc.add_event(case, "appeal_decided", actor_id=actor_id, actor_kind="elder", details={"decision": decision})
        await self.office.post_elder_decision(
            f"**Решение старейшин по апелляции (дело №{n}):** {appeals_svc.DECISION_LABELS[decision]}.\nПо причине: {reasoning}"
        )
        if decision == appeals_svc.RETURN:
            await court_svc.reset_for_retrial(case.id)
            fresh = await case_svc.get_case_by_id(case.id)
            ok = await self.office.court.send_to_court(
                fresh, note=f"⚠️ Дело возвращено в суд по апелляции (однократно). Нарушение: {reasoning}", actor_id=actor_id)
            return f"Решение опубликовано; дело №{n} {'возвращено в суд с новым сроком' if ok else 'НЕ отправлено в суд (канал недоступен)'}."
        if decision == appeals_svc.SEND:
            ok = await self.office.council.accept_from_elder(case, basis=f"апелляция рассмотрена, процесс суда корректен. {reasoning}",
                                                             actor_id=actor_id)
            return f"Решение опубликовано; дело №{n} {'передано в совет' if ok else 'НЕ передано в совет'}."
        return f"Решение опубликовано; решение суда по делу №{n} остаётся в силе."

    async def retry_undecided(self) -> None:
        now = utcnow()
        for appeal in await appeals_svc.undecided(self.office.guild_id):
            last = as_utc(appeal.decision_requested_at) or as_utc(appeal.filed_at)
            if last and now - last >= timedelta(minutes=RETRY_MINUTES) and bus.has_subscribers(APPEAL_FILED):
                await appeals_svc.mark_requested(appeal.id)
                bus.publish(APPEAL_FILED, guild_id=appeal.guild_id, appeal_id=appeal.id)
