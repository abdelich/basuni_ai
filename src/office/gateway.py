"""
Шлюз канцелярии к Discord: от чьего имени (каким ботом) публиковать сообщения органа власти.

Канцелярия не привязана к конкретному боту: если бот-судья не запущен, решение суда опубликует
старейшина, и наоборот. Предпочтения задаются по органу (body).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from src.core.messaging import send_long

logger = logging.getLogger("basuni.office.gateway")

# Кто предпочтительно говорит от имени органа (первый запущенный из списка; иначе — любой запущенный бот)
BODY_ROLES: dict[str, tuple[str, ...]] = {
    "elder": ("elder",),
    "court": ("judge", "judge_2", "judge_3", "elder"),
    "council": ("council_3", "council_2", "council_1", "elder"),  # член 3 по роли подводит итог
}


def _ready(client: Any) -> bool:
    is_ready = getattr(client, "is_ready", None)
    is_closed = getattr(client, "is_closed", None)
    return (is_ready() if callable(is_ready) else True) and not (is_closed() if callable(is_closed) else False)


class Gateway:
    def __init__(self) -> None:
        self._clients: dict[str, Any] = {}

    def register(self, role_key: str, client: Any) -> None:
        self._clients[role_key] = client

    def clients(self) -> list[Any]:
        return [c for c in self._clients.values() if _ready(c)]

    def role_for(self, body: str) -> str | None:
        for role in BODY_ROLES.get(body, ()):
            client = self._clients.get(role)
            if client is not None and _ready(client):
                return role
        for role, client in self._clients.items():
            if _ready(client):
                return role
        return None

    def client_for(self, body: str) -> Any | None:
        role = self.role_for(body)
        return self._clients.get(role) if role else None

    def is_listener(self, body: str, role_key: str) -> bool:
        """Ровно один бот обрабатывает сообщения людей в каналах органа (чтобы голоса не считались дважды)."""
        return self.role_for(body) == role_key

    def get_channel(self, channel_id: int | None, body: str = "elder") -> Any | None:
        if not channel_id:
            return None
        client = self.client_for(body)
        return client.get_channel(int(channel_id)) if client is not None else None

    def get_guild(self, guild_id: int) -> Any | None:
        for client in self.clients():
            guild = client.get_guild(guild_id)
            if guild is not None:
                return guild
        return None

    async def send(self, body: str, channel_id: int | None, text: str, *, reply_to: int | None = None) -> list[Any]:
        """Отправить от имени органа. reply_to — ID сообщения, на которое ответить. [] — канал не найден."""
        channel = self.get_channel(channel_id, body)
        if channel is None:
            logger.warning("Канал %s недоступен (орган %s, бот %s)", channel_id, body, self.role_for(body))
            return []
        reference = None
        if reply_to:
            partial = getattr(channel, "get_partial_message", None)
            reference = partial(int(reply_to)) if callable(partial) else None
        try:
            return await send_long(channel, text, reference=reference)
        except Exception:
            logger.exception("Не удалось отправить сообщение в канал %s", channel_id)
            return []

    async def react(self, body: str, channel_id: int | None, message_id: int | None, emoji: Any) -> None:
        channel = self.get_channel(channel_id, body)
        if channel is None or not message_id:
            return
        try:
            partial = getattr(channel, "get_partial_message", None)
            msg = partial(int(message_id)) if callable(partial) else await channel.fetch_message(int(message_id))
            await msg.add_reaction(emoji)
        except Exception as e:
            logger.debug("Реакция не удалась: %s", e)

    async def wait_any_ready(self, poll_seconds: float = 2.0) -> None:
        while not self.clients():
            await asyncio.sleep(poll_seconds)
