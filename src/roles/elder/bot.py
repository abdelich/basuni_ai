"""
Бот «Старейшина»: маршрутизация событий Discord.

- inbox.py      — обращения граждан (агент + атомарные решения);
- court.py      — суд: отправка дел, голоса, решения, сроки, напоминания, передача в совет;
- oversight.py  — надзор за каналами суда, совета и других органов;
- tools.py      — инструменты агента; logic.py — правила старейшин.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from discord import Message  # type: ignore[reportMissingImports]

from src.core.agent_ctx import AgentContext
from src.core.db import get_db
from src.core.discord_guild import has_role, resolve_member
from src.core.models import ElderCourtLog
from src.core.runtime import COURT_VOTE_RECORDED, bus
from src.roles.base import RoleBot, RoleDeps
from src.roles.elder.court import CourtCoordinator
from src.roles.elder.inbox import handle_inbox_message
from src.roles.elder.oversight import handle_watched_message
from src.roles.elder.tools import make_elder_tools, now_line
from src.services import cases as case_svc
from src.services import court as court_svc

logger = logging.getLogger("basuni.elder.bot")


class ElderBot(RoleBot):
    def __init__(self, deps: RoleDeps, **kwargs: Any) -> None:
        super().__init__(role_key="elder", deps=deps, **kwargs)
        self.court = CourtCoordinator(self)
        self._inbox_channel_id: int | None = None
        self._watch_channel_ids: set[int] = set()

    def agent_context(self, guild_id: int, extra: dict[str, Any] | None = None) -> AgentContext:
        channel_ids = {}
        for purpose in ("inbox", "decisions", "notify_court", "notify_council", "referrals"):
            cid = self.config.channel_for_role(self.role_key, purpose)
            if cid:
                channel_ids[purpose] = cid
        return AgentContext(guild_id=guild_id, channel_ids=channel_ids, bot=self,
                            db_session_factory=self.deps.db_session_factory, extra=extra or {})

    async def setup_hook(self) -> None:
        await super().setup_hook()
        self._inbox_channel_id = self.config.channel_for_role(self.role_key, "inbox")
        self._watch_channel_ids = set(self.config.watch_channel_ids(self.role_key))
        court_ch = self.court.court_channel_id
        if court_ch:
            self._watch_channel_ids.add(court_ch)
        logger.info("Старейшина: inbox=%s, надзор=%s", self._inbox_channel_id, sorted(self._watch_channel_ids))
        bus.subscribe(COURT_VOTE_RECORDED, self._on_court_vote_event)
        self.loop.create_task(self._court_loop())

    async def _on_court_vote_event(self, guild_id: int, case_id: int) -> None:
        """Голос ИИ-судьи записан — проверить, принято ли решение суда."""
        await self.wait_until_ready()
        await self.court.on_vote_recorded(guild_id, case_id)

    async def _court_loop(self) -> None:
        """Фон: при старте — догнать голоса; далее — сроки, напоминания, незавершённые возвращённые дела."""
        await self.wait_until_ready()
        try:
            await self.court.catch_up_votes()
        except Exception:
            logger.exception("Старейшина: ошибка синхронизации голосов при старте")
        rcfg = self.config.role_config(self.role_key)
        interval = max(1, int(rcfg.get("deadline_check_interval_minutes", 5) or 5))
        logger.info("Старейшина: наблюдение за сроками суда (каждые %s мин)", interval)
        while not self.is_closed():
            for step in (self.court.check_deadlines, self.court.remind_judges, self.court.retry_unfinished_returned_cases):
                try:
                    await step()
                except Exception:
                    logger.exception("Старейшина: ошибка в %s", step.__name__)
            await asyncio.sleep(interval * 60)

    # --- Сообщения ---
    def _is_inbox(self, message: Message) -> bool:
        inbox = self._inbox_channel_id
        return bool(inbox) and (message.channel.id == inbox or getattr(message.channel, "parent_id", None) == inbox)

    async def on_message(self, message: Message) -> None:
        if message.author.bot or not message.guild:
            return
        if message.channel.id in self._watch_channel_ids:
            await handle_watched_message(self, message)
        elif self._is_inbox(message):
            await handle_inbox_message(self, message)

    async def on_raw_reaction_add(self, payload: Any) -> None:
        """Судья реагирует на сообщение дела, срок по которому истёк, — ставим ⏰ (голос уже не учитывается)."""
        if payload.channel_id != self.court.court_channel_id or not self.user or payload.user_id == self.user.id:
            return
        guild = self.get_guild(payload.guild_id)
        if guild is None:
            return
        member = await resolve_member(guild, payload.user_id)
        if member is None or getattr(member, "bot", False) or not has_role(member, self.config.role_ids().get("judge")):
            return
        case = await case_svc.find_case_by_court_message(guild.id, payload.message_id)
        if case is None or not case.court_deadline_expired_at:
            return
        try:
            msg = await self.get_channel(payload.channel_id).fetch_message(payload.message_id)
            await msg.add_reaction("⏰")
        except Exception:
            pass

    # --- Возвращённые дела: решение модели ---
    async def decide_returned_case_with_agent(self, case: Any, reason: str) -> None:
        guild_id = case.guild_id
        n = case_svc.case_number(case)
        votes = await court_svc.get_votes(case.id)
        guild = self.get_guild(guild_id)
        ctx = self.agent_context(guild_id, extra={"mode": "returned", "current_case_id": case.id})
        agent = self.make_agent(self.load_system_prompt(), make_elder_tools(ctx, mode="returned"),
                                context_blocks=[await self.law_text(guild_id)], max_tool_rounds=3, name="elder-returned")
        user = (
            f"{now_line()}\n[ ДЕЛО ВОЗВРАЩЕНО СТАРЕЙШИНАМ — ВЫНЕСИ РЕШЕНИЕ ]\n"
            f"Дело №{n} — {case_svc.type_label(case.case_type)}. Причина возврата: {reason}\n"
            f"Ранее старейшины возвращали его в суд: {case.returned_to_court_count or 0} раз (вернуть можно только один раз).\n"
            f"Голоса судей: {await self.court.vote_summary(guild, votes)}\n"
            f"Обоснование старейшины при передаче в суд: {case.elder_reasoning or '—'}\n\n"
            f"Суть обращения:\n{case.initial_content or '—'}\n\n"
            "Вызови decide_returned_case: send_to_council (предпочтительно — совет исполнит), return_to_court (однократно, "
            "если суд нарушил процедуру и может решить по существу) или confirm_process (закрыть без исполнения)."
        )
        await agent.run([{"role": "user", "content": user}], force_tool="decide_returned_case")

    # --- Журнал надзора ---
    async def log_event(self, guild_id: int, channel_id: int, message_id: int | None, author_id: int | None,
                        event_type: str, summary: str | None, meta: dict | None, legitimacy: str | None = None) -> None:
        from src.core.db import utcnow
        try:
            async with get_db() as session:
                session.add(ElderCourtLog(
                    guild_id=guild_id, channel_id=channel_id, message_id=message_id, author_id=author_id,
                    event_type=event_type, summary=summary, meta=json.dumps(meta, ensure_ascii=False) if meta else None,
                    legitimacy=legitimacy, legitimacy_at=utcnow() if legitimacy else None,
                ))
        except Exception:
            logger.exception("Не удалось записать событие надзора")


def create_elder_bot(deps: RoleDeps) -> RoleBot:
    return ElderBot(deps=deps)
