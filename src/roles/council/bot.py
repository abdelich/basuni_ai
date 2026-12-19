"""
Бот члена совета (council_1..3). Тонкий: голосование и исполнение ведёт канцелярия (src/office/council.py).

- COUNCIL_CASE_OPENED → член совета выносит позицию и голос (обязательный вызов post_my_deliberation).
- COUNCIL_EXECUTION_REQUESTED → один член совета (атомарный захват) исполняет решение: executor.py.
- Указы живых старейшин в council_inbox и решения живых судей в court_decisions (после ✅ старейшины)
  принимает один бот совета (слушатель органа) и открывает дело в канцелярии.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from discord import Message  # type: ignore[reportMissingImports]

from src.core.discord_guild import has_role, resolve_member
from src.core.runtime import COUNCIL_CASE_OPENED, COUNCIL_EXECUTION_REQUESTED, bus
from src.core.tools import Tool, build_parameters
from src.roles.base import RoleBot, RoleDeps
from src.roles.council.executor import CouncilExecutor, report_text
from src.services import cases as case_svc
from src.services import council as council_svc

logger = logging.getLogger("basuni.council.bot")

# Реакции старейшины на решение живого судьи: галочка — исполнять, крестик — нет
ELDER_APPROVE_EMOJIS = ("✅", "👍", "✔", "☑", "✔️")
ELDER_REJECT_EMOJIS = ("❌", "👎", "✖", "❎")
# Исполнитель по умолчанию — член 3 (в его роли — подводить итог); остальные ждут и подхватывают, если его нет
EXECUTOR_DELAY_SECONDS = 15


def member_index(role_key: str) -> int:
    try:
        return int(role_key.rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return 1


class CouncilBot(RoleBot):
    def __init__(self, deps: RoleDeps, role_key: str = "council_1", **kwargs: Any) -> None:
        super().__init__(role_key=role_key, deps=deps, **kwargs)
        self.seat = member_index(role_key)
        self.executor = CouncilExecutor(self)
        self._busy: set[int] = set()
        self._inbox_channel_id: int | None = None
        self._court_decisions_channel_id: int | None = None

    async def setup_hook(self) -> None:
        await super().setup_hook()
        self._inbox_channel_id = self.config.channel_for_role(self.role_key, "inbox")
        self._court_decisions_channel_id = self.config.channel_for_role(self.role_key, "court_decisions")
        logger.info("Совет (член %s): inbox=%s, court_decisions=%s", self.seat, self._inbox_channel_id, self._court_decisions_channel_id)
        bus.subscribe(COUNCIL_CASE_OPENED, self._on_case_opened)
        bus.subscribe(COUNCIL_EXECUTION_REQUESTED, self._on_execution_requested)
        self.loop.create_task(self._resume())

    async def _resume(self) -> None:
        """После перезапуска: доголосовать по открытым делам."""
        await self.wait_until_ready()
        await asyncio.sleep(5 + (self.seat - 1) * 3)
        try:
            for case in await council_svc.cases_with_status(self.config.guild_id, council_svc.OPEN):
                await self.deliberate(case.guild_id, case.id)
        except Exception:
            logger.exception("Совет (член %s): ошибка восстановления", self.seat)

    # --- Голосование ---
    async def _on_case_opened(self, guild_id: int, council_case_id: int) -> None:
        await self.wait_until_ready()
        await asyncio.sleep((self.seat - 1) * 3)  # члены совета не бьют в API одновременно
        await self.deliberate(guild_id, council_case_id)

    async def deliberate(self, guild_id: int, case_id: int) -> None:
        if case_id in self._busy or self.office is None:
            return
        case = await council_svc.get_case(case_id)
        if case is None or case.status != council_svc.OPEN or await council_svc.has_voted(case_id, self.seat):
            return
        if council_svc.is_deadline_passed(case):
            return  # после срока недостающие голоса подаёт старейшина
        self._busy.add(case_id)
        try:
            outcome: dict[str, str] = {}

            async def post_my_deliberation(thoughts: str, vote: str) -> str:
                vote = (vote or "").strip().lower()
                if vote not in ("yes", "no"):
                    return "vote: yes (За) или no (Против). Воздержаний нет."
                outcome["vote"] = vote
                return await self.office.council.record_member_vote(guild_id, case_id, self.seat, vote, thoughts, poster=self)

            tool = Tool(
                "post_my_deliberation",
                "Опубликовать свою позицию и голос по делу в канал обсуждений совета. vote — yes (За) или no (Против).",
                build_parameters({"thoughts": ("string", "Твоя аргументация от первого лица, без подписи"),
                                  "vote": ("string", "yes — За, no — Против", ["yes", "no"])}),
                post_my_deliberation,
            )
            ref = ""
            if case.elder_case_id:
                ec = await case_svc.get_case_by_id(case.elder_case_id)
                ref = f" (дело №{case_svc.case_number(ec)})" if ec else ""
            others_text = "\n".join(
                f"— {'старейшина' if v.voter_kind == council_svc.ELDER else f'член совета {v.member_index}'}: "
                f"{'За' if v.vote == 'yes' else 'Против'}" for v in (await council_svc.tally(case_id)).votes
            )
            user = (
                f"[ ДЕЛО СОВЕТА №{case.id}{ref} ]\nИсточник: {case.source}. Содержание:\n{(case.content or '')[:6000]}\n\n"
                + (f"Уже проголосовали:\n{others_text}\n\n" if others_text else "")
                + "По закону сервера и по своему характеру вынеси позицию и голос через post_my_deliberation. "
                "Голос только **За** (yes) или **Против** (no). Воздержаний нет."
            )
            agent = self.make_agent(self.load_system_prompt(), [tool], context_blocks=[await self.law_text(guild_id)],
                                    max_tool_rounds=1, name=self.role_key)
            await agent.run([{"role": "user", "content": user}], force_tool="post_my_deliberation")
            logger.info("Совет (член %s): дело №%s — %s", self.seat, case_id, outcome.get("vote", "голос не подан"))
        except Exception:
            logger.exception("Совет (член %s): ошибка по делу №%s", self.seat, case_id)
        finally:
            self._busy.discard(case_id)

    # --- Исполнение ---
    async def _on_execution_requested(self, guild_id: int, council_case_id: int) -> None:
        await self.wait_until_ready()
        await asyncio.sleep((3 - self.seat) * EXECUTOR_DELAY_SECONDS)
        if not await council_svc.claim_execution(council_case_id, self.role_key):
            return
        await self.execute_case(guild_id, council_case_id)

    async def execute_case(self, guild_id: int, council_case_id: int) -> None:
        case = await council_svc.get_case(council_case_id)
        if case is None:
            return
        elder_case = await case_svc.get_case_by_id(case.elder_case_id) if case.elder_case_id else None
        logger.info("Совет (член %s): исполняю дело №%s", self.seat, council_case_id)
        try:
            ok, plan, report = await self.executor.execute(case, elder_case)
        except Exception as e:
            logger.exception("Совет: сбой исполнения дела №%s", council_case_id)
            ok, plan, report = False, None, f"сбой исполнения: {e!r}"[:500]
        guild = self.get_guild(guild_id)
        me = guild.get_member(self.user.id) if (guild is not None and self.user) else None
        name = getattr(me, "display_name", None) or f"член совета {self.seat}"
        if plan is not None:
            blog = report_text(case.id, case_svc.case_number(elder_case) if elder_case else None, plan, name)
            if not ok:
                blog += f"\n**Исполнение не завершено:** {report}"
        else:
            blog = f"**Исполнение дела совета №{case.id}** не выполнено: {report}"
        await self.office.council.finish_execution(case.id, ok, plan.as_json() if plan else None, report, blog)

    # --- Указы и решения живых людей ---
    async def on_message(self, message: Message) -> None:
        if message.author.bot or not message.guild or self.office is None:
            return
        if message.channel.id != self._inbox_channel_id or not self.office.gateway.is_listener("council", self.role_key):
            return
        content = (message.content or "").strip()
        if not content:
            return
        member = await resolve_member(message.guild, message.author.id)
        if not has_role(member, self.config.role_ids().get("elder")):
            return  # надзор старейшины отметит нарушение
        logger.info("Совет: указ старейшины в council_inbox (сообщение %s)", message.id)
        await self.office.council.open_case(message.guild.id, "elder_human", message.channel.id, message.id, content)

    async def on_raw_reaction_add(self, payload: Any) -> None:
        """✅ старейшины на решении живого судьи в court_decisions → дело совета."""
        if self.office is None or payload.channel_id != self._court_decisions_channel_id or not payload.guild_id:
            return
        if not self.office.gateway.is_listener("council", self.role_key):
            return
        emoji = str(getattr(payload.emoji, "name", payload.emoji) or "")
        if emoji not in ELDER_APPROVE_EMOJIS:
            return
        guild = self.get_guild(payload.guild_id)
        member = await resolve_member(guild, payload.user_id) if guild else None
        if member is None or getattr(member, "bot", False) or not has_role(member, self.config.role_ids().get("elder")):
            return
        try:
            message = await self.get_channel(payload.channel_id).fetch_message(payload.message_id)
        except Exception as e:
            logger.warning("Совет: не удалось загрузить сообщение %s: %s", payload.message_id, e)
            return
        if getattr(message.author, "bot", False) or not (message.content or "").strip():
            return  # решения, опубликованные ботами, канцелярия уже передала сама
        if await self._elder_rejected(message):
            return
        logger.info("Совет: ✅ старейшины на решении суда %s — открываю дело", message.id)
        await self.office.council.open_case(guild.id, "court", message.channel.id, message.id, message.content.strip())

    async def _elder_rejected(self, message: Message) -> bool:
        elder_role = self.config.role_ids().get("elder")
        for reaction in getattr(message, "reactions", []):
            if str(reaction.emoji) not in ELDER_REJECT_EMOJIS:
                continue
            async for user in reaction.users():
                member = await resolve_member(message.guild, user.id)
                if member is not None and not getattr(member, "bot", False) and has_role(member, elder_role):
                    return True
        return False


def create_council_bot(deps: RoleDeps, role_key: str = "council_1") -> RoleBot:
    return CouncilBot(deps=deps, role_key=role_key)
