"""
Отправка сообщений в Discord: разбиение длинного текста (лимит 2000 символов) и безопасные упоминания.
"""
from __future__ import annotations

import logging
from typing import Any

import discord  # type: ignore[reportMissingImports]

logger = logging.getLogger("basuni.messaging")

DISCORD_LIMIT = 2000

# По умолчанию упоминать можно только пользователей: текст граждан не должен пинговать @everyone или роли
SAFE_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=True)


def chunk_text(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Разбить текст на части ≤ limit, по возможности по абзацам и строкам."""
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit  # нет удобного места разрыва — режем по лимиту
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


async def send_long(channel: Any, text: str, *, reference: Any = None) -> list[Any]:
    """Отправить длинный текст несколькими сообщениями. Первое — ответом на reference (если задан)."""
    sent = []
    for i, part in enumerate(chunk_text(text)):
        kwargs: dict[str, Any] = {"allowed_mentions": SAFE_MENTIONS}
        if i == 0 and reference is not None:
            kwargs["reference"] = reference
            kwargs["mention_author"] = False
        sent.append(await channel.send(part, **kwargs))
    return sent


async def send_to_channel_id(bot: Any, channel_id: int | None, text: str) -> list[Any]:
    """Отправить в канал по ID; если канала нет — пишет в лог и возвращает []."""
    if not channel_id:
        return []
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        logger.warning("Канал %s не найден ботом %s", channel_id, getattr(bot, "role_key", "?"))
        return []
    try:
        return await send_long(channel, text)
    except Exception:
        logger.exception("Не удалось отправить сообщение в канал %s", channel_id)
        return []
