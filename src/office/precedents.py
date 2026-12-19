"""
Автоматические судебные прецеденты: каждое решение суда (одобрено / отклонено) публикуется
в канал судебных прецедентов с номером, сутью, голосами и обоснованием судей.
Канал входит в закон сервера, поэтому следующие решения учитывают прецеденты (кэш закона сбрасывается).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from src.core.law import law_cache
from src.services import cases as case_svc
from src.services import court as court_svc
from src.services import precedents as precedent_svc

if TYPE_CHECKING:
    from src.office import Office

logger = logging.getLogger("basuni.office.precedents")

SCAN_LIMIT = 200


async def scan_headers(channel: Any, limit: int = SCAN_LIMIT) -> list[str]:
    texts: list[str] = []
    if channel is None:
        return texts
    try:
        async for msg in channel.history(limit=limit):
            texts.append(msg.content or "")
    except Exception as e:
        logger.warning("Не удалось прочитать канал прецедентов: %s", e)
    return texts


async def last_article_number(channel: Any) -> int:
    """Последний номер статьи закона в канале (по заголовкам «Статья №N»)."""
    return precedent_svc.max_header_number(await scan_headers(channel), precedent_svc.ARTICLE_HEADER_RE)


def format_precedent(number: int, case: Any, outcome: str, votes: list[Any], name_of) -> str:
    n = case_svc.case_number(case)
    gist = (case.initial_content or "—").strip()
    gist = gist[:700] + ("…" if len(gist) > 700 else "")
    elder = any(v.source == court_svc.ELDER for v in votes)
    result = "одобрено" if outcome == court_svc.APPROVED else "отклонено"
    vote_line = "; ".join(f"{name_of(v)} — {'за' if v.vote == 'yes' else 'против'}" for v in votes) or "—"
    reasons = [f"— {name_of(v)}: {(v.reasoning or '').strip()[:600]}" for v in votes if (v.reasoning or "").strip()]
    date = case.court_decided_at.strftime("%d.%m.%Y") if case.court_decided_at else ""
    return (
        f"**Судебный прецедент №{number}**\n"
        f"Дело №{n} · {case_svc.type_label(case.case_type)}{' · ' + date if date else ''}\n"
        f"**Предмет:** {gist}\n"
        f"**Решение суда:** {result}"
        + (" (с голосом старейшины вместо отсутствующего судьи — срок суда истёк)" if elder else "") + "\n"
        f"**Голоса:** {vote_line}\n"
        + ("**Обоснование:**\n" + "\n".join(reasons) if reasons else "")
    ).rstrip()


class PrecedentPublisher:
    def __init__(self, office: "Office") -> None:
        self.office = office

    def _channel_id(self) -> int | None:
        return self.office.config.channels().get(self.office.config.precedent_settings().channel_key)

    async def publish(self, case: Any, outcome: str, votes: list[Any]) -> int | None:
        settings = self.office.config.precedent_settings()
        if not settings.enabled or outcome not in (court_svc.APPROVED, court_svc.REJECTED):
            return None
        if outcome == court_svc.REJECTED and not settings.include_rejected:
            return None
        channel_id = self._channel_id()
        channel = self.office.gateway.get_channel(channel_id, "court")
        if channel is None:
            logger.warning("Канал прецедентов недоступен — прецедент по делу №%s не опубликован", case_svc.case_number(case))
            return None
        if await precedent_svc.for_case(case.guild_id, case.id) is not None:
            return None
        scanned = precedent_svc.max_header_number(await scan_headers(channel), precedent_svc.PRECEDENT_HEADER_RE)
        number = max(scanned, await precedent_svc.max_db_number(case.guild_id)) + 1
        record = await precedent_svc.reserve(case.guild_id, case.id, number, outcome)
        if record is None:
            return None
        fresh = await case_svc.get_case_by_id(case.id) or case
        guild = self.office.guild()
        court = self.office.court

        def name_of(v: Any) -> str:
            return court._name(guild, v.judge_id, v.source) + (" (ИИ)" if v.source == court_svc.AI else "")

        sent = await self.office.gateway.send("court", channel_id, format_precedent(number, fresh, outcome, votes, name_of))
        await precedent_svc.set_message(record.id, sent[0].id if sent else None)
        law_cache.invalidate(case.guild_id)
        await case_svc.add_event(case, "precedent", details={"number": number})
        logger.info("Дело №%s: опубликован судебный прецедент №%s", case_svc.case_number(case), number)
        return number
