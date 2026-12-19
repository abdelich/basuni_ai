"""
Бот «Старейшина»: маршрутизация событий Discord.

- inbox.py      — обращения граждан (агент + атомарные решения, апелляции);
- decisions.py  — решения по запросу канцелярии: голос вместо отсутствующих, возвращённые дела, апелляции;
- oversight.py  — надзор за каналами совета и других органов;
- tools.py      — инструменты агента; logic.py — эвристики.

Суд, совет, сроки и прецеденты ведёт канцелярия (src/office), а не этот бот.
"""
from __future__ import annotations

import logging
from typing import Any

from discord import Message  # type: ignore[reportMissingImports]

from src.core.agent_ctx import AgentContext
from src.core.discord_guild import has_role, resolve_member
from src.core.runtime import APPEAL_FILED, ELDER_VOTE_REQUESTED, RETURNED_CASE_DECISION_REQUESTED, bus
from src.roles.base import RoleBot, RoleDeps
from src.roles.elder.decisions import ElderDecisions
from src.roles.elder.inbox import handle_inbox_message
from src.roles.elder.oversight import handle_watched_message
from src.services import cases as case_svc

logger = logging.getLogger("basuni.elder.bot")


class ElderBot(RoleBot):
    def __init__(self, deps: RoleDeps, **kwargs: Any) -> None:
        super().__init__(role_key="elder", deps=deps, **kwargs)
        self.decisions = ElderDecisions(self)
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
        # Канал суда обрабатывает канцелярия (голоса судей) — из надзора старейшины его исключаем
        court_ch = self.config.channel_for_role(self.role_key, "notify_court")
        self._watch_channel_ids = set(self.config.watch_channel_ids(self.role_key)) - {court_ch}
        logger.info("Старейшина: inbox=%s, надзор=%s", self._inbox_channel_id, sorted(self._watch_channel_ids))
        bus.subscribe(ELDER_VOTE_REQUESTED, self.decisions.on_vote_requested)
        bus.subscribe(RETURNED_CASE_DECISION_REQUESTED, self.decisions.on_returned_case)
        bus.subscribe(APPEAL_FILED, self.decisions.on_appeal)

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
        court_ch = self.office.ch("court") if self.office else None
        if payload.channel_id != court_ch or not self.user or payload.user_id == self.user.id:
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


def create_elder_bot(deps: RoleDeps) -> RoleBot:
    return ElderBot(deps=deps)
