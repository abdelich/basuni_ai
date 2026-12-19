"""
Обращения граждан в канал старейшины: контекст для модели, вызов агента, ответ, память.
"""
from __future__ import annotations

import logging
import random
import re
from typing import TYPE_CHECKING, Any

from src.core.agent import AgentResult, ModelUnavailable
from src.core.conversation_memory import (
    load_all_branch_summaries,
    load_branch_summary,
    load_recent_messages,
    save_branch_summary,
    save_message,
)
from src.core.discord_guild import author_block, get_server_brief, has_role, resolve_member
from src.office.route import route_block
from src.core.messaging import send_long
from src.roles.elder.logic import is_emoji_only, looks_like_petition
from src.roles.elder.tools import make_elder_tools, now_line
from src.services import cases as case_svc

if TYPE_CHECKING:
    from src.roles.elder.bot import ElderBot

logger = logging.getLogger("basuni.elder.inbox")

SKIP_REPLY_MARKER = "НЕТ"
INSULT_MARKER = "ОСКОРБЛЕНИЕ"
CONTEXT_MARKER = "КОНТЕКСТ:"

DEFAULT_THINKING_PHRASES = ["Дай подумать…", "Сейчас посмотрю закон и вернусь с ответом.", "Минуту, разбираю обращение."]
DEFAULT_SKIP_REPLY_PHRASES = ["Обращение не ко мне.", "Это не ко мне.", "Не ко мне — не отвечу."]
DEFAULT_EMPTY_REPLY = "Чем могу помочь? Опиши запрос — помогу по закону и процедуре (референдум, законопроект, ст. 19, статус дела)."

# Модель сказала гражданину, что передала дело, но не вызвала accept_petition — просим её исправиться
_CLAIMS_TRANSFER_RE = re.compile(
    r"(передал|передала|передано|направил|направлено|отправил|отправлено)[^.!?\n]{0,40}\bсуд|дело\s*№\s*\d+\s*(создано|заведено)",
    re.IGNORECASE,
)
# Морализаторские фразы (по правилам сервера старейшина не морализирует). Предложения со ссылкой на статью не трогаем.
_MORALIZING_RE = re.compile(
    r"(важно помнить|рекомендуется проявлять|помнить о правах|уважать (других|участников)|морал|нравствен|этичн|этическ|"
    r"дискриминац|толерантн|гуманн|права человека|если у вас есть (более )?конструктивн)",
    re.IGNORECASE,
)
_ARTICLE_RE = re.compile(r"(ст\.|стать[яеиюй])", re.IGNORECASE)
# Дежурные концовки gpt-4o-mini («Если есть вопросы — дай знать!»): режем последнюю фразу, если она только об этом
_BOILERPLATE_CLOSERS = (
    re.compile(r"^если\b[^.!?]{0,100}\b(дай знать|спрашивай|обращайся|пиши|задавай)\b", re.IGNORECASE),
    re.compile(r"^если\b[^.!?]*\b(вопрос|тем[аыу]?\b)[^.!?]*\b(могу помочь|помогу)", re.IGNORECASE),
    re.compile(r"^(не стесняйся|обращайся|удачи|буду рад|дай знать|спрашивай)\b", re.IGNORECASE),
)


def strip_moralizing(reply: str) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", reply.strip())
    kept = [s for s in sentences if not (_MORALIZING_RE.search(s) and not _ARTICLE_RE.search(s))]
    if len(kept) == len(sentences):
        return reply
    text = " ".join(kept).strip()
    return text  # пусто → ниже уйдёт DEFAULT_EMPTY_REPLY


def strip_boilerplate_closers(reply: str) -> str:
    """Убрать с конца до двух дежурных фраз вида «Если есть вопросы — спрашивай!». Ответ целиком из них не трогаем."""
    text = reply.rstrip()
    for _ in range(2):
        parts = re.split(r"(?<=[.!?])\s+|\n+", text)  # фразы и строки: список часто кончается без точки
        if len(parts) < 2 or not any(p.search(parts[-1].strip()) for p in _BOILERPLATE_CLOSERS):
            break
        text = text[: text.rfind(parts[-1])].rstrip()
    return text or reply


