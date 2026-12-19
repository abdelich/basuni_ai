"""
Общее состояние процесса: шина событий между ботами и реестр ID наших ботов.

Все боты работают в одном процессе, поэтому органы власти общаются событиями, а не разбором
сообщений друг друга в Discord. Сообщения в каналах остаются — для людей.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable

logger = logging.getLogger("basuni.runtime")

Handler = Callable[..., Awaitable[Any]]

# --- События ---
CASE_SENT_TO_COURT = "case_sent_to_court"                    # guild_id, case_id → ИИ-судьи голосуют
ELDER_VOTE_REQUESTED = "elder_vote_requested"                # guild_id, body (court|council), case_id → старейшина голосует
RETURNED_CASE_DECISION_REQUESTED = "returned_case_decision"  # guild_id, case_id, reason → старейшина решает
APPEAL_FILED = "appeal_filed"                                # guild_id, appeal_id → старейшина решает апелляцию
COUNCIL_CASE_OPENED = "council_case_opened"                  # guild_id, council_case_id → члены совета голосуют
COUNCIL_EXECUTION_REQUESTED = "council_execution_requested"  # guild_id, council_case_id → один из совета исполняет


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
            logger.exception("Ошибка обработчика события %s", event)

    def publish(self, event: str, **payload: Any) -> list[asyncio.Task]:
        """Запустить обработчики в фоне. Возвращает задачи (тесты могут их дождаться)."""
        handlers = list(self._handlers.get(event, []))
        if not handlers:
            logger.debug("Событие %s без подписчиков", event)
        tasks = []
        for handler in handlers:
            task = asyncio.get_running_loop().create_task(self._run(event, handler, payload))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            tasks.append(task)
        return tasks

    async def drain(self) -> None:
        """Дождаться всех запущенных обработчиков (для тестов)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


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
