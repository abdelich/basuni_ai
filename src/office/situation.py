"""
«Что происходит на сервере» — короткая сводка для старейшины на каждое обращение:
дела в работе (где, голоса, срок), голосования совета, недавно закрытые дела, последние статьи закона,
последние действия старейшины. Собирается кодом из базы и закона, без модели; подробности — инструментами.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from src.core.db import as_utc, get_db, utcnow
from src.core.law_index import latest_articles
from src.core.models import ElderCourtLog
from src.services import cases as case_svc
from src.services import council as council_svc
from src.services import court as court_svc

logger = logging.getLogger("basuni.office.situation")

HEADER = "[ ЧТО ПРОИСХОДИТ НА СЕРВЕРЕ ]"
ELDER_ACTIONS = {
    "elder_referral_prosecutor": "передал жалобу прокурору",
    "elder_grant_vnj": "выдал ВНЖ",
}


def _name(guild: Any, user_id: Any) -> str:
    member = guild.get_member(int(user_id)) if guild is not None and user_id else None
    return getattr(member, "display_name", None) or (f"<@{user_id}>" if user_id else "?")


def _short(text: str | None, limit: int = 110) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


async def _court_line(guild: Any, case: Any) -> str:
    votes = await court_svc.get_votes(case.id)
    tally = ", ".join(f"{_name(guild, v.judge_id)} — {'за' if v.vote == 'yes' else 'против'}" for v in votes) or "пока нет"
    return (f"— №{case_svc.case_number(case)} {case_svc.type_label(case.case_type)} от {_name(guild, case.author_id)}: "
            f"{case_svc.case_status_ru(case)}; голоса судей: {tally}. Суть: «{_short(case.initial_content)}»")


async def situation_block(bot: Any, guild_id: int, law_text: str = "", *, closed_days: int = 3, actions_hours: int = 24) -> str:
    guild = bot.get_guild(guild_id)
    now = utcnow()
    lines = [HEADER, "Сводка на сейчас, собрана из базы дел и закона. Подробности — get_case, list_cases."]
    try:
        open_cases = await case_svc.list_cases(guild_id, "open", limit=10)
        if open_cases:
            lines.append("Дела в работе:")
            for c in open_cases:
                lines.append(await _court_line(guild, c))
        else:
            lines.append("Дел в работе нет.")

        council_open = await council_svc.cases_with_status(guild_id, council_svc.OPEN)
        for cc in council_open[:5]:
            t = await council_svc.tally(cc.id)
            ref = ""
            if cc.elder_case_id:
                ec = await case_svc.get_case_by_id(cc.elder_case_id)
                ref = f" по делу №{case_svc.case_number(ec)}" if ec else ""
            due = as_utc(cc.deadline_at)
            lines.append(f"— Совет голосует{ref}: за {t.yes}, против {t.no}, не проголосовали мест: {len(t.missing_seats)}"
                         + (f", срок до {due:%d.%m %H:%M} UTC" if due else "") + f". Суть: «{_short(cc.content)}»")

        since = now - timedelta(days=closed_days)
        closed = [c for c in await case_svc.list_cases(guild_id, "closed", limit=10)
                  if (as_utc(c.updated_at) or since) >= since]  # updated_at из SQLite — naive UTC
        if closed:
            lines.append(f"Закрыты за {closed_days} сут.:")
            lines.extend(f"— №{case_svc.case_number(c)}: {case_svc.case_status_ru(c)}. «{_short(c.initial_content, 80)}»"
                         for c in closed[:5])

        async with get_db() as session:
            rows = (await session.execute(
                select(ElderCourtLog).where(
                    ElderCourtLog.guild_id == guild_id,
                    ElderCourtLog.event_type.in_(tuple(ELDER_ACTIONS)),
                    ElderCourtLog.created_at >= (now - timedelta(hours=actions_hours)).replace(tzinfo=None),
                ).order_by(ElderCourtLog.id.desc()).limit(6)
            )).scalars().all()
        if rows:
            lines.append(f"Твои действия за {actions_hours} ч:")
            lines.extend(f"— {ELDER_ACTIONS[r.event_type]} (обратился {_name(guild, r.author_id)}): {_short(r.summary, 90)}"
                         for r in reversed(rows))
    except Exception:
        logger.exception("Не удалось собрать сводку по делам")

    recent = latest_articles(law_text, 3)
    if recent:
        lines.append("Последние статьи закона (самые новые в конце): "
                     + "; ".join(f"ст. {a.number} «{_short(a.title, 60)}»" for a in recent) + ".")
    return "\n".join(lines)