def split_context_line(reply: str) -> tuple[str, str | None]:
    """Вырезать строку «КОНТЕКСТ: …» (память ветки) из ответа."""
    idx = reply.upper().find(CONTEXT_MARKER)
    if idx < 0:
        return reply, None
    after = reply[idx + len(CONTEXT_MARKER):]
    line, _, rest = after.partition("\n")
    cleaned = (reply[:idx].rstrip() + ("\n" + rest.strip() if rest.strip() else "")).strip()
    return cleaned, line.strip() or None


def build_memory_block(author_name: str, author_id: int, branch_summary: str | None, branch_case_number: int | None,
                       other_branches: list[dict], awaiting_numbers: list[int]) -> str:
    lines = ["[ ПАМЯТЬ ]", f"С тобой пишет {author_name} (id {author_id})."]
    if branch_summary:
        lines.append(f"О чём эта ветка разговора: {branch_summary}")
    if branch_case_number:
        lines.append(f"Последнее дело в этой ветке: №{branch_case_number} (подробности — get_case).")
    others = [b for b in other_branches if b.get("author_id") != author_id][:6]
    if others:
        lines.append("Другие активные разговоры:")
        lines.extend(f"  — #{b['channel_name']}, автор {b['author_id']}: {(b['summary'] or '')[:120]}" for b in others)
    if awaiting_numbers:
        lines.append("Дела, ожидающие решения старейшин: " + ", ".join(f"№{n}" for n in awaiting_numbers) + ".")
    return "\n".join(lines)


