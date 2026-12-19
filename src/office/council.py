"""
Совет в канцелярии: приём дел, голосование трёх членов, срок, голос старейшины за пустые места,
решение и запрос исполнения. Само исполнение (план + действия в Discord) — в src/roles/council/executor.py.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from src.core.db import as_utc, utcnow
from src.core.runtime import COUNCIL_CASE_OPENED, COUNCIL_EXECUTION_REQUESTED, ELDER_VOTE_REQUESTED, bus
from src.core.models import CouncilCase, ElderCase
from src.services import cases as case_svc
from src.services import council as council_svc

if TYPE_CHECKING:
    from src.office import Office

logger = logging.getLogger("basuni.office.council")

# Через сколько минут повторно позвать членов совета, не подавших голос (перезапуск, сбой модели)
RENUDGE_MINUTES = 10
# Через сколько минут повторно запросить исполнение одобренного решения, если его никто не взял
EXECUTION_RETRY_MINUTES = 5
# Исполнение дольше этого считается прерванным (бот перезапустился посреди исполнения)
EXECUTION_STALE_MINUTES = 30


class CouncilProcess:
    def __init__(self, office: "Office") -> None:
        self.office = office

    @property
    def settings(self):
        return self.office.config.council_settings()

    # --- Приём дел ---
    async def accept_from_elder(self, case: ElderCase, *, basis: str, actor_id: int | None = None) -> bool:
        """Старейшина передаёт дело на исполнение: пост в council_inbox, стадия in_council, дело совета."""
        n = case_svc.case_number(case)
        if not case_svc.can_transition(case.stage, case_svc.IN_COUNCIL):
            logger.error("Дело №%s на стадии %s нельзя передать в совет", n, case.stage)
            return False
        guild = self.office.guild()
        text = (
            f"**Дело №{n}** — {case_svc.type_label(case.case_type)}. Передаётся на исполнение в совет.\n"
            f"Основание: {basis}\n\n"
            f"**Запрос полностью (как описал обратившийся <@{case.author_id}>):**\n{case.initial_content or '—'}"
        )
        mentions = self.office.court.mentions(guild, "council")
        channel_id = self.office.ch("council_inbox")
        sent = await self.office.gateway.send("elder", channel_id, (f"{mentions}\n" if mentions else "") + text)
        if not sent:
            logger.error("Канал совета недоступен — дело №%s не передано", n)
            return False
        if not await case_svc.transition(case.id, case_svc.IN_COUNCIL, event="sent_to_council", actor_id=actor_id,
                                         actor_kind="elder", details=basis, sent_to_council_at=utcnow()):
            return False
        await self.open_case(case.guild_id, "elder", channel_id, sent[0].id, text, elder_case_id=case.id)
        logger.info("Дело №%s передано в совет", n)
        return True

    async def open_case(self, guild_id: int, source: str, channel_id: int, message_id: int, content: str,
                        elder_case_id: int | None = None) -> CouncilCase | None:
        """Завести дело совета (одно на сообщение-источник) и позвать членов совета."""
        case, created = await council_svc.get_or_create_case(
            guild_id, source, channel_id, message_id, content, elder_case_id=elder_case_id,
            deadline_minutes=self.settings.vote_deadline_minutes,
        )
        if case is None:
            return None
        if created:
            origin = {"elder": "передано старейшиной", "elder_human": "указ старейшины", "court": "решение суда"}.get(source, source)
            ref = ""
            if elder_case_id:
                ec = await case_svc.get_case_by_id(elder_case_id)
                ref = f" (дело №{case_svc.case_number(ec)})" if ec else ""
            await self.office.gateway.send(
                "council", self.office.ch("deliberations"),
                f"**Дело совета №{case.id}**{ref} — {origin}. Члены совета, вынесите позицию: **За** или **Против**. "
                f"Срок: {self.settings.vote_deadline_minutes} мин; не проголосовавших заменит голос старейшины.",
            )
            bus.publish(COUNCIL_CASE_OPENED, guild_id=guild_id, council_case_id=case.id)
        return case

    # --- Голоса ---
    async def record_member_vote(self, guild_id: int, case_id: int, seat: int, vote: str, thoughts: str,
                                 poster: Any = None) -> str:
        """Голос члена совета. poster — бот члена совета (публикует от своего имени)."""
        if not await council_svc.record_vote(guild_id, case_id, seat, vote, thoughts, voter_kind=council_svc.MEMBER):
            return "Голос не принят: дело закрыто или ты уже голосовал."
        text = f"**Член совета {seat}:** {(thoughts or '').strip()[:1500] or '(без комментария)'}\n**Голос: {'За' if vote == 'yes' else 'Против'}**"
        channel_id = self.office.ch("deliberations")
        channel = poster.get_channel(channel_id) if (poster is not None and channel_id) else None
        if channel is not None:
            from src.core.messaging import send_long
            try:
                await send_long(channel, text)
            except Exception:
                logger.exception("Совет: не удалось опубликовать позицию")
        else:
            await self.office.gateway.send("council", channel_id, text)
        await self.evaluate(guild_id, case_id)
        return "Позиция и голос опубликованы."

    async def record_elder_vote(self, guild_id: int, case_id: int, vote: str, reasoning: str) -> str:
        """Старейшина занимает пустые места своим голосом (только после срока и если исход не ясен)."""
        case = await council_svc.get_case(case_id)
        if case is None or case.status != council_svc.OPEN:
            return "Дело совета уже закрыто."
        if not council_svc.is_deadline_passed(case):
            return "Срок голосования совета ещё не истёк."
        t = await council_svc.tally(case_id)
        if t.majority is not None or not t.missing_seats:
            await self.evaluate(guild_id, case_id)
            return "Исход уже ясен — голос старейшины не нужен."
        seats = t.missing_seats
        for seat in seats:
            await council_svc.record_vote(guild_id, case_id, seat, vote, reasoning, voter_kind=council_svc.ELDER)
        await self.office.gateway.send(
            "elder", self.office.ch("deliberations"),
            f"**Старейшина по делу совета №{case_id}** (вместо не проголосовавших: место {', '.join(map(str, seats))}): {reasoning}\n"
            f"**Голос: {'За' if vote == 'yes' else 'Против'}**",
        )
        await self.evaluate(guild_id, case_id)
        return "Голос старейшины учтён."

    async def evaluate(self, guild_id: int, case_id: int) -> None:
        case = await council_svc.get_case(case_id)
        if case is None or case.status != council_svc.OPEN:
            return
        t = await council_svc.tally(case_id)
        if t.missing_seats and not (council_svc.is_deadline_passed(case) and t.majority):
            return
        outcome = t.majority
        if outcome is None or not await council_svc.finalize(case_id, outcome):
            return
        votes = "; ".join(
            f"{'старейшина' if v.voter_kind == council_svc.ELDER else f'член {v.member_index}'}: {'за' if v.vote == 'yes' else 'против'}"
            for v in t.votes
        )
        approved = outcome == council_svc.APPROVED
        await self.office.gateway.send(
            "council", self.office.ch("deliberations"),
            f"═══════════════════════════════\n**Совет постановил по делу №{case_id}: "
            f"{'исполнить' if approved else 'не исполнять'}.** Голоса: {votes}."
            + ("\nРешение приводится в исполнение." if approved else ""),
        )
        if approved:
            await self.request_execution(case)
        elif case.elder_case_id:
            await case_svc.transition(case.elder_case_id, case_svc.COUNCIL_REJECTED, event="council_decision", details=votes)

    # --- Исполнение ---
    async def request_execution(self, case: CouncilCase) -> None:
        await council_svc.update_case(case.id, execution_requested_at=utcnow())
        if not bus.has_subscribers(COUNCIL_EXECUTION_REQUESTED):
            logger.warning("Совет: решение по делу №%s принято, но боты совета не запущены — исполнить некому", case.id)
            return
        bus.publish(COUNCIL_EXECUTION_REQUESTED, guild_id=case.guild_id, council_case_id=case.id)

    async def finish_execution(self, case_id: int, ok: bool, plan: Any, report: str, blog_text: str) -> None:
        if not await council_svc.finish_execution(case_id, ok, plan, report):
            return
        case = await council_svc.get_case(case_id)
        await self.office.gateway.send("council", self.office.ch("execution_blog"), blog_text)
        if case is not None and case.elder_case_id:
            await case_svc.transition(case.elder_case_id, case_svc.EXECUTED if ok else case_svc.EXECUTION_FAILED,
                                      event="council_execution", actor_kind="council", details=report[:1000])

    # --- Сроки и восстановление ---
    async def check_deadlines(self) -> None:
        guild_id = self.office.guild_id
        now = utcnow()
        retry = self.office.config.court_settings().elder_vote_retry_minutes
        for case in await council_svc.cases_with_status(guild_id, council_svc.OPEN):
            t = await council_svc.tally(case.id)
            if not t.missing_seats:
                await self.evaluate(guild_id, case.id)
                continue
            if not council_svc.is_deadline_passed(case, now):
                created = as_utc(case.created_at) or now
                if now - created >= timedelta(minutes=2) and await council_svc.mark_once(
                        case.id, "nudge_2votes_sent_at", older_than_minutes=RENUDGE_MINUTES):
                    bus.publish(COUNCIL_CASE_OPENED, guild_id=guild_id, council_case_id=case.id)
                continue
            if t.majority is not None:
                await self.evaluate(guild_id, case.id)
                continue
            first_time = case.elder_vote_requested_at is None
            if not await council_svc.mark_once(case.id, "elder_vote_requested_at", older_than_minutes=retry):
                continue
            if first_time:
                await self.office.gateway.send(
                    "council", self.office.ch("deliberations"),
                    f"**По делу совета №{case.id} срок голосования истёк.** Не проголосовали: место "
                    f"{', '.join(map(str, t.missing_seats))}. Недостающий голос подаёт старейшина.",
                )
            if not bus.has_subscribers(ELDER_VOTE_REQUESTED):
                logger.warning("Дело совета №%s: срок истёк, но бот-старейшина не запущен", case.id)
                continue
            bus.publish(ELDER_VOTE_REQUESTED, guild_id=guild_id, body="council", case_id=case.id)

    async def retry_execution(self) -> None:
        now = utcnow()
        for case in await council_svc.cases_with_status(self.office.guild_id, council_svc.APPROVED):
            last = as_utc(case.execution_requested_at)
            if last is None or now - last >= timedelta(minutes=EXECUTION_RETRY_MINUTES):
                await self.request_execution(case)
        for case in await council_svc.cases_with_status(self.office.guild_id, council_svc.EXECUTING):
            started = as_utc(case.execution_requested_at)
            if started is not None and now - started >= timedelta(minutes=EXECUTION_STALE_MINUTES):
                # Повторно не исполняем: часть действий могла уже пройти. Отмечаем сбой — дальше решают люди.
                await self.finish_execution(
                    case.id, False, None, "исполнение прервано (перезапуск бота)",
                    f"**Исполнение дела совета №{case.id} прервано** (бот-исполнитель перезапустился). "
                    "Часть действий могла быть выполнена — проверьте вручную.",
                )
