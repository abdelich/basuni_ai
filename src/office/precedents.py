"""
Автоматические судебные прецеденты (ст. 19 гос-образующих прецедентов: «решения суда становятся прецедентами
автоматически»). Каждое решение суда (одобрено / отклонено) публикуется в канал судебных прецедентов
как следующая статья в общей нумерации канала — в том же виде, что уже принятые статьи:

    **Статья №N. Название**

    1) …
    2) …

- одобренный законопроект с пронумерованными положениями → статья закона (совет её не дублирует);
- остальные решения → «Дело №M: предмет»: предмет, решение суда, голоса, обоснование.

Текст оформляет ИИ-судья (по конституции прецеденты формирует суд), без него — шаблон по тексту дела.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from src.core.law import law_cache
from src.services import cases as case_svc
from src.services import court as court_svc
from src.services import precedents as precedent_svc

if TYPE_CHECKING:
    from src.office import Office

logger = logging.getLogger("basuni.office.precedents")

SCAN_LIMIT = 200
_PROVISION_RE = re.compile(r"^\s*(\d{1,2})\s*[).]\s*(.+)$")
_INLINE_PROVISION_RE = re.compile(r"(?:^|\s)(\d{1,2})\s*\)\s*")
_BULLET_RE = re.compile(r"^\s*[-•*—–]\s+(.+)$")


@dataclass
class Draft:
    """Черновик статьи: название и пункты (без номера статьи)."""
    title: str
    points: list[str] = field(default_factory=list)
    footer: str = ""


# Оформитель черновика (ИИ-судья): (kind, case, outcome, votes, template) → Draft | None
Drafter = Callable[[str, Any, str, list[Any], Draft], Awaitable["Draft | None"]]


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


async def last_article_number(channel: Any, guild_id: int | None = None) -> int:
    """Последний номер статьи в канале (по заголовкам «Статья №N») и в учёте прецедентов."""
    scanned = precedent_svc.max_header_number(await scan_headers(channel), precedent_svc.ARTICLE_HEADER_RE)
    db = await precedent_svc.max_db_number(guild_id) if guild_id is not None else 0
    return max(scanned, db)


def split_provisions(text: str) -> tuple[str, list[str]]:
    """Преамбула и пронумерованные положения законопроекта («1) …», «2. …»). Положений нет — пустой список."""
    lines = (text or "").strip().splitlines()
    preamble: list[str] = []
    points: list[str] = []
    for line in lines:
        m = _PROVISION_RE.match(line)
        if m:
            points.append(m.group(2).strip())
        elif points and line.strip():
            points[-1] += " " + line.strip()
        elif not points:
            preamble.append(line.strip())
    if not points:
        # Положения в одну строку: «Законопроект о X: 1) …; 2) …»
        parts = _INLINE_PROVISION_RE.split(text or "")
        if len(parts) >= 3:
            preamble = [parts[0]]
            points = [p.strip(" ;,.") for p in parts[2::2] if p.strip(" ;,.")]
    if not points:
        head, points = _unnumbered_provisions(lines)
        if points:
            preamble = [head]
    return " ".join(p for p in preamble if p).strip(" :;-"), points


def _unnumbered_provisions(lines: list[str]) -> tuple[str, list[str]]:
    """Положения без номеров: список «- …» или «Законопроект о X:» и дальше по строке на положение.
    При копировании из Discord и редакторов номера списка часто теряются. Абзац без заголовка с двоеточием —
    не положения: «Законопроект о лишении роли у X» с пояснением остаётся записью решения."""
    rows = [line.strip() for line in lines if line.strip()]
    first_bullet = next((i for i, row in enumerate(rows) if _BULLET_RE.match(row)), None)
    if first_bullet is not None:
        points: list[str] = []
        for row in rows[first_bullet:]:
            m = _BULLET_RE.match(row)
            if m:
                points.append(m.group(1).strip())
            else:
                points[-1] += " " + row
        if len(points) >= 2:
            return " ".join(rows[:first_bullet]), points
    if len(rows) >= 3 and rows[0].endswith(":"):
        return rows[0], rows[1:]
    return "", []


def _short(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def vote_line(votes: list[Any], name_of: Callable[[Any], str]) -> str:
    return "; ".join(f"{name_of(v)} — {'за' if v.vote == 'yes' else 'против'}" for v in votes) or "—"


def reasoning_line(votes: list[Any], name_of: Callable[[Any], str], limit: int = 900) -> str:
    parts = [f"{name_of(v)}: {_short(v.reasoning, 400)}" for v in votes if (v.reasoning or "").strip()]
    return _short(" ".join(parts), limit) if parts else ""


def template_draft(kind: str, case: Any, outcome: str, votes: list[Any], name_of: Callable[[Any], str]) -> Draft:
    """Черновик без модели."""
    n = case_svc.case_number(case)
    elder = any(v.source == court_svc.ELDER for v in votes)
    if kind == precedent_svc.LAW:
        preamble, points = split_provisions(case.initial_content or "")
        if points:
            footer = (f"_Принято судом по делу №{n}"
                      + (" с голосом старейшины вместо отсутствующего судьи" if elder else "") + "._")
            return Draft(_short(preamble or f"Закон по делу №{n}", 150), points, footer)
    subject = _short((case.initial_content or "—").split("\n")[0], 90)
    result = "одобрено" if outcome == court_svc.APPROVED else "отклонено"
    points = [
        f"Предмет: {_short(case.initial_content or '—', 600)}",
        f"Решение суда: {result}" + (" (с голосом старейшины вместо отсутствующего судьи — срок суда истёк)." if elder else "."),
        f"Голоса: {vote_line(votes, name_of)}.",
    ]
    reasons = reasoning_line(votes, name_of)
    if reasons:
        points.append(f"Обоснование: {reasons}")
    return Draft(f"Дело №{n}: {subject}", points)


def format_article(number: int, draft: Draft) -> str:
    points = "\n".join(f"{i}) {p.strip()}" for i, p in enumerate(draft.points, 1))
    text = f"**Статья №{number}. {draft.title.strip()}**\n\n{points}"
    return text + (f"\n\n{draft.footer}" if draft.footer else "")


class PrecedentPublisher:
    def __init__(self, office: "Office") -> None:
        self.office = office
        self._drafter: Drafter | None = None

    def set_drafter(self, drafter: Drafter | None) -> None:
        """ИИ-судья регистрирует оформителя статей (по конституции прецеденты формирует суд)."""
        self._drafter = drafter

    def _channel_id(self) -> int | None:
        return self.office.config.channels().get(self.office.config.precedent_settings().channel_key)

    @staticmethod
    def kind_for(case: Any, outcome: str) -> str:
        """law — одобренный законопроект с положениями «1) …»; иначе запись решения. «Законопроект о лишении роли
        у X» без положений — это решение по конкретному делу, а не закон."""
        if outcome == court_svc.APPROVED and case.case_type == "bill" and split_provisions(case.initial_content or "")[1]:
            return precedent_svc.LAW
        return precedent_svc.DECISION

    async def publish(self, case: Any, outcome: str, votes: list[Any]) -> int | None:
        """Опубликовать прецедент по решению суда. Возвращает номер статьи или None."""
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
        fresh = await case_svc.get_case_by_id(case.id) or case
        kind = self.kind_for(fresh, outcome)
        guild = self.office.guild()
        court = self.office.court

        def name_of(v: Any) -> str:
            return court._name(guild, v.judge_id, v.source) + (" (ИИ)" if v.source == court_svc.AI else "")

        draft = template_draft(kind, fresh, outcome, votes, name_of)
        if self._drafter is not None and settings.use_llm:
            try:
                drafted = await self._drafter(kind, fresh, outcome, votes, draft)
                if drafted is not None and drafted.title.strip() and drafted.points:
                    drafted.footer = drafted.footer or draft.footer
                    draft = drafted
            except Exception:
                logger.exception("Оформление прецедента моделью не удалось — публикую по шаблону")
        number = await last_article_number(channel, case.guild_id) + 1
        record = await precedent_svc.reserve(case.guild_id, case.id, number, outcome, kind)
        if record is None:
            return None
        sent = await self.office.gateway.send("court", channel_id, format_article(number, draft))
        await precedent_svc.set_message(record.id, sent[0].id if sent else None)
        law_cache.invalidate(case.guild_id)
        await case_svc.add_event(case, "precedent", details={"article": number, "kind": kind})
        logger.info("Дело №%s: опубликован прецедент — Статья №%s (%s)", case_svc.case_number(case), number, kind)
        return number
