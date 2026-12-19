"""
Контекст выполнения инструментов агента: бот (Discord), каналы, БД, данные текущего обращения.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AgentContext:
    guild_id: int
    channel_ids: dict[str, int]
    """Назначение -> ID канала: inbox, decisions, notify_court, ..."""
    bot: Any
    db_session_factory: Any
    extra: dict[str, Any] = field(default_factory=dict)
    """Данные текущего обращения (author_id, message_content, ...) и состояние запуска (state)."""

    def get_channel_id(self, purpose: str) -> int | None:
        return self.channel_ids.get(purpose)
