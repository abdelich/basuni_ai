"""
Инструменты агента «Старейшина».

Решения — атомарные инструменты: модель вызывает ОДИН инструмент, а канцелярия (src/office) выполняет
все последствия (создать дело, опубликовать решение, отправить в суд, запустить срок).
Голос вместо отсутствующего судьи/члена совета и решение по апелляции — в decisions.py.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update

from src.core.agent_ctx import AgentContext
from src.core.db import get_db, utcnow
from src.core.discord_guild import (
    get_channel_content_async,
    get_guild_channels_json,
    get_guild_roles_and_members_json,
    get_member_roles_json_async,
)
from src.core.messaging import send_to_channel_id
from src.core.models import ElderCourtLog
from src.core.tools import Tool, build_parameters
from src.services import appeals as appeals_svc
from src.services.rules import PETITION_TYPES, ReturnedDecision, rejection_reason_problem
from src.services import cases as case_svc
from src.services import court as court_svc
from src.services import journal
from src.office.route import discord_time, next_steps

if TYPE_CHECKING:
    from src.roles.elder.bot import ElderBot

logger = logging.getLogger("basuni.elder.tools")

MONTHS_RU = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")


def now_line() -> str:
    now = datetime.now(timezone.utc)
    return f"Текущее время (UTC): {now.day} {MONTHS_RU[now.month - 1]} {now.year}, {now.hour:02d}:{now.minute:02d}."


def make_elder_tools(ctx: AgentContext, *, mode: str = "inbox") -> list[Tool]:
    """
    mode: inbox — обращение гражданина (решения по заявке, апелляция + справка);
          returned — решение по возвращённому делу (только decide_returned_case + справка).
    """
    bot: "ElderBot" = ctx.bot
    office = bot.office
    gid = ctx.guild_id
    state: dict[str, Any] = ctx.extra.setdefault("state", {})

    # ---------- Справочные ----------
    async def get_case(case_number: str) -> str:
        case = await case_svc.get_case_by_number(gid, case_number)
        if case is None:
            return f"Дело №{case_number} не найдено."
        votes = await court_svc.get_votes(case.id)
        summary = case_svc.case_summary(case, votes, events=await case_svc.history(case.id))
        appeal = await appeals_svc.appeal_for_case(case.id)
        if appeal is not None:
            summary["appeal"] = {"grounds": appeal.grounds[:500], "decision": appeal.decision, "reasoning": appeal.reasoning}
        return json.dumps(summary, ensure_ascii=False)

    async def list_cases(status: str = "open") -> str:
        st = None if status in ("all", "все", "") else status
        rows = await case_svc.list_cases(gid, st)
        if not rows:
            return "Дел нет."
        return "\n".join(
            f"№{case_svc.case_number(c)} — {case_svc.type_label(c.case_type)} — {case_svc.case_status_ru(c)} — "
            f"{(c.initial_content or '').strip()[:100]}"
            for c in rows
        )

    async def list_cases_in_court() -> str:
        rows = await case_svc.pending_court_cases(gid)
        if not rows:
            return "Сейчас суд не рассматривает ни одного дела."
        out = []
        for c in rows:
            votes = await court_svc.get_votes(c.id)
            out.append(f"№{case_svc.case_number(c)} — {case_svc.type_label(c.case_type)} — {case_svc.deadline_text(c)} — "
                       f"голосов: {len(votes)} — {(c.initial_content or '').strip()[:120]}")
        return "\n".join(out)

    async def list_cases_awaiting_elder() -> str:
        rows = await case_svc.cases_awaiting_elder(gid)
        if not rows:
            return "Дел, ожидающих решения старейшин, нет. (Дела попадают сюда, только если судьи разошлись.)"
        return "\n".join(
            f"№{case_svc.case_number(c)} — {case_svc.type_label(c.case_type)} — причина возврата: {c.returned_to_elder_reason} — "
            f"возвращалось в суд: {c.returned_to_court_count or 0} раз"
            for c in rows
        )

    async def get_roles_and_members() -> str:
        return get_guild_roles_and_members_json(bot, gid)

    async def get_member_roles(member_query: str) -> str:
        q = (member_query or "").strip().lower()
        if q in ("me", "я", "автор", "author", "себя") and ctx.extra.get("author_id"):
            return await get_member_roles_json_async(bot, gid, str(ctx.extra["author_id"]))
        return await get_member_roles_json_async(bot, gid, member_query)

    async def get_channels() -> str:
        return get_guild_channels_json(bot, gid)

    async def get_channel_content(channel_id: int, limit: int = 40) -> str:
        return await get_channel_content_async(bot, int(channel_id), limit=min(int(limit or 40), 50))

    async def get_court_report(limit: int = 20) -> str:
        async with get_db() as session:
            rows = (await session.execute(
                select(ElderCourtLog).where(ElderCourtLog.guild_id == gid).order_by(ElderCourtLog.id.desc()).limit(min(int(limit or 20), 50))
            )).scalars().all()
        if not rows:
            return "Журнал надзора пуст."
        return "\n".join(
            f"id={r.id} | {r.created_at} | ch={r.channel_id} | {r.event_type} | legitimacy={r.legitimacy or 'pending'} | {r.summary or ''}"
            for r in reversed(rows)
        )

    async def mark_court_log_legitimacy(log_id: str, legitimacy: str) -> str:
        leg = (legitimacy or "").strip().lower()
        if leg not in ("approved", "rejected"):
            return "legitimacy: approved или rejected."
        async with get_db() as session:
            res = await session.execute(
                update(ElderCourtLog).where(ElderCourtLog.id == int(log_id), ElderCourtLog.guild_id == gid)
                .values(legitimacy=leg, legitimacy_at=utcnow())
            )
        return "Отмечено." if (res.rowcount or 0) else f"Запись {log_id} не найдена."

    async def get_current_time() -> str:
        return now_line()

    # ---------- Решения по заявке гражданина ----------
    async def accept_petition(case_type: str, petition_text: str, reasoning: str) -> str:
        if ctx.extra.get("mode") != "inbox":
            return "Заявки принимаются только при обращении гражданина в канале старейшин."
        if state.get("petition_done"):
            return f"По этому сообщению решение уже принято ({state['petition_done']}). Повторно не вызывай."
        if case_type not in PETITION_TYPES:
            return f"case_type должен быть одним из: {', '.join(PETITION_TYPES)}."
        message_text = (ctx.extra.get("message_content") or "").strip()
        text = (petition_text or "").strip()
        # Защита от пересказа: если гражданин изложил суть в этом сообщении, в дело идут его слова целиком
        if len(message_text) >= 40 and len(text) < len(message_text) * 0.6:
            text = message_text
        if len(text) < 10:
            return "Текст заявки пуст. Возьми полный текст обращения гражданина (из этого или прошлых сообщений)."
        author_id = int(ctx.extra["author_id"])
        dup = await case_svc.find_duplicate(gid, author_id, text)
        if dup:
            state["petition_done"] = f"дубликат дела №{case_svc.case_number(dup)}"
            return (f"Такое обращение уже подано: дело №{case_svc.case_number(dup)} ({case_svc.case_status_ru(dup)}). "
                    "Новое дело не создано — сообщи гражданину номер и статус.")
        reasoning = (reasoning or "").strip() or "Заявка оформлена по процедуре (ст. 19)."
        case = await case_svc.create_case(
            gid, author_id, int(ctx.extra.get("channel_id") or 0), ctx.extra.get("thread_id"), text, case_type,
            decision="referendum_approved", reasoning=reasoning,
        )
        n = case_svc.case_number(case)
        state["petition_done"] = f"принято, дело №{n}"
        ctx.extra["current_case_id"] = case.id
        court = bot.config.court_settings()
        due = utcnow() + timedelta(minutes=court.deadline_minutes)
        await office.post_elder_decision(
            f"**По делу №{n}** ({case_svc.type_label(case_type)}, обратился <@{author_id}>): "
            f"принято решение — **одобрено, передано в суд**.\nПо причине: {reasoning}\n{next_steps(bot.config, due)}"
        )
        sent = await office.court.send_to_court(case, actor_id=bot.user.id if bot.user else None)
        if not sent:
            return f"Дело №{n} создано и решение опубликовано, НО канал суда не найден — в суд не отправлено. Сообщи об этом гражданину."
        return (f"Готово: дело №{n} создано, решение опубликовано в канале решений, дело передано в суд. "
                f"Срок суда — до {discord_time(due)}: вставь эту метку в ответ как есть, Discord покажет местное время.\n"
                f"Ответь гражданину своими словами: принято, дело №{n} в суде. И распиши по шагам, что будет дальше, "
                f"по блоку [ ПУТЬ ДЕЛА ]: суд (сколько судей, единогласно, до какого времени), что будет при «за», "
                f"«против» и если судьи разойдутся, затем совет (голосование и исполнение), апелляция. "
                f"Коротко, 4–6 строк, можно списком.")

    async def reject_petition(reasoning: str) -> str:
        if ctx.extra.get("mode") != "inbox":
            return "Отклонять заявки можно только при обращении гражданина в канале старейшин."
        if state.get("petition_done"):
            return f"По этому сообщению решение уже принято ({state['petition_done']}). Повторно не вызывай."
        problem = rejection_reason_problem(reasoning)
        if problem:
            return problem
        author_id = ctx.extra.get("author_id")
        state["petition_done"] = "отклонено"
        await office.post_elder_decision(
            f"**По обращению** <@{author_id}>: принято решение — **отклонено**.\nПо причине: {reasoning.strip()}"
        )
        return "Отказ опубликован в канале решений. Ответь гражданину: «Отклонено» и причину по закону."

    # ---------- Решение по возвращённому делу ----------
    async def decide_returned_case(case_number: str, decision: str, reasoning: str) -> str:
        case = await case_svc.get_case_by_number(gid, case_number)
        if case is None:
            return f"Дело №{case_number} не найдено."
        return await office.court.apply_returned_decision(case, decision, reasoning, actor_id=bot.user.id if bot.user else None)

    # ---------- Апелляция ----------
    async def file_appeal(case_number: str, grounds: str) -> str:
        if ctx.extra.get("mode") != "inbox":
            return "Апелляцию подаёт гражданин в канале старейшин."
        if state.get("appeal_done"):
            return f"Апелляция по этому сообщению уже обработана ({state['appeal_done']})."
        author_id = ctx.extra.get("author_id")
        if not ctx.extra.get("author_has_pmj"):
            return "Апелляцию вправе подать только гражданин с ПМЖ. Сообщи об этом гражданину."
        result = await office.appeals.file(gid, case_number, int(author_id), grounds)
        state["appeal_done"] = result[:80]
        return result

    # ---------- Передача в прокуратуру (по закону прокурор рассматривает обращения о нарушениях) ----------
    async def refer_to_prosecutor(summary: str, reason: str = "") -> str:
        if ctx.extra.get("mode") != "inbox":
            return "Передать в прокуратуру можно только обращение гражданина в канале старейшин."
        if state.get("referral_done"):
            return f"Это обращение уже передано ({state['referral_done']}). Повторно не вызывай."
        text = (summary or "").strip()
        if len(text) < 10:
            return "Опиши суть жалобы: кто, что нарушил, когда — словами гражданина."
        ids = bot.config.channel_ids_for_keys(["prosecutor_inbox"])
        if not ids:
            return "Приёмная прокуратуры не настроена (channels.prosecutor_inbox). Подскажи гражданину обратиться туда самому."
        author_id = ctx.extra.get("author_id")
        where = ctx.extra.get("thread_id") or ctx.extra.get("channel_id")
        link = f"https://discord.com/channels/{gid}/{where}/{ctx.extra.get('message_id')}" if where and ctx.extra.get("message_id") else ""
        content = (f"📨 **Старейшина передаёт обращение на рассмотрение прокуратуры**\n"
                   f"Обратился: <@{author_id}>\nСуть: {text}"
                   + (f"\nПочему передано: {reason.strip()}" if (reason or "").strip() else "")
                   + (f"\nИсходное сообщение: {link}" if link else ""))
        sent = await send_to_channel_id(bot, ids[0], content)
        if not sent:
            return "Не удалось отправить в приёмную прокуратуры (канал не найден). Подскажи гражданину обратиться туда самому."
        state["referral_done"] = "передано в прокуратуру"
        await journal.log_event(gid, ids[0], None, int(author_id) if author_id else None, "elder_referral_prosecutor",
                                text[:400], {"reason": (reason or "")[:400]}, legitimacy="approved")
        return ("Передано в приёмную прокуратуры. Скажи гражданину своими словами: передал прокурору, "
                "он проверит, есть ли состав нарушения, и решит, возбуждать ли дело.")

    # ---------- Список инструментов ----------
    info_tools = [
        Tool("get_case", "Дело по номеру №N: суть, где сейчас, срок суда, голоса судей, решения старейшин, апелляция, история. "
             "Единственный источник правды о деле — не выдумывай.",
             build_parameters({"case_number": ("string", "Номер дела (N из «дело №N»)")}), get_case),
        Tool("list_cases", "Список дел: open (открытые), closed (закрытые) или all.",
             build_parameters({"status": ("string", "open | closed | all", ["open", "closed", "all"])}, required=[]), list_cases),
        Tool("list_cases_in_court", "Дела, которые сейчас рассматривает суд (со сроками и числом голосов).",
             build_parameters({}, required=[]), list_cases_in_court),
        Tool("list_cases_awaiting_elder", "Дела, возвращённые старейшинам (судьи разошлись) и ждущие их решения.",
             build_parameters({}, required=[]), list_cases_awaiting_elder),
        Tool("get_roles_and_members", "Все роли сервера с участниками (кто судья, кто в совете и т.д.).",
             build_parameters({}, required=[]), get_roles_and_members),
        Tool("get_member_roles", "Роли участника по нику, имени, ID или «me» (автор сообщения).",
             build_parameters({"member_query": ("string", "Ник, имя, Discord ID или me")}), get_member_roles),
        Tool("get_channels", "Все текстовые каналы с категориями и доступом по ролям.",
             build_parameters({}, required=[]), get_channels),
        Tool("get_channel_content", "Последние сообщения канала по ID (например, решения суда или совета).",
             build_parameters({"channel_id": ("integer", "ID канала"), "limit": ("integer", "Сколько сообщений (≤50)")}, required=["channel_id"]),
             get_channel_content),
        Tool("get_court_report", "Журнал надзора: события в каналах суда/совета и их легитимность.",
             build_parameters({"limit": ("integer", "Сколько записей")}, required=[]), get_court_report),
        Tool("get_current_time", "Текущее время UTC.", build_parameters({}, required=[]), get_current_time),
    ]
    if mode == "returned":
        return info_tools + [
            Tool("decide_returned_case",
                 "Решение по делу, возвращённому старейшинам. send_to_council — передать в совет на исполнение (предпочтительно); "
                 "return_to_court — однократно вернуть в суд с указанием нарушения; confirm_process — подтвердить процесс суда и закрыть дело. "
                 "Код сам опубликует решение и выполнит передачу.",
                 build_parameters({
                     "case_number": ("string", "Номер дела"),
                     "decision": ("string", "Решение", [d.value for d in ReturnedDecision]),
                     "reasoning": ("string", "Твоё обоснование по закону сервера"),
                 }), decide_returned_case),
        ]
    return info_tools + [
        Tool("accept_petition",
             "ПРИНЯТЬ заявку гражданина (референдум, гражданская инициатива по ст. 19, законопроект) и передать в суд. "
             "Один вызов делает всё: создаёт дело с номером, публикует решение в канале решений, отправляет дело судьям и запускает срок. "
             "Вызывай, когда гражданин просит оформить/подать/передать, согласился на твоё предложение, или ты сам видишь "
             "в разговоре конкретное требование или предложение, которое должен рассмотреть суд.",
             build_parameters({
                 "case_type": ("string", "Тип заявки", list(PETITION_TYPES)),
                 "petition_text": ("string", "Полный текст заявки словами гражданина, без сокращений. Если суть была в его прошлых "
                                             "сообщениях, а сейчас он только согласился — собери текст из них."),
                 "reasoning": ("string", "Почему заявка принята (по закону, напр. ст. 19)"),
             }), accept_petition),
        Tool("reject_petition",
             "ОТКЛОНИТЬ заявку. Только по формальному основанию со ссылкой на статью закона (дубликат, нет ПМЖ, нарушение процедуры). "
             "Отказ по содержанию или морали не допускается. Публикует отказ в канале решений; дело не создаётся.",
             build_parameters({"reasoning": ("string", "Формальное основание со ссылкой на статью")}), reject_petition),
        Tool("file_appeal",
             "ЗАРЕГИСТРИРОВАТЬ АПЕЛЛЯЦИЮ гражданина на решение суда по делу №N (нарушение процедуры: срок, кворум, "
             "конфликт интересов, голосовал не судья). Допустимость (ПМЖ, срок подачи, одна апелляция на дело, решение суда есть) "
             "проверит код. Решение по апелляции старейшины вынесут отдельно после проверки фактов процедуры.",
             build_parameters({
                 "case_number": ("string", "Номер дела"),
                 "grounds": ("string", "Доводы гражданина: какое нарушение процедуры суда он видит (его словами)"),
             }), file_appeal),
        Tool("refer_to_prosecutor",
             "ПЕРЕДАТЬ В ПРОКУРАТУРУ жалобу гражданина на нарушение закона конкретным человеком (прокурор проверяет состав нарушения). "
             "Публикует обращение в приёмной прокуратуры с упоминанием гражданина и ссылкой на его сообщение. "
             "Не для заявок (законопроект, инициатива, референдум — это accept_petition) и не для мнений.",
             build_parameters({
                 "summary": ("string", "Суть жалобы словами гражданина: кто, что нарушил, когда, доказательства если есть"),
                 "reason": ("string", "Почему передаёшь прокурору (коротко, со ссылкой на статью, если есть)"),
             }, required=["summary"]), refer_to_prosecutor),
        Tool("mark_court_log_legitimacy", "Пометить запись журнала надзора: approved или rejected.",
             build_parameters({"log_id": ("string", "id записи"), "legitimacy": ("string", "approved | rejected", ["approved", "rejected"])}),
             mark_court_log_legitimacy),
    ]
