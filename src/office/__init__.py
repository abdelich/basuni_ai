"""
Канцелярия государства: процессы, общие для всех органов власти (суд, совет, апелляции, прецеденты).

Канцелярия не принадлежит ни одному боту. Боты — участники (старейшина, судьи, члены совета):
они голосуют и решают через агентов, а канцелярия ведёт дело по стадиям, следит за сроками
и публикует от имени органа через любой запущенный бот (см. gateway.py).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from src.office.appeals import AppealProcess
from src.office.council import CouncilProcess
from src.office.court import CourtProcess
from src.office.gateway import Gateway
from src.office.precedents import PrecedentPublisher

logger = logging.getLogger("basuni.office")

# Назначение канала → (роль, purpose) для config.channel_for_role
_CHANNELS = {
    "court": ("elder", "notify_court"),
    "elder_decisions": ("elder", "decisions"),
    "council_inbox": ("elder", "notify_council"),
    "deliberations": ("council_1", "deliberations"),
    "execution_blog": ("council_1", "execution_blog"),
    "court_decisions": ("council_1", "court_decisions"),
}


class Office:
    def __init__(self, config: Any, gateway: Gateway | None = None) -> None:
        self.config = config
        self.gateway = gateway or Gateway()
        self.court = CourtProcess(self)
        self.council = CouncilProcess(self)
        self.appeals = AppealProcess(self)
        self.precedents = PrecedentPublisher(self)

    @property
    def guild_id(self) -> int:
        return self.config.guild_id

    def guild(self) -> Any | None:
        return self.gateway.get_guild(self.guild_id)

    def ch(self, purpose: str) -> int | None:
        role, p = _CHANNELS[purpose]
        return self.config.channel_for_role(role, p)

    async def post_elder_decision(self, text: str) -> None:
        await self.gateway.send("elder", self.ch("elder_decisions"), text)

    # --- Сообщения людей ---
    async def on_human_message(self, role_key: str, message: Any) -> None:
        """Каждый бот передаёт сюда сообщения людей; обрабатывает ровно один (слушатель органа)."""
        if message.guild is None or message.channel.id != self.ch("court"):
            return
        if self.gateway.is_listener("court", role_key):
            await self.court.handle_court_message(message)

    # --- Фоновые проверки ---
    async def tick(self) -> None:
        steps = (self.court.check_deadlines, self.court.remind_judges, self.court.retry_returned,
                 self.council.check_deadlines, self.council.retry_execution, self.appeals.retry_undecided)
        for step in steps:
            try:
                await step()
            except Exception:
                logger.exception("Канцелярия: ошибка в %s", getattr(step, "__qualname__", step))

    async def run(self) -> None:
        """Фоновый цикл: ждёт первый подключённый бот, догоняет пропущенные голоса, затем проверяет сроки."""
        await self.gateway.wait_any_ready()
        await asyncio.sleep(3)  # дать остальным ботам подключиться
        try:
            await self.court.catch_up_votes()
        except Exception:
            logger.exception("Канцелярия: ошибка синхронизации голосов суда")
        interval = self.config.office_check_interval_minutes
        logger.info("Канцелярия запущена: проверка сроков каждые %s мин", interval)
        while True:
            await self.tick()
            await asyncio.sleep(interval * 60)
