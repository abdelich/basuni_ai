"""
Базовый класс и контракт для роли. Каждая роль — отдельный модуль со своей логикой и промптом.
"""
from __future__ import annotations

import logging
from abc import ABC
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from discord import Intents  # type: ignore[reportMissingImports]
from discord.ext import commands  # type: ignore[reportMissingImports]

from src.core.agent import Agent
from src.core.config import base_role_key
from src.core.law import law_cache
from src.core.messaging import SAFE_MENTIONS
from src.core.runtime import register_bot
from src.core.tools import Tool

logger = logging.getLogger("basuni.roles")


@dataclass
class RoleDeps:
    """Общие зависимости, которые оркестратор передаёт каждой роли."""
    config: Any  # Config
    db_session_factory: Any  # async context manager get_db
    prompts_dir: Path
    openai_api_key: str | None = None
    office: Any = None  # src.office.Office — общая канцелярия (суд, совет, апелляции, прецеденты)


class RoleBot(commands.Bot, ABC):
    """Бот одной конституционной роли. Оркестратор создаёт экземпляр через фабрику роли."""

    def __init__(self, role_key: str, deps: RoleDeps, command_prefix: str = "!", intents: Intents | None = None, **kwargs: Any) -> None:
        intents = intents or Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.members = True
        kwargs.setdefault("allowed_mentions", SAFE_MENTIONS)
        super().__init__(command_prefix=command_prefix, intents=intents, **kwargs)
        self.role_key = role_key
        self.deps = deps
        # Сброс кэша закона при любых изменениях в каналах права (слушатели не мешают on_message подклассов)
        self.add_listener(self._law_on_message, "on_message")
        self.add_listener(self._law_on_raw_change, "on_raw_message_edit")
        self.add_listener(self._law_on_raw_change, "on_raw_message_delete")
        # Сообщения людей в каналах органов (голоса судей) — в канцелярию; обрабатывает ровно один бот
        self.add_listener(self._office_on_message, "on_message")

    @property
    def config(self) -> Any:
        return self.deps.config

    @property
    def office(self) -> Any:
        return self.deps.office

    @property
    def prompts_dir(self) -> Path:
        return self.deps.prompts_dir

    @property
    def base_role(self) -> str:
        return base_role_key(self.role_key)

    # --- Промпты и агент ---
    def load_prompt(self, name: str) -> str:
        path = self.prompts_dir / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def load_system_prompt(self) -> str:
        """prompts/{role_key}_system.md, иначе prompts/{базовая_роль}_system.md (judge_2 → judge)."""
        return self.load_prompt(f"{self.role_key}_system.md") or self.load_prompt(f"{self.base_role}_system.md")

    async def law_text(self, guild_id: int) -> str:
        return await law_cache.get(self, guild_id, self.config)

    def make_agent(
        self,
        system_prompt: str,
        tools: list[Tool],
        *,
        context_blocks: list[str] | None = None,
        max_tool_rounds: int = 6,
        name: str | None = None,
        **kwargs: Any,
    ) -> Agent:
        kwargs.setdefault("temperature", self.config.temperature_for_role(self.role_key))
        return Agent(
            system_prompt=system_prompt,
            tools=tools,
            api_key=self.deps.openai_api_key,
            model=self.config.model_for_role(self.role_key),
            base_url=self.config.openai_base_url,
            max_tool_rounds=max_tool_rounds,
            context_blocks=context_blocks,
            cache_key=f"basuni-{name or self.role_key}",
            name=name or self.role_key,
            **kwargs,
        )

    # --- События ---
    async def on_ready(self) -> None:
        if self.user:
            register_bot(self.role_key, self.user.id)
        if self.office is not None:
            self.office.gateway.register(self.role_key, self)
        guild = self.get_guild(self.config.guild_id) if self.config.guild_id else None
        logger.info("Бот %s вошёл как %s; сервер: %s", self.role_key, self.user, getattr(guild, "name", "НЕ НАЙДЕН (проверь guild_id и приглашение бота)"))

    async def _law_on_message(self, message: Any) -> None:
        if message.guild and law_cache.is_law_channel(self.config, message.channel):
            law_cache.invalidate(message.guild.id)

    async def _office_on_message(self, message: Any) -> None:
        if self.office is not None and not message.author.bot and message.guild:
            try:
                await self.office.on_human_message(self.role_key, message)
            except Exception:
                logger.exception("Канцелярия: ошибка обработки сообщения")

    async def _law_on_raw_change(self, payload: Any) -> None:
        guild_id = getattr(payload, "guild_id", None)
        channel = self.get_channel(getattr(payload, "channel_id", 0) or 0)
        if guild_id and channel is not None and law_cache.is_law_channel(self.config, channel):
            law_cache.invalidate(guild_id)


@dataclass
class RoleDescriptor:
    """Описание роли для реестра: ключ и фабрика бота."""
    role_key: str
    create_bot: Callable[[RoleDeps], RoleBot]


_REGISTRY: dict[str, RoleDescriptor] = {}


def register(d: RoleDescriptor) -> None:
    _REGISTRY[d.role_key] = d


def get_registry() -> dict[str, RoleDescriptor]:
    return _REGISTRY
