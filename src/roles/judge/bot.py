"""
ИИ-судья. Голосует по делам, которые старейшина передал в суд, наравне с живыми судьями.

- Узнаёт о новом деле через событие CASE_SENT_TO_COURT (без разбора текста канала).
- Решает только по закону сервера; голос — структурированный вызов cast_vote (за/против + обоснование).
- Голос пишется через канцелярию (src/office/court.py), публикуется в канале суда ответом на сообщение дела;
  канцелярия подсчитывает голоса и выносит решение.
- При старте и периодически доголосовывает по делам, пропущенным, пока бот был выключен.
- На упоминание в канале суда отвечает (поясняет позицию по закону).
- Оформляет прецедент по решению суда (название и пункты статьи) — по конституции прецеденты формирует суд.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from discord import Message  # type: ignore[reportMissingImports]

from src.core.discord_guild import has_role
from src.core.messaging import send_long
from src.core.runtime import CASE_SENT_TO_COURT, bus
from src.core.tools import Tool, build_parameters
from src.office.precedents import Draft
from src.roles.base import RoleBot, RoleDeps
from src.services import cases as case_svc
from src.services import court as court_svc

logger = logging.getLogger("basuni.judge")

RESUME_INTERVAL_SECONDS = 300


class JudgeBot(RoleBot):
    def __init__(self, deps: RoleDeps, role_key: str = "judge", **kwargs: Any) -> None:
        super().__init__(role_key=role_key, deps=deps, **kwargs)
        self._busy: set[int] = set()

    @property
    def court_channel_id(self) -> int | None:
        return self.config.channel_for_role(self.role_key, "notify_court")

    async def setup_hook(self) -> None:
        await super().setup_hook()
        bus.subscribe(CASE_SENT_TO_COURT, self._on_case_sent)
        if self.office is not None and self.role_key == "judge":
            self.office.precedents.set_drafter(self.draft_precedent)
        self.loop.create_task(self._resume_loop())

    async def on_ready(self) -> None:
        await super().on_ready()
        guild = self.get_guild(self.config.guild_id)
        member = guild.get_member(self.user.id) if (guild and self.user) else None
        judge_role = self.config.role_ids().get("judge")
        if member is not None and judge_role and not has_role(member, judge_role):
            logger.warning("ИИ-судья %s: у бота нет роли судьи на сервере. Голоса учитываются, но выдайте роль для наглядности.", self.role_key)

    async def _on_case_sent(self, guild_id: int, case_id: int) -> None:
        await self.wait_until_ready()
        await asyncio.sleep(self.config.court_settings().ai_vote_delay_seconds)
        await self.deliberate(guild_id, case_id)

    async def _resume_loop(self) -> None:
        await self.wait_until_ready()
        await asyncio.sleep(10)
        while not self.is_closed():
            try:
                guild_id = self.config.guild_id
                for case in await case_svc.pending_court_cases(guild_id):
                    if case_svc.is_deadline_passed(case):
                        continue  # после срока голосует только старейшина
                    if not await court_svc.has_voted(case.id, self.user.id):
                        await self.deliberate(guild_id, case.id)
            except Exception:
                logger.exception("ИИ-судья: ошибка доголосования")
            await asyncio.sleep(RESUME_INTERVAL_SECONDS)

    def _vote_tool(self, guild_id: int, case: Any, outcome: dict[str, Any]) -> Tool:
        async def cast_vote(vote: str, reasoning: str) -> str:
            vote = (vote or "").strip().lower()
            if vote not in ("yes", "no"):
                return "vote: yes (за) или no (против). Воздержаний нет."
            reasoning = (reasoning or "").strip() or "без обоснования"
            if not await self.office.court.submit_vote(guild_id, case.id, self.user.id, vote, source=court_svc.AI, reasoning=reasoning):
                return "Дело уже не в суде или срок истёк — голос не принят."
            outcome["vote"] = vote
            channel = self.get_channel(self.court_channel_id or 0)
            if channel is not None:
                reference = None
                if case.court_message_id:
                    try:
                        reference = await channel.fetch_message(case.court_message_id)
                    except Exception:
                        reference = None
                me = channel.guild.get_member(self.user.id)
                name = getattr(me, "display_name", None) or self.user.name
                text = (f"**Судья {name} по делу №{case_svc.case_number(case)}:** {reasoning}\n"
                        f"**Голос: {'За' if vote == 'yes' else 'Против'}**")
                try:
                    await send_long(channel, text, reference=reference)
                except Exception:
                    logger.exception("ИИ-судья: не удалось опубликовать голос")
            await self.office.court.evaluate(guild_id, case.id)
            return "Голос записан и опубликован."

        return Tool(
            "cast_vote", "Твой голос по делу: yes (за) или no (против) и мотивировка.",
            build_parameters({"vote": ("string", "yes — за, no — против", ["yes", "no"]),
                              "reasoning": ("string", "Мотивировка, 3–6 предложений: что предлагается и что изменит, "
                                                         "доводы за и против, ключевые статьи и их связь, твой вывод")}),
            cast_vote,
        )

    async def deliberate(self, guild_id: int, case_id: int) -> None:
        if case_id in self._busy or self.user is None:
            return
        self._busy.add(case_id)
        try:
            case = await case_svc.get_case(guild_id, case_id)
            if case is None or case.stage != case_svc.IN_COURT or case_svc.is_deadline_passed(case):
                return
            if await court_svc.has_voted(case_id, self.user.id):
                return
            n = case_svc.case_number(case)
            retrial = (case.returned_to_court_count or 0) > 0
            user = (
                f"[ ДЕЛО №{n} ]\nТип: {case_svc.type_label(case.case_type)}\nОбратился: <@{case.author_id}>\n"
                f"Решение старейшины: передать в суд. Обоснование старейшины: {case.elder_reasoning or '—'}\n"
                + (f"ВНИМАНИЕ: повторное рассмотрение. {case.sent_to_court_content.splitlines()[0] if case.sent_to_court_content else ''}\n" if retrial else "")
                + (f"История дела: {'; '.join(e.event for e in await case_svc.history(case.id))}\n" if retrial else "")
                + f"\nСуть обращения:\n{case.initial_content or '—'}\n\nВынеси решение через cast_vote с мотивировкой."
            )
            outcome: dict[str, Any] = {}
            agent = self.make_agent(self.load_system_prompt(), [self._vote_tool(guild_id, case, outcome)],
                                    context_blocks=[await self.law_text(guild_id)], max_tool_rounds=1, name=self.role_key)
            await agent.run([{"role": "user", "content": user}], force_tool="cast_vote")
            logger.info("ИИ-судья %s: дело №%s — %s", self.role_key, n, outcome.get("vote", "голос не подан"))
        except Exception:
            logger.exception("ИИ-судья: ошибка рассмотрения дела %s", case_id)
        finally:
            self._busy.discard(case_id)

    async def draft_precedent(self, kind: str, case: Any, outcome: str, votes: list[Any], template: Draft) -> Draft | None:
        """Название и пункты статьи-прецедента (структурированный вызов). None — оставить шаблон."""
        result: dict[str, Draft] = {}
        n = case_svc.case_number(case)
        reasons = "\n".join(f"— {'за' if v.vote == 'yes' else 'против'}: {(v.reasoning or '').strip()[:500] or 'без обоснования'}"
                             for v in votes)
        if kind == "law":
            async def draft_law(title: str, provisions: list[str]) -> str:
                points = [str(p).strip() for p in (provisions or []) if str(p).strip()]
                if not (title or "").strip() or not points:
                    return "Нужны название и хотя бы одно положение."
                result["draft"] = Draft(title.strip()[:150], points, template.footer)
                return "Принято."

            tool = Tool("draft_law", "Название закона и его положения (по одному на пункт).", {
                "type": "object",
                "properties": {"title": {"type": "string", "description": "Короткое название закона"},
                               "provisions": {"type": "array", "items": {"type": "string"},
                                              "description": "Положения закона без нумерации, по порядку"}},
                "required": ["title", "provisions"],
            }, draft_law)
        else:
            async def draft_decision(subject: str, position: str) -> str:
                subject, position = (subject or "").strip(), (position or "").strip()
                if not subject:
                    return "Нужен предмет дела."
                points = list(template.points)
                if position:
                    points = [p for p in points if not p.startswith("Обоснование:")] + [f"Правовая позиция суда: {position}"]
                result["draft"] = Draft(f"Дело №{n}: {subject[:90]}", points, template.footer)
                return "Принято."

            tool = Tool("draft_decision", "Предмет дела одной фразой и правовая позиция суда.",
                        build_parameters({"subject": ("string", "Предмет дела, до 80 символов"),
                                          "position": ("string", "Что решил суд и на каком основании, 1–3 предложения")}),
                        draft_decision)
        user = (
            f"[ ОФОРМИ ПРЕЦЕДЕНТ ]\nДело №{n} — {case_svc.type_label(case.case_type)}. "
            f"Решение суда: {'одобрено' if outcome == 'approved' else 'отклонено'}.\n"
            f"Голоса и обоснования:\n{reasons or '—'}\n\nТекст дела:\n{(case.initial_content or '—')[:4000]}\n\n"
            f"Вызови {tool.name}."
        )
        system = self.load_prompt("precedent_drafter.md") or "Оформи решение суда как статью закона сервера."
        agent = self.make_agent(system, [tool], context_blocks=[await self.law_text(case.guild_id)], max_tool_rounds=1,
                                name=f"{self.role_key}-precedent")
        await agent.run([{"role": "user", "content": user}], force_tool=tool.name)
        return result.get("draft")

    async def on_message(self, message: Message) -> None:
        """Упоминание судьи в канале суда — пояснить позицию по закону (без голосования)."""
        if message.author.bot or not message.guild or self.user is None:
            return
        if message.channel.id != self.court_channel_id or self.user not in message.mentions:
            return
        guild_id = message.guild.id
        pending = await case_svc.pending_court_cases(guild_id)
        lines = []
        for c in pending[:10]:
            votes = await court_svc.get_votes(c.id)
            mine = next((v for v in votes if v.judge_id == self.user.id), None)
            lines.append(f"№{case_svc.case_number(c)} — {(c.initial_content or '')[:200]} — мой голос: "
                         + (f"{'за' if mine.vote == 'yes' else 'против'} ({(mine.reasoning or '')[:300]})" if mine else "ещё не подан"))
        context = "Дела в суде:\n" + ("\n".join(lines) if lines else "нет")
        agent = self.make_agent(self.load_system_prompt(), [], context_blocks=[await self.law_text(guild_id)], name=self.role_key)
        async with message.channel.typing():
            result = await agent.run([{"role": "user", "content": f"{context}\n\nВопрос от {message.author.display_name}: {message.clean_content}\n"
                                                                     "Ответь коротко, по закону сервера. Голосовать здесь не нужно."}])
        if result.reply:
            await send_long(message.channel, result.reply, reference=message)


def create_judge_bot(deps: RoleDeps, role_key: str = "judge") -> RoleBot:
    return JudgeBot(deps=deps, role_key=role_key)
