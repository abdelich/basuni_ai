"""
Кэш текста закона (каналы категории «право»).

Раньше закон заново скачивался из Discord на КАЖДОЕ сообщение, причём каждый канал читался 2–3 раза
(отдельно приоритетные каналы, потом вся категория, потом снова по одному). Теперь:
- текст собирается один раз и кэшируется на law_cache_minutes (общий кэш для всех ботов процесса);
- кэш сбрасывается, когда в канале закона появляется/меняется/удаляется сообщение;
- одновременные запросы (три члена совета сразу) ждут одну загрузку, а не качают параллельно.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger("basuni.law")

_PRIORITY_LABELS = ("База (гос-образующие прецеденты)", "Судебные прецеденты")

LAW_HINT = (
    "[ ЗАКОН И ПРЕЦЕДЕНТЫ СЕРВЕРА ]\n"
    "Это единственный источник права. Ссылайся только на статьи из этого текста и "
    "не выдумывай норм, которых в нём нет.\n\n"
)


def _fit_sections(sections: list[tuple], max_chars: int) -> list[str]:
    """
    Уложить разделы в бюджет: каждый получает долю пропорционально размеру (минимум 1500 символов).
    Раздел — (заголовок, текст) или (заголовок, текст, keep_tail): для прецедентов сохраняются самые новые
    (конец канала), для закона — начало.
    """
    norm = [(s[0], s[1], bool(s[2]) if len(s) > 2 else False) for s in sections]
    total = sum(len(body) for _, body, _ in norm)
    if total <= max_chars or not norm:
        return [f"{head}\n{body}" for head, body, _ in norm]
    out = []
    for head, body, keep_tail in norm:
        share = max(1500, int(max_chars * len(body) / total))
        if len(body) <= share:
            text = body
        elif keep_tail:
            text = "[... более ранние записи опущены по лимиту ...]\n" + body[-share:].lstrip()
        else:
            text = body[:share].rstrip() + "\n[... раздел обрезан по лимиту ...]"
        out.append(f"{head}\n{text}")
    return out


async def read_channel_as_document(bot: Any, channel_id: int, limit: int) -> str | None:
    """Последние `limit` сообщений канала в хронологическом порядке, склеенные в один документ."""
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        return None
    parts: list[str] = []
    try:
        async for msg in channel.history(limit=limit):
            content = (msg.content or "").strip()
            if content:
                at = getattr(msg, "created_at", None)
                # Дата публикации: видно, какая норма новее (поздняя важнее ранней) и что приняли недавно
                parts.append(f"(опубликовано {at:%d.%m.%Y})\n{content}" if at else content)
    except Exception as e:
        logger.warning("Не удалось прочитать канал закона %s: %s", channel_id, e)
        return None
    parts.reverse()
    return "\n\n".join(parts)


class LawCache:
    def __init__(self) -> None:
        self._text: dict[int, tuple[str, float]] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._law_channel_ids: set[int] = set()

    def invalidate(self, guild_id: int | None = None) -> None:
        if guild_id is None:
            self._text.clear()
        else:
            self._text.pop(int(guild_id), None)

    def is_law_channel(self, config: Any, channel: Any) -> bool:
        """Канал закона: из law_channels в конфиге или из категории «право»."""
        cid = getattr(channel, "id", None)
        if cid is None:
            return False
        if cid in self._law_channel_ids or cid in set(config.law_channel_ids()):
            return True
        category = getattr(channel, "category", None)
        name = (getattr(category, "name", "") or "").lower() if category else ""
        return bool(name) and (config.reference_category_name or "право").lower() in name

    def _channels_to_read(self, bot: Any, guild_id: int, config: Any) -> list[tuple[str, int, str]]:
        """[(заголовок, id, name)] — сначала приоритетные каналы, потом остальные из категории «право»."""
        out: list[tuple[str, int, str]] = []
        seen: set[int] = set()
        for i, cid in enumerate(config.law_channel_ids()):
            ch = bot.get_channel(cid)
            label = _PRIORITY_LABELS[i] if i < len(_PRIORITY_LABELS) else "Закон"
            out.append((label, cid, getattr(ch, "name", "") or str(cid)))
            seen.add(cid)
        guild = bot.get_guild(guild_id)
        sub = (config.reference_category_name or "право").lower()
        for ch in getattr(guild, "text_channels", []) or []:
            category = getattr(ch, "category", None)
            if not category or sub not in (category.name or "").lower() or ch.id in seen:
                continue
            out.append(("Категория «право»", ch.id, ch.name))
            seen.add(ch.id)
        self._law_channel_ids |= seen
        return out

    async def _build(self, bot: Any, guild_id: int, config: Any) -> str:
        settings = config.llm_settings()
        sections: list[tuple[str, str]] = []
        for label, cid, name in self._channels_to_read(bot, guild_id, config):
            body = await read_channel_as_document(bot, cid, settings.law_messages_per_channel)
            head = f"=== {label} — #{name} (id: {cid}) ==="
            keep_tail = cid == (config.channels() or {}).get("law_judicial_precedents")
            sections.append((head, body if body else "[канал пуст или недоступен]", keep_tail))
        if not sections:
            return LAW_HINT + "Каналы закона не найдены. Проверь law_channels и reference_category_name в конфиге."
        return LAW_HINT + "\n\n".join(_fit_sections(sections, settings.law_max_chars))

    async def get(self, bot: Any, guild_id: int, config: Any) -> str:
        """Текст закона для контекста агента (из кэша, если он свежий) + карта закона (связи статей)."""
        from src.core.law_map import law_map
        return law_map.attach(await self._get_text(bot, guild_id, config), config)

    async def _get_text(self, bot: Any, guild_id: int, config: Any) -> str:
        ttl = max(0, config.llm_settings().law_cache_minutes) * 60
        cached = self._text.get(guild_id)
        if cached and time.monotonic() - cached[1] < ttl:
            return cached[0]
        lock = self._locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            cached = self._text.get(guild_id)
            if cached and time.monotonic() - cached[1] < ttl:
                return cached[0]
            started = time.monotonic()
            text = await self._build(bot, guild_id, config)
            self._text[guild_id] = (text, time.monotonic())
            logger.info("Закон загружен в кэш: %d символов за %.1f с", len(text), time.monotonic() - started)
            return text


law_cache = LawCache()
