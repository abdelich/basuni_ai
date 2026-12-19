"""
Решения старейшины по запросу канцелярии (структурированные вызовы, без разбора текста):

- ELDER_VOTE_REQUESTED (body=court|council) — срок истёк, голосов не хватает: голос вместо отсутствующих;
- RETURNED_CASE_DECISION_REQUESTED — судьи разошлись: решение по возвращённому делу;
- APPEAL_FILED — решение по апелляции на процедуру суда (факты процедуры считает код).
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from src.core.tools import Tool, build_parameters
from src.roles.elder.tools import make_elder_tools, now_line
from src.services import appeals as appeals_svc
from src.services import cases as case_svc
from src.services import council as council_svc
from src.services import court as court_svc

if TYPE_CHECKING:
    from src.roles.elder.bot import ElderBot

logger = logging.getLogger("basuni.elder.decisions")

VOTE_PROMPT_FALLBACK = (
    "Ты — старейшина. Срок голосования истёк, и ты подаёшь недостающий голос наравне с остальными. "
    "Голосуй по закону сервера через cast_vote."
)


def _vote_tool(handler) -> Tool:
    async def cast_vote(vote: str, reasoning: str) -> str:
        vote = (vote or "").strip().lower()
        if vote not in ("yes", "no"):
            return "vote: yes (за) или no (против). Воздержаний нет."
        return await handler(vote, (reasoning or "").strip() or "без обоснования")

    return Tool(
        "cast_vote", "Твой голос вместо отсутствующего: yes (за) или no (против) и обоснование по закону сервера.",
        build_parameters({"vote": ("string", "yes — за, no — против", ["yes", "no"]),
                          "reasoning": ("string", "Обоснование: статьи закона и почему")}),
        cast_vote,
    )


class ElderDecisions:
    def __init__(self, bot: "ElderBot") -> None:
        self.bot = bot
        self._busy: set[tuple[str, int]] = set()

    @property
    def office(self) -> Any:
        return self.bot.office

    async def _once(self, key: tuple[str, int], coro_factory) -> None:
        """Не запускать одно и то же решение дважды параллельно (повторные запросы канцелярии)."""
        if key in self._busy:
            return
        self._busy.add(key)
        try:
            await self.bot.wait_until_ready()
            await coro_factory()
        except Exception:
            logger.exception("Старейшина: ошибка решения %s", key)
        finally:
            self._busy.discard(key)

    def _vote_agent(self, tool: Tool, law: str):
        system = self.bot.load_prompt("elder_vote.md") or VOTE_PROMPT_FALLBACK
        return self.bot.make_agent(system, [tool], context_blocks=[law], max_tool_rounds=1, name="elder-vote")

    # --- Голос вместо отсутствующего ---
    async def on_vote_requested(self, guild_id: int, body: str, case_id: int) -> None:
        if body == "court":
            await self._once(("court", case_id), lambda: self._court_vote(guild_id, case_id))
        elif body == "council":
            await self._once(("council", case_id), lambda: self._council_vote(guild_id, case_id))

    async def _court_vote(self, guild_id: int, case_id: int) -> None:
        case = await case_svc.get_case(guild_id, case_id)
        if case is None or case.stage != case_svc.IN_COURT or not case_svc.is_deadline_passed(case):
            return
        settings = self.bot.config.court_settings()
        t = await court_svc.tally(case_id, settings.judges_required)
        if t.elder_voted:
            return
        guild = self.office.guild()
        n = case_svc.case_number(case)
        reasons = "\n".join(
            f"— {self.office.court._name(guild, v.judge_id, v.source)}: {'за' if v.vote == 'yes' else 'против'}. {(v.reasoning or '').strip()[:400]}"
            for v in t.votes
        ) or "— голосов нет"
        user = (
            f"{now_line()}\n[ СУД: СРОК ИСТЁК — ТВОЙ ГОЛОС ВМЕСТО ОТСУТСТВУЮЩЕГО СУДЬИ ]\n"
            f"Дело №{n} — {case_svc.type_label(case.case_type)}. Обратился: <@{case.author_id}>.\n"
            f"Нужно голосов судей: {settings.judges_required}, подано: {t.judge_votes}. Решение суда — единогласно.\n"
            f"Поданные голоса:\n{reasons}\n\nСуть обращения:\n{case.initial_content or '—'}\n\nВынеси голос через cast_vote."
        )

        async def handler(vote: str, reasoning: str) -> str:
            return await self.office.court.record_elder_vote(guild_id, case_id, vote, reasoning)

        await self._vote_agent(_vote_tool(handler), await self.bot.law_text(guild_id)).run(
            [{"role": "user", "content": user}], force_tool="cast_vote")
        logger.info("Старейшина: голос по делу №%s (срок суда истёк) подан", n)

    async def _council_vote(self, guild_id: int, case_id: int) -> None:
        case = await council_svc.get_case(case_id)
        if case is None or case.status != council_svc.OPEN or not council_svc.is_deadline_passed(case):
            return
        t = await council_svc.tally(case_id)
        if t.majority is not None or not t.missing_seats:
            await self.office.council.evaluate(guild_id, case_id)
            return
        positions = "\n".join(
            f"— член совета {v.member_index}: {'за' if v.vote == 'yes' else 'против'}. {(v.deliberation_text or '').strip()[:400]}"
            for v in t.votes
        ) or "— голосов нет"
        user = (
            f"{now_line()}\n[ СОВЕТ: СРОК ГОЛОСОВАНИЯ ИСТЁК — ТВОЙ ГОЛОС ВМЕСТО НЕ ПРОГОЛОСОВАВШИХ ]\n"
            f"Дело совета №{case_id}. Решение совета — большинством из 3. Не проголосовали места: "
            f"{', '.join(map(str, t.missing_seats))} — твой голос займёт их.\n"
            f"Поданные голоса:\n{positions}\n\nПоручение:\n{(case.content or '—')[:4000]}\n\nВынеси голос через cast_vote."
        )

        async def handler(vote: str, reasoning: str) -> str:
            return await self.office.council.record_elder_vote(guild_id, case_id, vote, reasoning)

        await self._vote_agent(_vote_tool(handler), await self.bot.law_text(guild_id)).run(
            [{"role": "user", "content": user}], force_tool="cast_vote")
        logger.info("Старейшина: голос по делу совета №%s подан", case_id)

    # --- Возвращённое дело (судьи разошлись) ---
    async def on_returned_case(self, guild_id: int, case_id: int, reason: str) -> None:
        await self._once(("returned", case_id), lambda: self._decide_returned(guild_id, case_id, reason))

    async def _decide_returned(self, guild_id: int, case_id: int, reason: str) -> None:
        case = await case_svc.get_case(guild_id, case_id)
        if case is None or case.stage != case_svc.RETURNED or case.returned_decision:
            return
        bot = self.bot
        n = case_svc.case_number(case)
        votes = await court_svc.get_votes(case.id)
        ctx = bot.agent_context(guild_id, extra={"mode": "returned", "current_case_id": case.id})
        agent = bot.make_agent(bot.load_system_prompt(), make_elder_tools(ctx, mode="returned"),
                               context_blocks=[await bot.law_text(guild_id)], max_tool_rounds=4, name="elder-returned")
        user = (
            f"{now_line()}\n[ ДЕЛО ВОЗВРАЩЕНО СТАРЕЙШИНАМ — ВЫНЕСИ РЕШЕНИЕ ]\n"
            f"Дело №{n} — {case_svc.type_label(case.case_type)}. Причина возврата: {reason}\n"
            f"Ранее старейшины возвращали его в суд: {case.returned_to_court_count or 0} раз (вернуть можно только один раз).\n"
            f"Голоса судей: {await self.office.court.vote_summary(self.office.guild(), votes)}\n"
            f"Обоснование старейшины при передаче в суд: {case.elder_reasoning or '—'}\n\n"
            f"Суть обращения:\n{case.initial_content or '—'}\n\n"
            "Вызови decide_returned_case: send_to_council (предпочтительно — совет исполнит), return_to_court (однократно, "
            "если суд нарушил процедуру и может решить по существу) или confirm_process (закрыть без исполнения)."
        )
        await agent.run([{"role": "user", "content": user}], finish_tool="decide_returned_case")

    # --- Апелляция ---
    async def on_appeal(self, guild_id: int, appeal_id: int) -> None:
        await self._once(("appeal", appeal_id), lambda: self._decide_appeal(guild_id, appeal_id))

    async def _decide_appeal(self, guild_id: int, appeal_id: int) -> None:
        loaded = await self.office.appeals.facts(appeal_id)
        if loaded is None:
            return
        appeal, case, facts = loaded
        if appeal.decided_at is not None:
            return
        await appeals_svc.mark_requested(appeal_id)
        n = case_svc.case_number(case)
        allowed = [d for d in appeals_svc.DECISIONS if appeals_svc.decision_problem(case, d) is None]

        async def decide_appeal(decision: str, reasoning: str) -> str:
            return await self.office.appeals.decide(appeal_id, decision, reasoning,
                                                    actor_id=self.bot.user.id if self.bot.user else None)

        tool = Tool(
            "decide_appeal",
            "Решение по апелляции. confirm_process — процедура суда соблюдена, решение суда в силе; "
            "return_to_court — однократно вернуть дело в суд с указанием нарушения процедуры; "
            "send_to_council — процесс суда корректен, передать одобренное судом дело на исполнение в совет. "
            "Код опубликует решение и выполнит передачу.",
            build_parameters({
                "decision": ("string", "Решение", allowed or list(appeals_svc.DECISIONS)),
                "reasoning": ("string", "Обоснование: какие факты процедуры проверены, есть ли нарушение (со ссылкой на статью)"),
            }),
            decide_appeal,
        )
        user = (
            f"{now_line()}\n[ АПЕЛЛЯЦИЯ НА РЕШЕНИЕ СУДА — ВЫНЕСИ РЕШЕНИЕ ]\n"
            f"Дело №{n} — {case_svc.type_label(case.case_type)}. Стадия: {case_svc.STAGE_LABELS.get(case.stage, case.stage)}.\n"
            f"Апеллянт: <@{appeal.appellant_id}>. Доводы:\n{appeal.grounds}\n\n"
            f"Факты процедуры суда (посчитаны кодом, им можно доверять):\n{json.dumps(facts, ensure_ascii=False, indent=1)}\n\n"
            f"Суть обращения:\n{(case.initial_content or '—')[:3000]}\n\n"
            "Старейшины проверяют только ПРОЦЕДУРУ суда (срок, кворум, кто голосовал, конфликт интересов), а не существо решения. "
            "Нарушение подтверждено фактами → return_to_court (если допустимо). Нарушений нет → confirm_process "
            "(или send_to_council, если суд одобрил и дело ещё не исполнялось). "
            f"Допустимые решения сейчас: {', '.join(allowed) or 'нет'}. Вызови decide_appeal."
        )
        agent = self.bot.make_agent(self.bot.load_system_prompt(), [tool], context_blocks=[await self.bot.law_text(guild_id)],
                                    max_tool_rounds=1, name="elder-appeal")
        await agent.run([{"role": "user", "content": user}], force_tool="decide_appeal")
        logger.info("Старейшина: апелляция по делу №%s рассмотрена", n)
