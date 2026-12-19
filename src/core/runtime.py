"""
Общее состояние процесса оркестратора: шина событий между ботами и реестр «своих» ботов.

Все боты работают в одном процессе (один event loop), поэтому вместо разбора текста сообщений
друг друга они обмениваются событиями: старейшина → судьи («дело передано в суд»),
судья → старейшина («голос записан»), старейшина → совет («передать на исполнение») и т.д.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable

logger = logging.getLogger("basuni.runtime")

Handler = Callable[..., Awaitable[None]]

# Имена событий
CASE_SENT_TO_COURT = "case_sent_to_court"          # guild_id, case_id
COURT_VOTE_RECORDED = "court_vote_recorded"        # guild_id, case_id
COUNCIL_CASE_REQUESTED = "council_case_requested"  # guild_id, source_channel_id, source_message_id, content, elder_case_id
COUNCIL_VOTE_MISSING = "council_vote_missing"      # guild_id, case_id, member_index


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._tasks: set[asyncio.Task] = set()

    def subscribe(self, event: str, handler: Handler) -> None:
        self._handlers[event].append(handler)

    def clear(self) -> None:
        self._handlers.clear()

    def has_subscribers(self, event: str) -> bool:
        return bool(self._handlers.get(event))

    async def _run(self, event: str, handler: Handler, payload: dict[str, Any]) -> None:
        try:
            await handler(**payload)
        except Exception:
            logger.exception("Ошибка обработчика события %s (%s)", event, getattr(handler, "__qualname__", handler))

    def publish(self, event: str, **payload: Any) -> list[asyncio.Task]:
        """Запустить всех подписчиков в фоне. Возвращает задачи (их можно дождаться в тестах)."""
        tasks = []
        for handler in list(self._handlers.get(event, [])):
            task = asyncio.get_running_loop().create_task(self._run(event, handler, payload))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            tasks.append(task)
        if not tasks:
            logger.debug("Событие %s без подписчиков", event)
        return tasks


bus = EventBus()

# user_id бота -> role_key (заполняется в on_ready каждого бота)
_own_bots: dict[int, str] = {}


def register_bot(role_key: str, user_id: int) -> None:
    _own_bots[int(user_id)] = role_key


def is_own_bot(user_id: int | None) -> bool:
    return user_id is not None and int(user_id) in _own_bots


def own_bot_role(user_id: int | None) -> str | None:
    return _own_bots.get(int(user_id)) if user_id is not None else None


def own_bot_ids(base_role: str | None = None) -> list[int]:
    if base_role is None:
        return list(_own_bots)
    return [uid for uid, rk in _own_bots.items() if rk == base_role or rk.startswith(base_role + "_")]


def reset_runtime() -> None:
    """Для тестов."""
    bus.clear()
    _own_bots.clear()
