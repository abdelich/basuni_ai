"""
Суд в канцелярии: отправка дел, голоса (люди, ИИ-судьи, старейшина), решение, сроки, напоминания.

Срок истёк, а голосов не хватает → недостающий голос подаёт старейшина (событие ELDER_VOTE_REQUESTED),
дальше решение по обычным правилам: все «за» — одобрено, все «против» — отклонено, разошлись — к старейшинам.
"""
from __future__ import annotations

import logging
import random
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import update

from src.core.db import as_utc, get_db, utcnow
from src.core.discord_guild import has_role, resolve_member
from src.core.models import ElderCase, ElderCaseCourtVote
from src.core.runtime import CASE_SENT_TO_COURT, ELDER_VOTE_REQUESTED, RETURNED_CASE_DECISION_REQUESTED, bus, own_bot_ids
from src.core.votes import extract_case_number, parse_vote
from src.services.rules import RETURNED_DECISION_LABELS, ReturnedDecision, check_returned_decision
from src.services import cases as case_svc
from src.services import court as court_svc
from src.services.journal import log_event

if TYPE_CHECKING:
    from src.office import Office

logger = logging.getLogger("basuni.office.court")

SOURCE_LABELS = {court_svc.AI: " (ИИ)", court_svc.ELDER: " (старейшина вместо отсутствующего судьи)"}


