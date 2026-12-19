"""
Надзор старейшины за каналами суда, совета и других органов.

Проверки по ролям (кто вправе голосовать, публиковать решения, направлять указы) — детерминированные,
без LLM. Модель вызывается только там, где нужна оценка смысла (относится ли решение к реальному делу,
законно ли действие в прочих каналах), с отдельным коротким промптом и структурированным ответом.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from src.core.discord_guild import author_block, has_role, resolve_member
from src.core.tools import Tool, build_parameters
from src.services import cases as case_svc

if TYPE_CHECKING:
    from src.roles.elder.bot import ElderBot

logger = logging.getLogger("basuni.elder.oversight")


def _channel_key(config: Any, channel_id: int) -> str | None:
    for key, cid in config.channels().items():
        if cid == channel_id:
            return key
    return None


async def _llm_verdict(bot: "ElderBot", message: Any, member: Any, situation: str, *, with_law: bool) -> tuple[bool, str] | None:
    """Спросить модель: легитимно ли действие. None — модель не ответила."""
    verdict: dict[str, Any] = {}

    async def oversight_verdict(legitimate: bool, reason: str) -> str:
        verdict["legitimate"] = bool(legitimate)
        verdict["reason"] = (reason or "").strip()
        return "Принято."

    tool = Tool(
        "oversight_verdict", "Вердикт надзора: легитимно ли действие в канале и почему.",
        build_parameters({"legitimate": ("boolean", "true — легитимно, false — нарушение"),
                          "reason": ("string", "Кратко: почему (со ссылкой на статью, если нарушение)")}),
        oversight_verdict,
    )
    system = bot.load_prompt("elder_oversight.md") or "Ты — старейшина в режиме надзора. Оцени легитимность действия по закону сервера."
    blocks = [await bot.law_text(message.guild.id)] if with_law else []
    who, _ = author_block(member, getattr(message.author, "display_name", ""), message.author.id)
    user = (
        f"Канал: #{getattr(message.channel, 'name', message.channel.id)}\n{who}"
        f"{situation}\n\nСообщение:\n{(message.content or '')[:1500]}\n\nВынеси вердикт через oversight_verdict."
    )
    agent = bot.make_agent(system, [tool], context_blocks=blocks, max_tool_rounds=1, name="elder-oversight")
    try:
        await agent.run([{"role": "user", "content": user}], force_tool="oversight_verdict")
    except Exception:
        logger.exception("Надзор: ошибка модели")
        return None
    if "legitimate" not in verdict:
        return None
    return verdict["legitimate"], verdict.get("reason", "")


async def _reject(bot: "ElderBot", message: Any, reason: str, event: str = "interrupt") -> None:
    try:
        await message.add_reaction("👎")
    except Exception:
        pass
    await bot.log_event(message.guild.id, message.channel.id, message.id, message.author.id, event, reason[:500], None, legitimacy="rejected")
    if bot.config.role_config(bot.role_key).get("oversight_announce", False):
        await bot.court.post_decision(f"**Надзор:** действие в #{message.channel.name} от <@{message.author.id}> нелегитимно. {reason}")


async def handle_watched_message(bot: "ElderBot", message: Any) -> None:
    """Сообщение человека в отслеживаемом канале."""
    cfg = bot.config
    guild = message.guild
    member = await resolve_member(guild, message.author.id)
    channel_id = message.channel.id
    roles = cfg.role_ids()
    use_llm = bool(cfg.role_config(bot.role_key).get("oversight_llm", True))

    # Канал суда: голоса судей (детерминированно)
    if channel_id == bot.court.court_channel_id:
        await bot.court.handle_court_message(message, member)
        return

    key = _channel_key(cfg, channel_id)
    if channel_id == cfg.channel_for_role(bot.role_key, "notify_council"):
        if not has_role(member, roles.get("elder")):
            await _reject(bot, message, "Направлять указы на исполнение в совет вправе только старейшины.")
        else:
            await bot.log_event(guild.id, channel_id, message.id, message.author.id, "elder_order", (message.content or "")[:400], None, legitimacy="approved")
        return

    if key in ("court_decisions", "law_judicial_precedents"):
        if not has_role(member, roles.get("judge")):
            await _reject(bot, message, "Выносить решения суда и формировать прецеденты вправе только судьи.")
            return
        if use_llm:
            recent = await case_svc.cases_sent_to_court_or_council(guild.id)
            listing = "\n".join(
                f"№{case_svc.case_number(c)} — {case_svc.case_status_ru(c)} — {(c.initial_content or '').strip()[:150]}" for c in recent
            ) or "дел, переданных в суд, нет"
            situation = (
                "Судья опубликовал решение/прецедент. Проверь: относится ли оно к реальному делу, поступившему в суд. "
                "Решение «из головы», без поступившего запроса, нелегитимно.\nДела, переданные в суд:\n" + listing
            )
            verdict = await _llm_verdict(bot, message, member, situation, with_law=False)
            if verdict and not verdict[0]:
                await _reject(bot, message, verdict[1] or "Решение не относится к поступившему делу.")
                return
        await bot.log_event(guild.id, channel_id, message.id, message.author.id, "court_publication", (message.content or "")[:400], None, legitimacy="approved")
        return

    # Прочие каналы надзора (прокурор, КПП, рефералы и т.д.)
    if not use_llm or len((message.content or "").strip()) < 5:
        await bot.log_event(guild.id, channel_id, message.id, message.author.id, "message", (message.content or "")[:400], None)
        return
    verdict = await _llm_verdict(bot, message, member, "Оцени, легитимно ли это действие/обращение по закону сервера и полномочиям автора.", with_law=True)
    if verdict is None:
        await bot.log_event(guild.id, channel_id, message.id, message.author.id, "message", (message.content or "")[:400], None)
    elif verdict[0]:
        await bot.log_event(guild.id, channel_id, message.id, message.author.id, "message", (message.content or "")[:400], None, legitimacy="approved")
    else:
        await _reject(bot, message, verdict[1] or "Нарушение закона сервера.")
