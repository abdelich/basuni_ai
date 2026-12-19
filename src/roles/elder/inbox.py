"""
Обращения граждан в канал старейшины: контекст для модели, вызов агента, ответ, память.
"""
from __future__ import annotations

import asyncio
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
from src.core.discord_guild import author_block, get_server_brief, has_role, resolve_member, roles_digest
from src.core.law_index import quote_articles
from src.core.messaging import send_long
from src.core.tools import Tool, build_parameters
from src.office.route import route_block
from src.office.situation import situation_block
from src.roles.elder.logic import (
    asks_about_law,
    asks_about_news,
    asks_about_process,
    asks_about_roles,
    asks_to_remind,
    is_emoji_only,
    law_topic_articles,
    looks_like_petition,
    requested_articles,
    resolve_choice,
    same_question,
    same_reply,
)
from src.roles.elder.tools import make_elder_tools, now_line
from src.services import cases as case_svc

if TYPE_CHECKING:
    from src.roles.elder.bot import ElderBot

logger = logging.getLogger("basuni.elder.inbox")

SKIP_REPLY_MARKER = "НЕТ"
INSULT_MARKER = "ОСКОРБЛЕНИЕ"
CONTEXT_MARKER = "КОНТЕКСТ:"

DEFAULT_SKIP_REPLY_PHRASES = ["Обращение не ко мне.", "Это не ко мне.", "Не ко мне — не отвечу."]
DEFAULT_EMPTY_REPLY = "Чем могу помочь? Опиши запрос — помогу по закону и процедуре (референдум, законопроект, ст. 19, статус дела)."

# Ответ говорит о действии, которого не было: просим модель исправиться (ответ должен совпадать с действиями)
_CLAIMS_TRANSFER_RE = re.compile(
    r"(передал|передала|передано|направил|направлено|отправил|отправлено)[^.!?\n]{0,40}\bсуд|дело\s*№\s*\d+\s*(создано|заведено)",
    re.IGNORECASE,
)
_CLAIMS_REJECT_RE = re.compile(r"^\W*(отклонен[оа]?|отклоняю)\b", re.IGNORECASE)  # вердикт в начале ответа
_CLAIMS_VNJ_RE = re.compile(r"(?<!не )(выдал|выдан|выдаю)[^.!?\n]{0,30}\bвнж|\bвнж\b(?! не)[^.!?\n]{0,20}(?<!не )\bвыдан",
                            re.IGNORECASE)
# «я опубликую его как прецедент», «внесу в закон»: законы и прецеденты публикует суд, не старейшина
_PUBLISH_VERBS = r"опубликую|размещу|выложу|издам"
_PROMISES_LAW_RE = re.compile(
    rf"(?<!не )\b({_PUBLISH_VERBS})\b[^.!?\n]{{0,40}}(?<!на )(?<!по )(?<!в )(?<!со )\b(закон[аеу]?|прецедент[аеу]?|стать[юя])\b"
    rf"|(?<!не )\bвнесу\b[^.!?\n]{{0,30}}\bв\s+закон|(?<!не )\b(напишу|составлю)\s+(новый\s+|этот\s+)?(закон|прецедент)"
    rf"|\b(законопроект\w*|закон|прецедент)\b[^.!?\n]{{0,40}}\bя\s+(?!не\b)({_PUBLISH_VERBS})\b",
    re.IGNORECASE,
)
ANSWER_KINDS = ("reply", "insult_only", "not_for_me")
# Справки: каждая — ещё один полный запрос к модели со всем контекстом. Больше MAX_INFO_CALLS за ход — отказ.
# kind=insult_only — только если модель сама поняла сообщение как оскорбление, а не как просьбу или вопрос
_REQUEST_WORDS_RE = re.compile(r"\b(хочет|требует|просит|спрашивает|предлагает|интересуется|уточняет|выбрал)", re.IGNORECASE)
INFO_TOOLS = {"get_case", "list_cases", "list_cases_in_court", "list_cases_awaiting_elder", "get_member_roles",
              "get_channels", "get_channel_content", "get_court_report"}