class CourtProcess:
    def __init__(self, office: "Office") -> None:
        self.office = office

    # --- Конфиг ---
    @property
    def settings(self):
        return self.office.config.court_settings()

    @property
    def channel_id(self) -> int | None:
        return self.office.ch("court")

    def _role_id(self, key: str) -> int:
        return int(self.office.config.role_ids().get(key) or 0)

    def human_members_with_role(self, guild: Any, key: str) -> list[Any]:
        rid = self._role_id(key)
        role = guild.get_role(rid) if (guild and rid) else None
        return [m for m in (role.members if role else []) if not getattr(m, "bot", False)]

    def mentions(self, guild: Any, key: str) -> str:
        return " ".join(f"<@{m.id}>" for m in self.human_members_with_role(guild, key))

    def _name(self, guild: Any, user_id: int, source: str | None = None) -> str:
        if source == court_svc.ELDER:
            return "Старейшина"
        member = guild.get_member(user_id) if guild else None
        return getattr(member, "display_name", None) or f"<@{user_id}>"

    async def vote_summary(self, guild: Any, votes: list[Any]) -> str:
        if not votes:
            return "голосов нет"
        return "; ".join(
            f"{self._name(guild, v.judge_id, v.source)}{SOURCE_LABELS.get(v.source or '', '') if v.source != court_svc.ELDER else ''}: "
            f"{'за' if v.vote == 'yes' else 'против'}"
            for v in votes
        )

    def jump_url(self, guild_id: int, message_id: int | None) -> str:
        if not self.channel_id or not message_id:
            return ""
        return f"https://discord.com/channels/{guild_id}/{self.channel_id}/{message_id}"

    # --- Отправка в суд ---
    async def send_to_court(self, case: ElderCase, *, note: str | None = None, actor_id: int | None = None) -> bool:
        """Старейшина передаёт дело в суд: сообщение с упоминанием судей, стадия in_court, срок, событие для ИИ-судей."""
        if not case_svc.can_transition(case.stage, case_svc.IN_COURT):
            logger.error("Дело №%s на стадии %s нельзя отправить в суд", case_svc.case_number(case), case.stage)
            return False
        guild = self.office.guild()
        minutes = self.settings.deadline_minutes
        now = utcnow()
        due = now + timedelta(minutes=minutes)
        n = case_svc.case_number(case)
        mentions = self.mentions(guild, "judge")
        header = (
            (f"{mentions}\n" if mentions else "")
            + f"**Дело №{n}** — {case_svc.type_label(case.case_type)}. Обратился: <@{case.author_id}>.\n"
            + (f"{note}\n" if note else "")
            + (f"Старейшина: одобрено к рассмотрению судом. {case.elder_reasoning}\n" if case.elder_reasoning and not note else "")
            + f"Срок суда: {case_svc.format_duration(minutes * 60)} (до {due:%d.%m %H:%M} UTC).\n"
            + "**Судьи, проголосуйте ответом на это сообщение: «за» или «против».**"
        )
        body = "**Суть обращения:**\n" + (case.initial_content or "—")
        sent = await self.office.gateway.send("elder", self.channel_id, header + "\n\n" + body)
        if not sent:
            logger.error("Канал суда недоступен — дело №%s не отправлено", n)
            return False
        ok = await case_svc.transition(
            case.id, case_svc.IN_COURT, event="sent_to_court", actor_id=actor_id, actor_kind="elder", details=note,
            sent_to_court_at=now, court_message_id=sent[0].id, court_deadline_minutes=minutes, court_deadline_hours=None,
            court_deadline_expired_at=None, deadline_escalation_at=None,
            sent_to_court_content=((note + "\n") if note else "") + (case.initial_content or "")[:8000],
        )
        if not ok:
            logger.error("Дело №%s: стадия изменилась во время отправки в суд", n)
            return False
        logger.info("Дело №%s передано в суд, срок %s мин", n, minutes)
        bus.publish(CASE_SENT_TO_COURT, guild_id=case.guild_id, case_id=case.id)
        return True

    # --- Голоса ---
    async def submit_vote(self, guild_id: int, case_id: int, voter_id: int, vote: str, *, source: str,
                          reasoning: str | None = None, message_id: int | None = None) -> bool:
        return await court_svc.record_vote(guild_id, case_id, voter_id, vote, source=source, reasoning=reasoning, message_id=message_id)

    async def record_elder_vote(self, guild_id: int, case_id: int, vote: str, reasoning: str) -> str:
        """Голос старейшины вместо отсутствующего судьи (только после истечения срока)."""
        case = await case_svc.get_case(guild_id, case_id)
        if case is None or case.stage != case_svc.IN_COURT:
            return "Дело уже не в суде — голос не нужен."
        if not case_svc.is_deadline_passed(case):
            return "Срок суда ещё не истёк — голос старейшины не нужен."
        t = await court_svc.tally(case_id, self.settings.judges_required)
        if t.elder_voted:
            return "Старейшина уже проголосовал по этому делу."
        elder_id = (own_bot_ids("elder") or [0])[0]
        if not await self.submit_vote(guild_id, case_id, elder_id, vote, source=court_svc.ELDER, reasoning=reasoning):
            return "Голос не принят."
        n = case_svc.case_number(case)
        await self.office.gateway.send(
            "elder", self.channel_id,
            f"**Старейшина по делу №{n}** (вместо отсутствующего судьи — срок суда истёк): {reasoning}\n"
            f"**Голос: {'За' if vote == 'yes' else 'Против'}**",
            reply_to=case.court_message_id,
        )
        await self.evaluate(guild_id, case_id)
        return f"Голос старейшины по делу №{n} учтён."

    async def evaluate(self, guild_id: int, case_id: int, decisive_message: Any = None) -> None:
        """Проверить, принято ли решение суда, и выполнить последствия."""
        t = await court_svc.tally(case_id, self.settings.judges_required)
        if t.outcome is None:
            return
        guild = self.office.guild()
        summary = await self.vote_summary(guild, t.votes)
        if not await court_svc.finalize(case_id, t.outcome, summary=summary):
            return  # решение уже зафиксировал другой обработчик
        case = await case_svc.get_case(guild_id, case_id)
        if case is None:
            return
        n = case_svc.case_number(case)
        if decisive_message is not None:
            await self._react(decisive_message, self._random_reaction(guild))
        await log_event(guild_id, self.channel_id or 0, None, None, "court_decision",
                        f"Дело №{n}: {t.outcome}. Голоса: {summary}", {"case_id": case_id}, legitimacy="approved")
        elder_note = "\n_Решение принято с голосом старейшины вместо отсутствующего судьи (срок суда истёк)._" if t.elder_voted else ""
        if t.outcome in (court_svc.APPROVED, court_svc.REJECTED):
            article = await self.office.precedents.publish(case, t.outcome, t.votes)
            elder_note += f"\nПрецедент: **Статья №{article}** в канале судебных прецедентов." if article else ""
        if t.outcome == court_svc.APPROVED:
            await self.post_court_decision(f"**Решение суда по делу №{n}: одобрено.**\nГолоса: {summary}.{elder_note}")
            if self.settings.on_approved == "send_to_council":
                await self.office.council.accept_from_elder(case, basis=f"решение суда — одобрено (голоса: {summary}).")
            else:
                await case_svc.transition(case.id, case_svc.CLOSED, event="closed", details="решение суда опубликовано без исполнения")
        elif t.outcome == court_svc.REJECTED:
            await self.post_court_decision(f"**Решение суда по делу №{n}: отклонено.** Дело закрыто.\nГолоса: {summary}.{elder_note}")
        else:
            await self.post_court_decision(f"**По делу №{n} судьи разошлись.** Дело возвращено старейшинам.\nГолоса: {summary}.{elder_note}")
            await self.handle_returned_case(guild_id, case_id, case.returned_to_elder_reason or "Судьи разошлись во мнениях.")

    async def post_court_decision(self, text: str) -> None:
        """Решение суда — в канал решений суда (если не настроен — в канал решений старейшин)."""
        channel_id = self.office.ch("court_decisions") or self.office.ch("elder_decisions")
        await self.office.gateway.send("court", channel_id, text)

    # --- Возвращённые дела (судьи разошлись) ---
    async def handle_returned_case(self, guild_id: int, case_id: int, reason: str) -> None:
        case = await case_svc.get_case(guild_id, case_id)
        if case is None or case.stage != case_svc.RETURNED or case.returned_decision:
            return
        if self.settings.on_split == "ask_elder" and bus.has_subscribers(RETURNED_CASE_DECISION_REQUESTED):
            await case_svc.update_case(case_id, deadline_escalation_at=utcnow())
            bus.publish(RETURNED_CASE_DECISION_REQUESTED, guild_id=guild_id, case_id=case_id, reason=reason)
            return
        await self.apply_returned_decision(case, ReturnedDecision.SEND_TO_COUNCIL.value,
                                           f"{reason} Решение по умолчанию: передать на исполнение в совет.")

    async def apply_returned_decision(self, case: ElderCase, decision: str, reasoning: str, actor_id: int | None = None) -> str:
        """Решение старейшин по возвращённому делу + все последствия. Возвращает текст для модели."""
        n = case_svc.case_number(case)
        if case.stage != case_svc.RETURNED or case.returned_decision:
            return f"Дело №{n} не ожидает решения старейшин (оно не возвращалось из суда или решение уже принято)."
        problem = check_returned_decision(decision, case.returned_to_court_count or 0)
        if problem:
            return problem
        reasoning = (reasoning or "").strip() or "без обоснования"
        await case_svc.update_case(case.id, returned_decision=decision, returned_decided_at=utcnow(), returned_reasoning=reasoning)
        await case_svc.add_event(case, "returned_decision", actor_id=actor_id, actor_kind="elder", details={"decision": decision})
        await self.office.post_elder_decision(
            f"**По делу №{n}:** решение старейшин по возвращённому делу — **{RETURNED_DECISION_LABELS[decision]}**.\n"
            f"По причине: {reasoning}"
        )
        fresh = await case_svc.get_case(case.guild_id, case.id)
        if decision == ReturnedDecision.SEND_TO_COUNCIL.value:
            ok = await self.office.council.accept_from_elder(fresh, basis=f"решение старейшин по возвращённому делу. {reasoning}")
            return f"Решение опубликовано, дело №{n} {'передано в совет' if ok else 'НЕ передано в совет (канал не найден)'}."
        if decision == ReturnedDecision.RETURN_TO_COURT.value:
            await court_svc.reset_for_retrial(case.id)
            fresh = await case_svc.get_case(case.guild_id, case.id)
            ok = bool(fresh) and await self.send_to_court(
                fresh, note=f"⚠️ Дело возвращено старейшинами в суд повторно. Причина: {reasoning}", actor_id=actor_id)
            return f"Решение опубликовано, дело №{n} {'повторно передано в суд с новым сроком' if ok else 'НЕ отправлено в суд (канал не найден)'}."
        await case_svc.transition(case.id, case_svc.CLOSED, event="closed", actor_id=actor_id, actor_kind="elder", details=reasoning)
        return f"Решение опубликовано, дело №{n} закрыто."

    # --- Сроки и напоминания ---
    async def check_deadlines(self) -> None:
        """Срок истёк — объявить и запросить голос старейшины (повторно, если он не ответил)."""
        guild_id = self.office.guild_id
        now = utcnow()
        retry = timedelta(minutes=self.settings.elder_vote_retry_minutes)
        for case in await case_svc.pending_court_cases(guild_id):
            if not case_svc.is_deadline_passed(case, now):
                continue
            t = await court_svc.tally(case.id, self.settings.judges_required)
            if t.elder_voted:
                await self.evaluate(guild_id, case.id)
                continue
            n = case_svc.case_number(case)
            if await self._mark_expired(case.id, now):
                await case_svc.add_event(case, "deadline_expired", details={"judge_votes": t.judge_votes})
                await self.office.gateway.send(
                    "court", self.channel_id,
                    f"**По делу №{n} срок суда истёк.** Голосов судей: {t.judge_votes} из {self.settings.judges_required}. "
                    "Недостающий голос подаёт старейшина; решение — по обычным правилам (единогласно).",
                    reply_to=case.court_message_id,
                )
            last = as_utc(case.deadline_escalation_at)
            if last is not None and now - last < retry:
                continue
            await case_svc.update_case(case.id, deadline_escalation_at=now)
            if not bus.has_subscribers(ELDER_VOTE_REQUESTED):
                logger.warning("Дело №%s: срок истёк, но бот-старейшина не запущен — голос старейшины некому подать", n)
                continue
            logger.info("Дело №%s: срок истёк — запрашиваю голос старейшины", n)
            bus.publish(ELDER_VOTE_REQUESTED, guild_id=guild_id, body="court", case_id=case.id)

    async def _mark_expired(self, case_id: int, now) -> bool:
        async with get_db() as session:
            res = await session.execute(
                update(ElderCase).where(ElderCase.id == case_id, ElderCase.court_deadline_expired_at.is_(None))
                .values(court_deadline_expired_at=now)
            )
            return (res.rowcount or 0) == 1

    async def retry_returned(self) -> None:
        """Дело вернулось к старейшинам, но решение не принято (бот перезапускался / модель не ответила)."""
        guild_id = self.office.guild_id
        now = utcnow()
        retry = timedelta(minutes=self.settings.elder_vote_retry_minutes)
        for case in await case_svc.cases_awaiting_elder(guild_id):
            last = as_utc(case.deadline_escalation_at) or as_utc(case.returned_to_elder_at)
            if last and now - last >= retry:
                await self.handle_returned_case(guild_id, case.id, case.returned_to_elder_reason or "дело возвращено")

    async def remind_judges(self) -> None:
        guild_id = self.office.guild_id
        guild = self.office.guild()
        if guild is None or not self.channel_id:
            return
        judges = self.human_members_with_role(guild, "judge")
        if not judges:
            return
        interval = timedelta(minutes=self.settings.reminder_interval_minutes)
        now = utcnow()
        for case in await case_svc.pending_court_cases(guild_id):
            if case_svc.is_deadline_passed(case, now):
                continue
            last = as_utc(case.last_reminder_at) or as_utc(case.sent_to_court_at)
            if last and now - last < interval:
                continue
            await self.remind_case(guild, case, now=now)

    async def waiting_judges(self, guild: Any, case: ElderCase) -> list[Any]:
        """Судьи-люди, которые ещё не проголосовали по делу."""
        voted = {v.judge_id for v in await court_svc.get_votes(case.id)}
        return [j for j in self.human_members_with_role(guild, "judge") if j.id not in voted]

    async def remind_case(self, guild: Any, case: ElderCase, *, now: Any = None, asked_by: int | None = None) -> list[Any]:
        """Напомнить судьям, которые не проголосовали, — с упоминанием. Возвращает, кому напомнили."""
        now = now or utcnow()
        votes = await court_svc.get_votes(case.id)
        waiting = await self.waiting_judges(guild, case)
        if not waiting or len(votes) >= self.settings.judges_required or not self.channel_id:
            return []
        n = case_svc.case_number(case)
        link = self.jump_url(guild.id, case.court_message_id)
        gist = (case.initial_content or "—").strip()
        gist = gist[:250] + ("…" if len(gist) > 250 else "")
        text = (
            f"**Напоминание по делу №{n}** ({case_svc.deadline_text(case, now)})"
            + (f", просит <@{asked_by}>" if asked_by else "") + f". Суть: {gist}\n"
            f"Уже проголосовали: {await self.vote_summary(guild, votes) if votes else 'никто'}.\n"
            f"Ждём голос: {' '.join(f'<@{j.id}>' for j in waiting)}. "
            f"Ответьте на сообщение с делом{(' ' + link) if link else ''}: «за» или «против»."
        )
        await self.office.gateway.send("court", self.channel_id, text)
        await case_svc.update_case(case.id, last_reminder_at=now)
        return waiting

    # --- Голоса живых судей в канале суда ---
    async def _case_for_vote(self, message: Any, guild_id: int) -> ElderCase | None:
        """Дело, к которому относится голос: ответ на сообщение дела → номер в тексте → единственное дело в суде."""
        pending = await case_svc.pending_court_cases(guild_id)
        if not pending:
            return None
        ref = getattr(message, "reference", None)
        ref_id = getattr(ref, "message_id", None) if ref else None
        if ref_id:
            for case in pending:
                if case.court_message_id == ref_id:
                    return case
            resolved = getattr(ref, "resolved", None)
            ref_number = extract_case_number(getattr(resolved, "content", "") or "") if resolved else None
            if ref_number is not None:
                for case in pending:
                    if case_svc.case_number(case) == ref_number:
                        return case
        number = extract_case_number(message.content or "")
        if number is not None:
            for case in pending:
                if case_svc.case_number(case) == number:
                    return case
            return None
        return pending[0] if len(pending) == 1 else None

    async def handle_court_message(self, message: Any) -> None:
        """Сообщение человека в канале суда: голос судьи → в БД; голос не-судьи → 👎."""
        guild = message.guild
        vote = parse_vote(message.content or "")
        if vote is None:
            return
        member = await resolve_member(guild, message.author.id)
        if not has_role(member, self._role_id("judge")):
            await self._react(message, "👎")
            await log_event(guild.id, message.channel.id, message.id, message.author.id, "non_judge_vote",
                            "Голосовать в суде вправе только судьи.", None, legitimacy="rejected")
            return
        case = await self._case_for_vote(message, guild.id)
        if case is None:
            await self._react(message, "❓")  # непонятно, к какому делу голос: пусть ответит на сообщение с делом
            return
        content = (message.content or "").strip()
        reasoning = content if len(content) > 12 else None  # развёрнутый голос — обоснование для прецедента
        if not await self.submit_vote(guild.id, case.id, message.author.id, vote, source=court_svc.HUMAN,
                                      reasoning=reasoning, message_id=message.id):
            await self._react(message, "⏰")
            return
        await self._react(message, "🗳️")
        await log_event(guild.id, message.channel.id, message.id, message.author.id, "judge_vote",
                        f"Дело №{case_svc.case_number(case)}: {'за' if vote == 'yes' else 'против'}", None, legitimacy="approved")
        await self.evaluate(guild.id, case.id, decisive_message=message)

    async def catch_up_votes(self) -> None:
        """При старте: голоса, поданные, пока боты были выключены."""
        guild_id = self.office.guild_id
        channel = self.office.gateway.get_channel(self.channel_id, "court")
        guild = self.office.guild()
        if channel is None or guild is None:
            return
        pending = [c for c in await case_svc.pending_court_cases(guild_id) if c.sent_to_court_at]
        if not pending:
            return
        oldest = min(as_utc(c.sent_to_court_at) for c in pending)
        judge_rid = self._role_id("judge")
        touched: set[int] = set()
        try:
            async for msg in channel.history(limit=300, after=oldest, oldest_first=True):
                if getattr(msg.author, "bot", False):
                    continue
                vote = parse_vote(msg.content or "")
                if vote is None:
                    continue
                member = await resolve_member(guild, msg.author.id)
                if not has_role(member, judge_rid):
                    continue
                case = await self._case_for_vote(msg, guild_id)
                if case is None or as_utc(msg.created_at) < as_utc(case.sent_to_court_at):
                    continue
                deadline = case_svc.deadline_at(case)
                if deadline and as_utc(msg.created_at) > deadline:
                    continue  # голос после срока не учитывается
                content = (msg.content or "").strip()
                if await court_svc.has_voted(case.id, msg.author.id):
                    continue
                # Срок мог истечь, пока бот был выключен — голос, поданный вовремя, всё равно учитываем
                async with get_db() as session:
                    session.add(ElderCaseCourtVote(case_id=case.id, guild_id=guild_id, judge_id=msg.author.id, vote=vote,
                                                   message_id=msg.id, voted_at=as_utc(msg.created_at), source=court_svc.HUMAN,
                                                   reasoning=content if len(content) > 12 else None))
                touched.add(case.id)
        except Exception as e:
            logger.warning("Синхронизация голосов суда: %s", e)
        for case_id in touched:
            await self.evaluate(guild_id, case_id)
        if touched:
            logger.info("Синхронизация суда: учтены голоса по делам %s", sorted(touched))

    # --- Реакции ---
    def _random_reaction(self, guild: Any) -> Any:
        emojis = [em for em in getattr(guild, "emojis", []) or [] if getattr(em, "available", True)]
        return random.choice(emojis) if emojis else "⚖️"

    async def _react(self, message: Any, emoji: Any) -> None:
        try:
            await message.add_reaction(emoji)
        except Exception as e:
            logger.debug("Реакция %s не удалась: %s", emoji, e)
