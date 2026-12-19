"""
Защита исполнителя совета.

Совет исполняет решения с правами администратора, а текст решения пишет гражданин. Без ограничений
один законопроект («удалить все каналы», «выдать мне роль с правами администратора») мог бы
сломать сервер. Защита не мешает обычной работе совета, но запрещает:
- удалять/менять служебные каналы и роли государства (всё, что указано в конфиге), их категории;
- создавать роли с опасными правами и выдавать роли с такими правами;
- трогать самих ботов государства и владельца сервера;
- выполнять больше N разрушительных действий за одно исполнение.

Проверяется весь план до начала исполнения (check_plan) и каждое действие ещё раз перед выполнением
(check — ссылки по имени к этому моменту уже разрешены в ID).
"""
from __future__ import annotations

import logging
from typing import Any

import discord  # type: ignore[reportMissingImports]

from src.core.runtime import is_own_bot

logger = logging.getLogger("basuni.council.guard")

DESTRUCTIVE_TOOLS = {"ban_member", "kick_member", "delete_channel", "delete_role", "purge_channel_messages", "delete_message"}
CHANNEL_TOOLS = {"delete_channel", "edit_channel", "purge_channel_messages", "set_channel_permission", "delete_message"}
ROLE_EDIT_TOOLS = {"delete_role", "edit_role"}
MEMBER_TOOLS = {"kick_member", "ban_member", "timeout_member", "remove_role_from_member", "add_role_to_member", "set_member_nick",
                "remove_all_roles", "move_member_voice"}


class ExecutionGuard:
    def __init__(self, bot: Any, config: Any, guild_id: int) -> None:
        s = config.council_settings()
        self.bot = bot
        self.guild_id = guild_id
        self.max_destructive = s.max_destructive_actions
        self.forbidden_perms = tuple(s.forbidden_role_permissions)
        self.protected_channels: set[int] = set(s.extra_protected_channel_ids)
        if s.protect_config_channels:
            self.protected_channels |= set(config.channels().values())
        self.protected_roles: set[int] = set(s.extra_protected_role_ids)
        if s.protect_config_roles:
            self.protected_roles |= {rid for rid in config.role_ids().values() if rid}
        self.destructive_done = 0
        self.blocked: list[str] = []

    # --- проверки ---
    def _protected_channel(self, channel_id: int) -> bool:
        if channel_id in self.protected_channels:
            return True
        # Категория, в которой лежит служебный канал (например «право»), тоже защищена
        for cid in self.protected_channels:
            ch = self.bot.get_channel(cid)
            if ch is not None and getattr(ch, "category_id", None) == channel_id:
                return True
        return False

    def _dangerous_perms(self, permissions: Any) -> list[str]:
        return [p for p in self.forbidden_perms if getattr(permissions, p, False)]

    def check(self, tool_name: str, kwargs: dict[str, Any], *, count_limit: bool = True) -> str | None:
        """None — можно выполнять; иначе причина блокировки."""
        guild = self.bot.get_guild(self.guild_id)
        try:
            if tool_name in CHANNEL_TOOLS and self._protected_channel(int(kwargs.get("channel_id") or 0)):
                return "канал/категория — служебный канал государства (защищён конфигом)"
            if tool_name in ROLE_EDIT_TOOLS:
                rid = int(kwargs.get("role_id") or 0)
                if rid in self.protected_roles or rid == self.guild_id:
                    return "роль — гос-роль из конфига или @everyone (защищена)"
            if tool_name == "create_role":
                perms = discord.Permissions(permissions=int(kwargs.get("permissions_value") or 0))
                bad = self._dangerous_perms(perms)
                if bad:
                    return f"нельзя создавать роль с правами: {', '.join(bad)}"
            if tool_name in MEMBER_TOOLS:
                mid = int(kwargs.get("member_id") or 0)
                if is_own_bot(mid):
                    return "нельзя применять действия к ботам государства"
                if guild is not None and mid == guild.owner_id:
                    return "нельзя применять действия к владельцу сервера"
            if tool_name == "add_role_to_member" and guild is not None:
                role = guild.get_role(int(kwargs.get("role_id") or 0))
                bad = self._dangerous_perms(role.permissions) if role is not None else []
                if bad:
                    return f"роль «{role.name}» даёт опасные права ({', '.join(bad)}) — выдавать её исполнением нельзя"
        except (TypeError, ValueError):
            return None  # ссылка по имени на ещё не созданный объект — проверим перед выполнением
        if count_limit and tool_name in DESTRUCTIVE_TOOLS and self.destructive_done >= self.max_destructive:
            return f"превышен лимит разрушительных действий за одно исполнение ({self.max_destructive})"
        return None

    def check_plan(self, steps: list[tuple[str, dict[str, Any]]]) -> list[str | None]:
        """Проверка всего плана заранее: причина блокировки для каждого шага (None — шаг допустим)."""
        reasons: list[str | None] = []
        destructive = 0
        for name, args in steps:
            reason = self.check(name, args, count_limit=False)
            if reason is None and name in DESTRUCTIVE_TOOLS:
                destructive += 1
                if destructive > self.max_destructive:
                    reason = f"превышен лимит разрушительных действий за одно исполнение ({self.max_destructive})"
            reasons.append(reason)
        return reasons

    def record(self, name: str, ok: bool) -> None:
        if ok and name in DESTRUCTIVE_TOOLS:
            self.destructive_done += 1

    def block(self, name: str, args: dict[str, Any], reason: str) -> None:
        self.blocked.append(f"{name}: {reason}")
        logger.warning("Совет: ЗАБЛОКИРОВАНО %s(%s) — %s", name, args, reason)