async def handle_inbox_message(bot: "ElderBot", message: Any) -> None:
    guild = message.guild
    cfg = bot.config
    rcfg = cfg.role_config(bot.role_key)
    member = await resolve_member(guild, message.author.id)

    pmj_role = cfg.role_ids().get("pmj") or 0
    if pmj_role and not has_role(member, pmj_role):
        await message.reply("К старейшинам могут обращаться только граждане с ПМЖ. У вас нет статуса ПМЖ.")
        return

    content = (message.content or "").strip()
    if not content:
        return
    if getattr(message.channel, "parent_id", None):
        channel_id, thread_id = message.channel.parent_id, message.channel.id
    else:
        channel_id, thread_id = message.channel.id, None
    author_name = getattr(message.author, "display_name", None) or message.author.name

    async def remember(reply: str, case_id: int | None = None) -> None:
        await save_message(bot.role_key, guild.id, channel_id, thread_id, case_id, message.id, message.author.id,
                           author_name, "user", content)
        if reply:
            await save_message(bot.role_key, guild.id, channel_id, thread_id, case_id, None, message.author.id,
                               None, "assistant", reply)

    # Только эмодзи — отвечаем эмодзи без модели
    if is_emoji_only(content):
        emojis = [str(e) for e in guild.emojis] or ["🙂", "👍", "📜", "⚖️"]
        reply = random.choice(emojis)
        await message.reply(reply)
        await remember(reply)
        return

    branch_summary, branch_case_id = await load_branch_summary(bot.role_key, guild.id, channel_id, thread_id, message.author.id)
    branch_case = await case_svc.get_case(guild.id, branch_case_id) if branch_case_id else None
    history = await load_recent_messages(bot.role_key, guild.id, channel_id, thread_id, limit=20, author_id=message.author.id)
    channel_names = {ch.id: ch.name for ch in guild.text_channels}
    other_branches = await load_all_branch_summaries(bot.role_key, guild.id, limit=8, channel_names=channel_names)
    awaiting = [case_svc.case_number(c) for c in await case_svc.cases_awaiting_elder(guild.id)]

    who, _ = author_block(member, author_name, message.author.id)
    parts = [
        now_line(),
        build_memory_block(author_name, message.author.id, branch_summary,
                           case_svc.case_number(branch_case) if branch_case else None, other_branches, awaiting),
        who,
    ]
    if looks_like_petition(content):
        parts.append("Подсказка: сообщение похоже на заявку (законопроект/референдум/инициатива) — реши: accept_petition или reject_petition.")
    if "апелляц" in content.lower() or "обжал" in content.lower():
        parts.append("Подсказка: гражданин, похоже, обжалует решение суда — если указан номер дела и доводы, вызови file_appeal.")
    parts.append(f"Сообщение: {content}")
    user_turn = {"role": "user", "content": "\n".join(parts)}

    law = await bot.law_text(guild.id)
    brief = get_server_brief(bot, guild.id, cfg)
    ctx = bot.agent_context(guild.id, extra={
        "mode": "inbox",
        "author_id": message.author.id,
        "author_name": author_name,
        "channel_id": channel_id,
        "thread_id": thread_id,
        "message_id": message.id,
        "message_content": content,
        "current_case_id": branch_case_id,
        "author_has_pmj": True,  # без ПМЖ обращение отклонено выше
    })
    agent = bot.make_agent(bot.load_system_prompt(), make_elder_tools(ctx, mode="inbox"),
                           context_blocks=[law, route_block(cfg), brief], max_tool_rounds=8, name="elder")

    threshold = int(rcfg.get("thinking_only_over_chars", 40) or 40)
    if len(content) > threshold:
        phrases = list(rcfg.get("thinking_phrases") or DEFAULT_THINKING_PHRASES)
        try:
            await message.reply(random.choice(phrases))
        except Exception:
            pass

    async with message.channel.typing():
        try:
            result = await agent.run(history + [user_turn])
            state = ctx.extra.get("state", {})
            # Самопроверка: «передал в суд» без вызова accept_petition = в суд ничего не ушло
            if result.ok and not state.get("petition_done") and _CLAIMS_TRANSFER_RE.search(result.reply or ""):
                logger.warning("Старейшина заявил о передаче в суд без accept_petition — прошу исправиться")
                fix = await agent.run(history + [user_turn, {"role": "assistant", "content": result.reply}, {
                    "role": "user",
                    "content": "[СИСТЕМА] Ты написал, что передал обращение в суд, но не вызвал accept_petition — в суд ничего "
                               "не ушло. Если решение — принять, вызови accept_petition сейчас и ответь заново; если нет — "
                               "исправь ответ гражданину.",
                }])
                result = AgentResult(reply=fix.reply, calls=result.calls + fix.calls, ok=fix.ok)
        except ModelUnavailable as e:
            logger.error("Старейшина не может ответить: %s", e)
            reply = ("Сейчас не могу ответить: у государства закончился бюджет на модель (баланс OpenAI). "
                     "Обращение не принято — повтори, когда администратор пополнит счёт."
                     if e.reason == "quota" else "Сейчас слишком много запросов к модели. Подожди минуту и повтори.")
            result = AgentResult(reply=reply, ok=False)
        except Exception:
            logger.exception("Ошибка агента старейшины")
            result = AgentResult(reply="Не получилось обработать обращение (ошибка модели). Повтори чуть позже.", ok=False)

    reply, context_line = split_context_line(result.reply or "")
    if context_line:
        await save_branch_summary(bot.role_key, guild.id, channel_id, thread_id, message.author.id,
                                  context_line, case_id=ctx.extra.get("current_case_id"))
    if rcfg.get("strip_moralizing", True):
        reply = strip_moralizing(reply) if reply else reply
    if rcfg.get("strip_boilerplate", True):
        reply = strip_boilerplate_closers(reply) if reply else reply

    marker = reply.strip().upper().rstrip(".!")
    if marker == INSULT_MARKER:
        phrases = list(rcfg.get("skip_reply_phrases") or DEFAULT_SKIP_REPLY_PHRASES)
        emojis = [str(e) for e in guild.emojis]
        reply = random.choice(phrases) if (random.random() < 0.5 or not emojis) else random.choice(emojis)
    elif marker == SKIP_REPLY_MARKER or not reply.strip():
        reply = DEFAULT_EMPTY_REPLY

    try:
        await send_long(message.channel, reply, reference=message)
    except Exception:
        logger.exception("Не удалось отправить ответ старейшины")
    await remember(reply, ctx.extra.get("current_case_id"))
