"""
Координатор суда (на стороне старейшины): отправка дел в суд, приём голосов, решение суда,
сроки, напоминания, возврат дел старейшинам и передача в совет.

Всё здесь детерминированно — без LLM. Модель старейшины только принимает решения
(одобрить/отклонить заявку, решение по возвращённому делу), а последствия выполняет этот код.
"""
from __future__ import annotations

import logging
import random
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from src.core.db import as_utc, utcnow
from src.core.discord_guild import has_role, resolve_member
from src.core.messaging import send_long, send_to_channel_id
from src.core.models import ElderCase
from src.core.runtime import CASE_SENT_TO_COURT, COUNCIL_CASE_REQUESTED, bus
from src.core.votes import extract_case_number, parse_vote
from src.roles.elder.logic import RETURNED_DECISION_LABELS, ReturnedDecision, check_returned_decision
from src.services import cases as case_svc
from src.services import court as court_svc

if TYPE_CHECKING:
    from src.roles.elder.bot import ElderBot

logger = logging.getLogger("basuni.elder.court")


class CourtCoordinator:
    def __init__(self, bot: "ElderBot") -> None:
        self.bot = bot

    # --- Конфиг и каналы ---
    @property
    def settings(self):
        return self.bot.config.court_settings()

    def channel_id(self, purpose: str) -> int | None:
        return self.bot.config.channel_for_role(self.bot.role_key, purpose)

    @property
    def court_channel_id(self) -> int | None:
        return self.channel_id("notify_court")

    def _role_id(self, key: str) -> int:
        return int(self.bot.config.role_ids().get(key) or 0)

    def human_members_with_role(self, guild: Any, key: str) -> list[Any]:
        rid = self._role_id(key)
        role = guild.get_role(rid) if (guild and rid) else None
        return [m for m in (role.members if role else []) if not getattr(m, "bot", False)]

    def mentions(self, guild: Any, key: str) -> str:
        return " ".join(f"<@{m.id}>" for m in self.human_members_with_role(guild, key))

    def _name(self, guild: Any, user_id: int) -> str:
        member = guild.get_member(user_id) if guild else None
        return getattr(member, "display_name", None) or f"<@{user_id}>"

    async def vote_summary(self, guild: Any, votes: list[Any]) -> str:
        if not votes:
            return "голосов нет"
        return "; ".join(
            f"{self._name(guild, v.judge_id)}{' (ИИ)' if v.source == 'ai' else ''}: {'за' if v.vote == 'yes' else 'против'}"
            for v in votes
        )

    async def post_decision(self, text: str) -> None:
        await send_to_channel_id(self.bot, self.channel_id("decisions"), text)

    def jump_url(self, guild_id: int, channel_id: int | None, message_id: int | None) -> str:
        if not channel_id or not message_id:
            return ""
        return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"

    # --- Отправка в суд ---
    async def send_to_court(self, case: ElderCase, *, note: str | None = None) -> bool:
        """Отправить дело в канал суда, запустить срок, уведомить ИИ-судей."""
        channel = self.bot.get_channel(self.court_channel_id or 0)
        if channel is None:
            logger.error("Канал суда (notify_court) не найден — дело №%s не отправлено", case_svc.case_number(case))
            return False
        guild = self.bot.get_guild(case.guild_id)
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
        try:
            sent = await send_long(channel, header + "\n\n" + body)
        except Exception:
            logger.exception("Не удалось отправить дело №%s в суд", n)
            return False
        await case_svc.update_case(
            case.id,
            sent_to_court_at=now,
            court_message_id=sent[0].id if sent else None,
            court_deadline_minutes=minutes,
            court_deadline_hours=None,
            sent_to_court_content=((note + "\n") if note else "") + (case.initial_content or "")[:8000],
        )
        logger.info("Дело №%s передано в суд, срок %s мин", n, minutes)
        bus.publish(CASE_SENT_TO_COURT, guild_id=case.guild_id, case_id=case.id)
        return True

    # --- Передача в совет ---
    async def send_to_council(self, case: ElderCase, *, basis: str) -> bool:
        channel = self.bot.get_channel(self.channel_id("notify_council") or 0)
        n = case_svc.case_number(case)
        if channel is None:
            logger.error("Канал совета (notify_council) не найден — дело №%s не передано", n)
            return False
        guild = self.bot.get_guild(case.guild_id)
        text = (
            f"**Дело №{n}** — {case_svc.type_label(case.case_type)}. Передаётся на исполнение в совет.\n"
            f"Основание: {basis}\n\n"
            f"**Запрос полностью (как описал обратившийся <@{case.author_id}>):**\n{case.initial_content or '—'}"
        )
        mentions = self.mentions(guild, "council")
        try:
            sent = await send_long(channel, (f"{mentions}\n" if mentions else "") + text)
        except Exception:
            logger.exception("Не удалось отправить дело №%s в совет", n)
            return False
        await case_svc.update_case(case.id, sent_to_council_at=utcnow(), status="closed")
        logger.info("Дело №%s передано в совет", n)
        bus.publish(
            COUNCIL_CASE_REQUESTED,
            guild_id=case.guild_id,
            source_channel_id=channel.id,
            source_message_id=sent[0].id if sent else 0,
            content=text,
            elder_case_id=case.id,
        )
        return True

    # --- Голоса и решение суда ---
    async def on_vote_recorded(self, guild_id: int, case_id: int, decisive_message: Any = None) -> None:
        tally = await court_svc.tally(case_id, self.settings.judges_required)
        if tally.outcome is None:
            return
        if not await court_svc.finalize(case_id, tally.outcome):
            return  # решение уже зафиксировал другой обработчик
        case = await case_svc.get_case(guild_id, case_id)
        if case is None:
            return
        guild = self.bot.get_guild(guild_id)
        n = case_svc.case_number(case)
        summary = await self.vote_summary(guild, tally.votes)
        if decisive_message is not None:
            await self._react(decisive_message, self._random_reaction(guild))
        await self.bot.log_event(guild_id, self.court_channel_id or 0, None, None, "court_decision",
                                 f"Дело №{n}: {tally.outcome}. Голоса: {summary}", {"case_id": case_id}, legitimacy="approved")
        if tally.outcome == court_svc.APPROVED:
            await self.post_decision(f"**По делу №{n}: суд одобрил.**\nГолоса: {summary}.")
            if self.settings.on_approved == "send_to_council":
                await self.send_to_council(case, basis=f"решение суда — одобрено (голоса: {summary}).")
            else:
                await case_svc.update_case(case.id, status="closed")
        elif tally.outcome == court_svc.REJECTED:
            await self.post_decision(f"**По делу №{n}: суд отклонил.** Дело закрыто.\nГолоса: {summary}.")
        else:
            reason = f"Судьи разошлись во мнениях ({summary})."
            await self.post_decision(f"**По делу №{n}: судьи разошлись.** Дело возвращено старейшинам.\nГолоса: {summary}.")
            if await court_svc.return_to_elder(case.id, reason):
                await self.handle_returned_case(guild_id, case.id, reason, self.settings.on_split)

    # --- Возвращённые дела ---
    async def handle_returned_case(self, guild_id: int, case_id: int, reason: str, policy: str) -> None:
        """Дело вернулось к старейшинам: решить по политике (send_to_council — сразу, ask_elder — решает модель)."""
        case = await case_svc.get_case(guild_id, case_id)
        if case is None or case.returned_decision:
            return
        if policy == "ask_elder":
            try:
                await self.bot.decide_returned_case_with_agent(case, reason)
            except Exception:
                logger.exception("Старейшина: ошибка решения по возвращённому делу №%s", case_svc.case_number(case))
            case = await case_svc.get_case(guild_id, case_id)
            if case is None or case.returned_decision:
                return
            logger.warning("Старейшина не вынес решение по делу №%s — по умолчанию передаю в совет", case_svc.case_number(case))
        await self.apply_returned_decision(case, ReturnedDecision.SEND_TO_COUNCIL.value,
                                           f"{reason} Решение по умолчанию: передать на исполнение в совет.")

    async def apply_returned_decision(self, case: ElderCase, decision: str, reasoning: str) -> str:
        """Решение старейшин по возвращённому делу + все последствия. Возвращает текст для модели."""
        n = case_svc.case_number(case)
        if case.returned_to_elder_at is None or case.returned_decision:
            return f"Дело №{n} не ожидает решения старейшин (оно не возвращалось из суда или решение уже принято)."
        problem = check_returned_decision(decision, case.returned_to_court_count or 0)
        if problem:
            return problem
        reasoning = (reasoning or "").strip() or "без обоснования"
        await case_svc.update_case(case.id, returned_decision=decision, returned_decided_at=utcnow(), returned_reasoning=reasoning)
        await self.post_decision(
            f"**По делу №{n}:** решение старейшин по возвращённому делу — **{RETURNED_DECISION_LABELS[decision]}**.\n"
            f"По причине: {reasoning}"
        )
        if decision == ReturnedDecision.SEND_TO_COUNCIL.value:
            ok = await self.send_to_council(case, basis=f"решение старейшин по возвращённому делу. {reasoning}")
            return f"Решение опубликовано, дело №{n} {'передано в совет' if ok else 'НЕ передано в совет (канал не найден)'}."
        if decision == ReturnedDecision.RETURN_TO_COURT.value:
            await court_svc.reset_for_retrial(case.id)
            fresh = await case_svc.get_case(case.guild_id, case.id)
            ok = bool(fresh) and await self.send_to_court(
                fresh, note=f"⚠️ Дело возвращено старейшинами в суд повторно. Причина: {reasoning}")
            return f"Решение опубликовано, дело №{n} {'повторно передано в суд с новым сроком' if ok else 'НЕ отправлено в суд (канал не найден)'}."
        await case_svc.update_case(case.id, status="closed")
        return f"Решение опубликовано, дело №{n} закрыто."

    # --- Сроки и напоминания ---
    async def check_deadlines(self) -> None:
        guild_id = self.bot.config.guild_id
        if not guild_id:
            return
        now = utcnow()
        guild = self.bot.get_guild(guild_id)
        for case in await case_svc.pending_court_cases(guild_id):
            if not case_svc.is_deadline_passed(case, now):
                continue
            n = case_svc.case_number(case)
            reason = f"Срок суда истёк ({case_svc.format_duration(int(case_svc.deadline_for(case).total_seconds()))}), суд не вынес решение."
            if not await court_svc.return_to_elder(case.id, reason, deadline_expired=True):
                continue
            logger.info("Дело №%s: срок суда истёк, возвращено старейшинам", n)
            mentions = self.mentions(guild, "judge")
            await send_to_channel_id(self.bot, self.court_channel_id,
                                     (f"{mentions}\n" if mentions else "") + f"По делу №{n} срок суда истёк. Дело возвращено старейшинам.")
            await self.post_decision(f"**Дело №{n} возвращено старейшинам.** Причина: {reason}")
            await self.handle_returned_case(guild_id, case.id, reason, self.settings.on_deadline_expired)

    async def retry_unfinished_returned_cases(self) -> None:
        """Подстраховка: дело вернулось к старейшинам, но решение не принято (например, бот перезапускался)."""
        guild_id = self.bot.config.guild_id
        if not guild_id:
            return
        now = utcnow()
        for case in await case_svc.cases_awaiting_elder(guild_id):
            returned = as_utc(case.returned_to_elder_at)
            if returned and now - returned > timedelta(minutes=3):
                policy = self.settings.on_deadline_expired if case.court_deadline_expired_at else self.settings.on_split
                await self.handle_returned_case(guild_id, case.id, case.returned_to_elder_reason or "дело возвращено", policy)

    async def remind_judges(self) -> None:
        guild_id = self.bot.config.guild_id
        guild = self.bot.get_guild(guild_id) if guild_id else None
        if guild is None or not self.court_channel_id:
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
            votes = await court_svc.get_votes(case.id)
            voted = {v.judge_id for v in votes}
            waiting = [j for j in judges if j.id not in voted]
            if not waiting or len(votes) >= self.settings.judges_required:
                continue
            n = case_svc.case_number(case)
            link = self.jump_url(guild_id, self.court_channel_id, case.court_message_id)
            gist = (case.initial_content or "—").strip()
            gist = gist[:250] + ("…" if len(gist) > 250 else "")
            text = (
                f"**Напоминание по делу №{n}** ({case_svc.deadline_text(case, now)}). Суть: {gist}\n"
                f"Уже проголосовали: {await self.vote_summary(guild, votes) if votes else 'никто'}.\n"
                f"Ждём голос: {' '.join(f'<@{j.id}>' for j in waiting)}. "
                f"Ответьте на сообщение с делом{(' ' + link) if link else ''}: «за» или «против»."
            )
            await send_to_channel_id(self.bot, self.court_channel_id, text)
            await case_svc.update_case(case.id, last_reminder_at=now)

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

    async def handle_court_message(self, message: Any, member: Any) -> None:
        """Сообщение человека в канале суда: голос судьи → в БД; голос не-судьи → 👎."""
        guild = message.guild
        vote = parse_vote(message.content or "")
        if vote is None:
            return
        if not has_role(member, self._role_id("judge")):
            await self._react(message, "👎")
            await self.bot.log_event(guild.id, message.channel.id, message.id, message.author.id, "non_judge_vote",
                                     "Голосовать в суде вправе только судьи.", None, legitimacy="rejected")
            return
        case = await self._case_for_vote(message, guild.id)
        if case is None:
            await self._react(message, "❓")  # непонятно, к какому делу голос: пусть ответит на сообщение с делом
            return
        if not await court_svc.record_vote(guild.id, case.id, message.author.id, vote, message_id=message.id, source="human"):
            await self._react(message, "⏰")
            return
        await self._react(message, "🗳️")
        await self.bot.log_event(guild.id, message.channel.id, message.id, message.author.id, "judge_vote",
                                 f"Дело №{case_svc.case_number(case)}: {'за' if vote == 'yes' else 'против'}", None, legitimacy="approved")
        await self.on_vote_recorded(guild.id, case.id, decisive_message=message)

    async def catch_up_votes(self) -> None:
        """При старте: голоса, поданные, пока бот был выключен."""
        guild_id = self.bot.config.guild_id
        channel = self.bot.get_channel(self.court_channel_id or 0)
        guild = self.bot.get_guild(guild_id) if guild_id else None
        if channel is None or guild is None:
            return
        pending = await case_svc.pending_court_cases(guild_id)
        if not pending:
            return
        oldest = min(as_utc(c.sent_to_court_at) for c in pending if c.sent_to_court_at)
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
                if case and as_utc(msg.created_at) >= as_utc(case.sent_to_court_at):
                    if await court_svc.record_vote(guild_id, case.id, msg.author.id, vote, message_id=msg.id, source="human"):
                        touched.add(case.id)
        except Exception as e:
            logger.warning("Синхронизация голосов суда: %s", e)
        for case_id in touched:
            await self.on_vote_recorded(guild_id, case_id)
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