# Роли — в [ СЕРВЕР ], время — в сообщении, журнал надзора — не для граждан
INBOX_HIDDEN_TOOLS = {"get_roles_and_members", "get_current_time", "mark_court_log_legitimacy"}
MAX_INFO_CALLS = 2
# Одна справка этого вида за ход: модель любит проверять роли каждого человека и читать каналы по очереди
ONCE_PER_TURN = INFO_TOOLS - {"get_case"}
_PAST_NOTE = " Если ты рассказываешь о том, что было раньше, — ничего не вызывай, просто уточни формулировку."
# Морализаторские фразы (по правилам сервера старейшина не морализирует). Предложения со ссылкой на статью не трогаем.
_MORALIZING_RE = re.compile(
    r"(важно помнить|рекомендуется проявлять|помнить о правах|уважать (других|участников)|морал|нравствен|этичн|этическ|"
    r"дискриминац|толерантн|гуманн|права человека|если у вас есть (более )?конструктивн)",
    re.IGNORECASE,
)
_ARTICLE_RE = re.compile(r"(ст\.|стать[яеиюй])", re.IGNORECASE)
# Дежурные концовки gpt-4o-mini («Если есть вопросы — дай знать!»): режем последнюю фразу, если она только об этом
_BOILERPLATE_CLOSERS = (
    re.compile(r"^((так что|и|а|ну),?\s+)?если\b[^.!?]{0,100}\b(дай знать|спрашива(й|ть)|обраща(йся|ться)|пиши|задава(й|ть)|уточню|обсуд(им|ить))\b",
               re.IGNORECASE),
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


def action_mismatch(reply: str, state: dict[str, Any], content: str = "") -> str | None:
    """Ответ заявляет действие этого хода, которого инструменты не сделали. Возвращает указание модели или None."""
    done = str(state.get("petition_done") or "")
    if not done and _CLAIMS_TRANSFER_RE.search(reply) and not state.get("recent_case_warned"):
        return ("Ты написал, что передал обращение в суд, но в этом ходе не вызвал accept_petition — в суд ничего не ушло. "
                "Если решение — принять, вызови accept_petition сейчас; если нет — исправь ответ гражданину." + _PAST_NOTE)
    if not done and _CLAIMS_REJECT_RE.search(reply):
        return ("Ты ответил «отклонено», но не вызывал reject_petition — ничего не отклонено. Отклонять можно только заявку "
                "в суд и только по формальному основанию со статьёй. Если оснований нет — ответь гражданину по существу.")
    if not state.get("vnj_done") and "внж" in content.lower() and _CLAIMS_VNJ_RE.search(reply):
        return "Ты написал, что ВНЖ выдан, но grant_vnj не вызван — роль не выдана. Исправь ответ." + _PAST_NOTE
    if not done and _PROMISES_LAW_RE.search(reply):
        return ("Ты пообещал сам опубликовать или написать закон/прецедент. Старейшина этого не делает: после решения суда "
                "прецедент — следующую «Статья №N» в канале судебных прецедентов — публикует код суда, текст оформляет "
                "ИИ-судья; одобренный законопроект с пунктами становится статьёй закона. Исправь ответ.")
    return None


def limit_info_tools(tools: list[Tool], state: dict[str, Any], limit: int = MAX_INFO_CALLS,
                     hide: set[str] | frozenset[str] = frozenset()) -> list[Tool]:
    """Убрать лишние для граждан справки и ограничить число справок за ход (каждая — полный запрос к модели).
    hide — справки, ответ на которые код уже положил в сообщение (роли, сводка). После первого отказа — сразу ответ."""
    out: list[Tool] = []
    for tool in tools:
        if tool.name in INBOX_HIDDEN_TOOLS or tool.name in hide:
            continue  # скрытые и действия, о которых не просили
        if tool.name in INFO_TOOLS:
            def capped(_fn=tool.execute, _name=tool.name):
                async def run(**kwargs: Any) -> str:
                    state["info_calls"] = state.get("info_calls", 0) + 1
                    seen = state.setdefault("info_seen", set())
                    if state["info_calls"] >= limit:
                        state["info_refused"] = True  # лимит исчерпан — следующим раундом сразу ответ
                    if state["info_calls"] > limit or (_name in ONCE_PER_TURN and _name in seen):
                        state["info_refused"] = True
                        return ("Справок достаточно. Роли и люди — в [ СЕРВЕР ], дела — в [ ЧТО ПРОИСХОДИТ ]. "
                                "Отвечай через answer по тому, что уже знаешь.")
                    seen.add(_name)
                    return await _fn(**kwargs)
                return run
            tool = Tool(tool.name, tool.description, tool.parameters, capped())
        out.append(tool)
    return out


def make_answer_tool(box: dict[str, Any]) -> Tool:
    """Финальный инструмент: модель сначала формулирует, что поняла и на что опирается, и только потом пишет ответ."""
    async def answer(understood: str, basis: str, kind: str, reply: str, memory: str = "") -> str:
        box.update(understood=(understood or "").strip(), basis=(basis or "").strip(),
                   kind=kind if kind in ANSWER_KINDS else "reply", reply=(reply or "").strip(), memory=(memory or "").strip())
        return "Ответ отправлен гражданину."

    return Tool(
        "answer",
        "Твой ответ гражданину — последний шаг, ровно один раз. Сначала (если нужно) справочные инструменты и решения "
        "(accept_petition, refer_to_prosecutor, grant_vnj…), потом answer. Поля заполняй по порядку: сначала пойми, потом отвечай.",
        build_parameters({
            "understood": ("string", "Что человек хочет или спрашивает — одной фразой, с учётом прошлых сообщений разговора "
                                     "(например: «выбрал вариант 1 из моего списка — подаёт его», «спрашивает, независим ли "
                                     "прокурор от суда», «шутит цитатой»). Мат и грубость — не повод не понять суть."),
            "basis": ("string", "На что опираешься: номера статей, данные блоков [ СЕРВЕР ] / [ ПУТЬ ДЕЛА ] / [ ЧТО ПРОИСХОДИТ ], "
                                "результаты инструментов. Нормы нет — так и напиши: «в законе нет»."),
            "kind": ("string", "reply — обычный ответ (почти всегда); insult_only — сообщение целиком оскорбление тебя, без "
                               "вопроса, просьбы и предложения; not_for_me — сообщение явно обращено к другому человеку",
                     list(ANSWER_KINDS)),
            "reply": ("string", "Текст ответа гражданину, по-русски, в твоём тоне"),
            "memory": ("string", "Одна строка: о чём этот разговор, чтобы помнить дальше (необязательно)"),
        }, required=["understood", "basis", "kind", "reply"]),
        answer,
    )


def addressed_to_someone_else(message: Any, bot: Any) -> bool:
    """В сообщении упомянут другой человек, а старейшина — нет."""
    me = getattr(getattr(bot, "user", None), "id", None)
    mentioned = [getattr(u, "id", None) for u in (getattr(message, "mentions", None) or [])]
    return bool(mentioned) and me not in mentioned


def build_hints(content: str, history: list[dict[str, Any]], roles_list: str = "", situation: str = "",
                route: str = "", law: str = "") -> list[str]:
    """Подсказки модели, которые код вычисляет сам (дёшево и надёжно)."""
    hints: list[str] = []
    last_reply = next((m.get("content") or "" for m in reversed(history) if m.get("role") == "assistant"), "")
    last_question = next((m.get("content") or "" for m in reversed(history) if m.get("role") == "user"), "")
    if last_question and same_question(content, last_question):
        hints.append("Подсказка: человек переспрашивает то же, что в прошлом сообщении. Прошлый ответ не подошёл, или это "
                     "подкол/цитата. Не повторяй прошлый ответ — скажи иначе или ответь на шутку.")
    choice = resolve_choice(content, last_reply)
    if choice:
        hints.append(f"Подсказка: гражданин выбрал вариант {choice[0]} из твоего прошлого ответа: «{choice[1]}». "
                     f"Если это формулировка заявки — подавай её этим текстом (accept_petition), не переспрашивай.")
    if looks_like_petition(content):
        hints.append("Подсказка: сообщение похоже на заявку (законопроект/референдум/инициатива) — реши: accept_petition или reject_petition.")
    low = content.lower()
    if "апелляц" in low or "обжал" in low:
        hints.append("Подсказка: гражданин, похоже, обжалует решение суда — если указан номер дела и доводы, вызови file_appeal.")
    if asks_about_roles(content):
        hints.append("Подсказка: вопрос о ролях и людях — ответь по этой выписке с сервера целиком, ничего не пропуская "
                     "(справки не нужны):\n" + roles_list if roles_list else
                     "Подсказка: вопрос о ролях и людях — отвечай по списку ролей из [ СЕРВЕР ] (все роли и кто их носит).")
    if route and asks_about_process(content):
        hints.append("Подсказка: вопрос о пути дела — отвечай по этому описанию системы, а не по общим словам закона "
                     "(совет голосует и может отказать):\n" + route)
    if situation and asks_about_news(content):
        hints.append("Подсказка: вопрос о делах и о том, что происходит, — ответь по этой сводке (справки не нужны). "
                     "Кто из судей не голосовал — там же.\n" + situation)
    if asks_to_remind(content, last_reply):
        hints.append("Подсказка: просят поторопить судей — remind_judges(N) по делам в суде, где голосуют не все.")
    if law and asks_about_law(content):
        found = law_topic_articles(content, law)
        hints.append("Подсказка: вопрос о законе — ответ в блоке «ЗАКОН И ПРЕЦЕДЕНТЫ СЕРВЕРА», справки не нужны."
                     + (" По теме в законе: " + "; ".join(f"ст. {a.number} «{a.title[:80]}»" for a in found)
                        + ". Назови номер статьи и перескажи суть по пунктам; полный текст код пришлёт, если попросят "
                          "«полностью»." if found else
                        " Статьи с таким названием нет — поищи норму в тексте статей; если её нет, так и скажи."))
    if "внж" in low and any(w in low for w in ("выда", "дай", "дать", "получ")):
        hints.append("Подсказка: просят выдать ВНЖ — проверь, есть ли в законе статья, дающая это право старейшинам, и её условия; "
                     "если есть — grant_vnj, если нет — объясни, кто выдаёт ВНЖ по закону.")
    return hints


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

    last_reply = next((m.get("content") or "" for m in reversed(history) if m.get("role") == "assistant"), "")
    law = await bot.law_text(guild.id)

    # «Пришли статью целиком» — дословный текст из закона кодом: без пересказа и без запроса к модели
    last_question = next((m.get("content") or "" for m in reversed(history) if m.get("role") == "user"), "")
    articles = requested_articles(content, last_reply, law, last_question)
    if articles:
        labels = ", ".join(f"ст. {a.number} «{a.title[:60]}»" for a in articles)
        logger.info("Старейшина: прислал из закона полный текст — %s (без модели)", labels)
        try:
            await send_long(message.channel, quote_articles(articles), reference=message)
        except Exception:
            logger.exception("Не удалось отправить текст статьи")
        await remember(f"[Прислал из закона полный текст: {labels}]", branch_case_id)  # в памяти — ссылка, не весь текст
        return

    who, _ = author_block(member, author_name, message.author.id)
    brief = get_server_brief(bot, guild.id, cfg)
    situation = await situation_block(bot, guild.id, law)
    roles_list = roles_digest(guild, cfg, content) if asks_about_roles(content) else ""
    parts = [
        now_line(),
        build_memory_block(author_name, message.author.id, branch_summary,
                           case_svc.case_number(branch_case) if branch_case else None, other_branches, awaiting),
        who,
        *build_hints(content, history, roles_list, situation, route_block(cfg), law),
        f"Сообщение: {content}",
    ]
    user_turn = {"role": "user", "content": "\n".join(parts)}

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
        "last_reply": last_reply,
    })
    box: dict[str, Any] = {}
    state = ctx.extra.setdefault("state", {})
    hide = set()
    if roles_list:  # выписка ролей уже в сообщении
        hide |= {"get_member_roles", "get_channels", "get_channel_content", "get_court_report"}
    if asks_about_news(content):  # сводка уже в сообщении
        hide |= {"list_cases", "list_cases_in_court", "list_cases_awaiting_elder", "get_court_report"}
    if asks_about_law(content):  # закон уже в контексте, статьи по теме — в подсказке
        hide |= INFO_TOOLS
    if not asks_to_remind(content, ctx.extra["last_reply"]):  # напоминание судьям — только по просьбе гражданина
        hide.add("remind_judges")
    limit = 1 if (roles_list or asks_about_news(content)) else MAX_INFO_CALLS
    tools = limit_info_tools(make_elder_tools(ctx, mode="inbox"), state, limit=limit, hide=hide) + [make_answer_tool(box)]
    agent = bot.make_agent(bot.load_system_prompt(), tools,
                           context_blocks=[law, route_block(cfg), brief, situation], max_tool_rounds=5, name="elder",
                           require_tool=True, parallel_tool_calls=False, force_finish=lambda: bool(state.get("info_refused")))

    async def run_agent() -> AgentResult:
        try:
            result = await agent.run(history + [user_turn], finish_tool="answer")
            # Самопроверка: ответ должен совпадать с действиями и не повторять прошлый слово в слово
            draft = box.get("reply") or result.reply or ""
            problem = action_mismatch(draft, state, content)
            if not problem and last_reply and same_reply(draft, last_reply):
                problem = ("Ты почти дословно повторил свой прошлый ответ. Человек написал снова — значит, тот ответ не "
                           "подошёл, или это шутка/цитата. Ответь иначе: короче, по сути нового сообщения.")
            if result.ok and problem:
                logger.warning("Старейшина: прошу исправить ответ (%s)", problem[:70])
                box.clear()
                fix = await agent.run(history + [user_turn, {"role": "assistant", "content": draft},
                                                 {"role": "user", "content": f"[СИСТЕМА] {problem}"}], finish_tool="answer")
                result = AgentResult(reply=fix.reply, calls=result.calls + fix.calls, ok=fix.ok)
            return result
        except ModelUnavailable as e:
            logger.error("Старейшина не может ответить: %s", e)
            reply = ("Сейчас не могу ответить: у государства закончился бюджет на модель (баланс OpenAI). "
                     "Обращение не принято — повтори, когда администратор пополнит счёт."
                     if e.reason == "quota" else "Сейчас слишком много запросов к модели. Подожди минуту и повтори.")
            return AgentResult(reply=reply, ok=False)
        except Exception:
            logger.exception("Ошибка агента старейшины")
            return AgentResult(reply="Не получилось обработать обращение (ошибка модели). Повтори чуть позже.", ok=False)

    # Фраза-заглушка — только если ответ задерживается (обычно хватает индикатора «печатает…»)
    delay = float(rcfg.get("thinking_after_seconds", 0) or 0)
    phrases = list(rcfg.get("thinking_phrases") or [])
    async with message.channel.typing():
        task = asyncio.ensure_future(run_agent())
        if delay > 0 and phrases:
            done, _ = await asyncio.wait({task}, timeout=delay)
            if not done:
                try:
                    await message.reply(random.choice(phrases))
                except Exception:
                    pass
        result = await task

    if result.ok and box:
        logger.info("Старейшина понял: %s | основание: %s | тип: %s | инструменты: %s",
                    box.get("understood", "")[:200], box.get("basis", "")[:200], box.get("kind"), result.tools_called or "—")
    raw = box.get("reply") if (result.ok and box) else (result.reply or "")
    reply, context_line = split_context_line(raw or "")
    context_line = box.get("memory") or context_line
    if context_line:
        await save_branch_summary(bot.role_key, guild.id, channel_id, thread_id, message.author.id,
                                  context_line, case_id=ctx.extra.get("current_case_id"))
    if rcfg.get("strip_moralizing", True):
        reply = strip_moralizing(reply) if reply else reply
    if rcfg.get("strip_boilerplate", True):
        reply = strip_boilerplate_closers(reply) if reply else reply

    kind = box.get("kind", "reply")
    marker = reply.strip().upper().rstrip(".!")
    if marker == INSULT_MARKER:
        kind = "insult_only"
    elif marker == SKIP_REPLY_MARKER:
        kind = "not_for_me"
    # Вопрос, просьба или требование — не «только оскорбление», даже с матом: отвечаем по существу
    if kind == "insult_only" and marker != INSULT_MARKER and reply.strip() and (
            "?" in content or looks_like_petition(content) or _REQUEST_WORDS_RE.search(box.get("understood", ""))
            or set(result.tools_called) - {"answer"}):
        kind = "reply"
    if kind == "insult_only":
        phrases = list(rcfg.get("skip_reply_phrases") or DEFAULT_SKIP_REPLY_PHRASES)
        emojis = [str(e) for e in guild.emojis]
        reply = random.choice(phrases) if (random.random() < 0.5 or not emojis) else random.choice(emojis)
    elif kind == "not_for_me" and addressed_to_someone_else(message, bot):
        await remember("", ctx.extra.get("current_case_id"))  # не нам — молчим
        return
    elif not reply.strip() or marker == SKIP_REPLY_MARKER:
        reply = DEFAULT_EMPTY_REPLY

    try:
        await send_long(message.channel, reply, reference=message)
    except Exception:
        logger.exception("Не удалось отправить ответ старейшины")
    await remember(reply, ctx.extra.get("current_case_id"))
