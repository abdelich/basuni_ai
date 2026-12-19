"""Минимальные подделки объектов Discord для тестов (без сети)."""
from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import discord  # type: ignore[reportMissingImports]

from src.core.config import Config
from src.core.db import async_init_db, dispose_db, init_db
from src.core.runtime import reset_runtime

_ids = itertools.count(10_000)

GUILD_ID = 1
CH = {
    "elder_inbox": 101, "elder_decisions": 102, "court_inbox": 103, "court_decisions": 104,
    "council_inbox": 105, "council_deliberations": 106, "council_execution_blog": 107,
    "law_base_precedents": 108, "law_judicial_precedents": 109,
}
ROLE = {"pmj": 201, "elder": 202, "council": 203, "judge": 204}


def make_config(**overrides: Any) -> Config:
    raw: dict[str, Any] = {
        "guild_id": GUILD_ID,
        "channels": dict(CH),
        "role_ids": dict(ROLE),
        "law_channels": {"base_precedents_key": "law_base_precedents", "judicial_precedents_key": "law_judicial_precedents"},
        "llm": {"model": "test-model", "law_max_chars": 5000, "law_cache_minutes": 10},
        "court": {"judges_required": 2, "deadline_hours": 16, "on_approved": "send_to_council",
                  "on_deadline_expired": "send_to_council", "on_split": "send_to_council", "ai_vote_delay_seconds": 0},
        "enabled_roles": ["elder", "judge"],
        "roles": {
            "elder": {"inbox_channel_key": "elder_inbox", "decisions_channel_key": "elder_decisions",
                      "notify_court_channel_key": "court_inbox", "notify_council_channel_key": "council_inbox"},
            "judge": {"inbox_channel_key": "court_inbox", "notify_court_channel_key": "court_inbox"},
        },
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(raw.get(key), dict):
            raw[key] = {**raw[key], **value}
        else:
            raw[key] = value
    return Config(raw)


@dataclass
class FakeRole:
    id: int
    name: str = "role"
    members: list[Any] = field(default_factory=list)
    permissions: discord.Permissions = field(default_factory=discord.Permissions.none)

    def is_default(self) -> bool:
        return False


@dataclass
class FakeMember:
    id: int
    display_name: str = "user"
    roles: list[FakeRole] = field(default_factory=list)
    bot: bool = False

    @property
    def name(self) -> str:
        return self.display_name

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"


class FakeMessage:
    def __init__(self, content: str, author: Any, channel: "FakeChannel", reference: Any = None, guild: Any = None) -> None:
        self.id = next(_ids)
        self.content = content
        self.author = author
        self.channel = channel
        self.reference = reference
        self.guild = guild or channel.guild
        self.reactions: list[Any] = []
        self.created_at = datetime.now(timezone.utc)
        self.mentions: list[Any] = []

    async def add_reaction(self, emoji: Any) -> None:
        self.reactions.append(emoji)

    async def reply(self, content: str, **kwargs: Any) -> "FakeMessage":
        return await self.channel.send(content, reference=self, **kwargs)


class FakeChannel:
    def __init__(self, cid: int, name: str = "channel", guild: Any = None, category: Any = None) -> None:
        self.id = cid
        self.name = name
        self.guild = guild
        self.category = category
        self.category_id = getattr(category, "id", None)
        self.sent: list[FakeMessage] = []
        self.history_messages: list[FakeMessage] = []
        self.history_calls = 0

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        msg = FakeMessage(content, SimpleNamespace(id=1, bot=True, display_name="bot"), self, reference=kwargs.get("reference"))
        msg.kwargs = kwargs  # type: ignore[attr-defined]
        self.sent.append(msg)
        return msg

    def history(self, limit: int = 100, after: Any = None, oldest_first: bool = False):
        self.history_calls += 1
        msgs = list(self.history_messages)
        if not oldest_first:
            msgs.reverse()  # как в Discord: от новых к старым

        async def gen():
            for m in msgs[:limit]:
                yield m
        return gen()

    def typing(self):
        class _T:
            async def __aenter__(self_inner):
                return None

            async def __aexit__(self_inner, *a):
                return False
        return _T()


class FakeGuild:
    def __init__(self, gid: int = GUILD_ID, owner_id: int = 999) -> None:
        self.id = gid
        self.owner_id = owner_id
        self.roles: dict[int, FakeRole] = {}
        self.members: dict[int, FakeMember] = {}
        self.text_channels: list[FakeChannel] = []
        self.emojis: list[Any] = []

    def add_role(self, rid: int, name: str = "role", permissions: discord.Permissions | None = None) -> FakeRole:
        role = FakeRole(rid, name, permissions=permissions or discord.Permissions.none())
        self.roles[rid] = role
        return role

    def add_member(self, uid: int, name: str = "user", role_ids: tuple[int, ...] = (), bot: bool = False) -> FakeMember:
        member = FakeMember(uid, name, bot=bot)
        for rid in role_ids:
            role = self.roles.get(rid) or self.add_role(rid)
            member.roles.append(role)
            role.members.append(member)
        self.members[uid] = member
        return member

    def get_role(self, rid: int) -> FakeRole | None:
        return self.roles.get(rid)

    def get_member(self, uid: int) -> FakeMember | None:
        return self.members.get(uid)

    async def fetch_member(self, uid: int) -> FakeMember:
        member = self.members.get(uid)
        if member is None:
            raise LookupError(uid)
        return member


class FakeBot:
    """То, что нужно CourtCoordinator / инструментам: конфиг, каналы, гильдия, журнал."""

    def __init__(self, config: Config, role_key: str = "elder") -> None:
        self.config = config
        self.role_key = role_key
        self.guild = FakeGuild()
        self.channels: dict[int, FakeChannel] = {}
        for key, cid in CH.items():
            ch = FakeChannel(cid, key, self.guild)
            self.channels[cid] = ch
            self.guild.text_channels.append(ch)
        self.events: list[tuple] = []
        self.returned_calls: list[tuple] = []

    def get_channel(self, cid: int) -> FakeChannel | None:
        return self.channels.get(int(cid or 0))

    def get_guild(self, gid: int) -> FakeGuild | None:
        return self.guild if gid == self.guild.id else None

    async def log_event(self, *args: Any, **kwargs: Any) -> None:
        self.events.append((args, kwargs))

    async def decide_returned_case_with_agent(self, case: Any, reason: str) -> None:
        self.returned_calls.append((case.id, reason))

    def ch(self, key: str) -> FakeChannel:
        return self.channels[CH[key]]


def run_db(fn):
    """Выполнить async-функцию теста на чистой in-memory БД."""
    async def main():
        reset_runtime()
        init_db("sqlite+aiosqlite:///:memory:")
        await async_init_db()
        try:
            result = await fn()
            await asyncio.sleep(0)  # дать отработать задачам шины событий
            return result
        finally:
            await dispose_db()
            reset_runtime()
    return asyncio.run(main())
