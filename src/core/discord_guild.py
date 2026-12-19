"""
Данные гильдии Discord для агентов: каналы (с доступом), роли, участники, содержимое каналов.
Текст закона — в src/core/law.py (кэш).
"""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Подписи для гос-ролей из role_ids конфига
ROLE_LABELS_RU = {
    "elder": "Старейшины",
    "council": "Совет",
    "judge": "Судьи",
    "prosecutor": "Прокурор",
    "kpp": "КПП",
    "pmj": "ПМЖ",
    "vnj": "ВНЖ",
    "temporary": "Временные",
}


def _channel_access(ch: Any) -> tuple[list[str], list[str]]:
    """По overwrites канала: (роли с доступом на просмотр, роли с запретом)."""
    viewable, denied = [], []
    try:
        items = ch.overwrites.items() if hasattr(ch.overwrites, "items") else (ch.overwrites or [])
        for target, overwrite in items:
            role_name = getattr(target, "name", None) if target else None
            if not role_name:
                continue
            allow, deny = overwrite.pair() if hasattr(overwrite, "pair") else (None, None)
            if allow is not None and (getattr(allow, "read_messages", False) or getattr(allow, "view_channel", False)):
                viewable.append(role_name)
            if deny is not None and (getattr(deny, "read_messages", False) or getattr(deny, "view_channel", False)):
                denied.append(role_name)
    except Exception:
        pass
    return viewable, denied


def _display(member: Any) -> str:
    return getattr(member, "display_name", None) or getattr(member, "name", "") or str(getattr(member, "id", "?"))


def get_server_brief(bot: Any, guild_id: int, config: Any, max_chars: int = 9000, members_per_role: int = 30) -> str:
    """
    Сводка сервера для контекста агента: ВСЕ роли с участниками (кто есть кто) и каналы (id, категория).
    Доступы к каналам сюда не входят — их даёт инструмент get_channels (нужны редко, а контекст идёт в каждый запрос).
    Роли идут первыми: если сводку придётся обрезать, обрежутся каналы, а не люди.
    """
    guild = bot.get_guild(guild_id)
    if not guild:
        return "Сервер недоступен (бот не на сервере или нет кэша)."
    key_by_role_id = {int(rid): key for key, rid in (config.role_ids() if config else {}).items() if rid}
    total = getattr(guild, "member_count", None) or len(getattr(guild, "members", []) or [])
    roles = sorted((r for r in guild.roles if not r.is_default()), key=lambda r: -int(getattr(r, "position", 0) or 0))
    service = [r for r in roles if getattr(r, "managed", False)]  # роли интеграций: у каждого бота своя, людям не выдаются
    roles = [r for r in roles if not getattr(r, "managed", False)]
    lines = ["[ СЕРВЕР ]",
             f"Роли сервера: {len(roles)}, от старшей к младшей, с участниками. Это единственный источник правды «кто есть кто»: "
             f"на вопросы о ролях и людях отвечай по этому списку полностью. Всего участников: {total}."]
    for role in roles:
        members = list(role.members)
        tags = []
        key = key_by_role_id.get(int(role.id))
        if key:
            tags.append(f"гос-роль: {ROLE_LABELS_RU.get(key, key)}")
        with_ids = len(members) <= 5
        names = ", ".join(f"{_display(m)}{f' ({m.id})' if with_ids else ''}{' [бот]' if getattr(m, 'bot', False) else ''}"
                          for m in members[:members_per_role])
        more = f" и ещё {len(members) - members_per_role}" if len(members) > members_per_role else ""
        tag = f" [{'; '.join(tags)}]" if tags else ""
        lines.append(f"«{role.name}» ({role.id}){tag} — {len(members)}: {names or 'никого'}{more}")
    if service:
        lines.append("Служебные роли ботов (интеграции, людям не выдаются): " + ", ".join(f"«{r.name}»" for r in service))
    lines.append("Каналы (#имя — id — категория; кто видит канал — инструмент get_channels):")
    for ch in guild.text_channels:
        cat = ch.category.name if ch.category else "без категории"
        lines.append(f"#{ch.name} — {ch.id} — {cat}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n[... сводка обрезана; используй get_channels / get_roles_and_members ...]"
    return text


def get_guild_channels_json(bot: Any, guild_id: int) -> str:
    """Все текстовые каналы: id, name, category_name, topic, viewable_by_roles, denied_for_roles."""
    guild = bot.get_guild(guild_id)
    if not guild:
        return json.dumps({"error": "Гильдия не найдена (бот не на сервере или нет кэша)."}, ensure_ascii=False)
    channels = []
    for ch in guild.text_channels:
        viewable, denied = _channel_access(ch)
        channels.append({
            "id": ch.id,
            "name": ch.name,
            "category_name": ch.category.name if ch.category else None,
            "topic": (ch.topic or "")[:200],
            "viewable_by_roles": viewable,
            "denied_for_roles": denied,
        })
    return json.dumps(channels, ensure_ascii=False)


def get_channels_where_category_contains(bot: Any, guild_id: int, category_substring: str) -> str:
    """Каналы, в названии категории которых есть подстрока (без учёта регистра)."""
    guild = bot.get_guild(guild_id)
    if not guild:
        return json.dumps({"error": "Гильдия не найдена."}, ensure_ascii=False)
    sub = (category_substring or "").strip().lower()
    out = []
    for ch in guild.text_channels:
        cat_name = (ch.category.name if ch.category else "") or ""
        if sub in cat_name.lower():
            viewable, denied = _channel_access(ch)
            out.append({"id": ch.id, "name": ch.name, "category_name": cat_name,
                        "viewable_by_roles": viewable, "denied_for_roles": denied})
    return json.dumps(out, ensure_ascii=False)


def get_guild_emojis_json(bot: Any, guild_id: int) -> str:
    """Кастомные эмодзи сервера: name, id, строка для реакции."""
    guild = bot.get_guild(guild_id)
    if not guild:
        return json.dumps({"error": "Гильдия не найдена."}, ensure_ascii=False)
    return json.dumps(
        [{"name": em.name, "id": em.id, "reaction_string": str(em)} for em in guild.emojis],
        ensure_ascii=False,
    )


def get_guild_roles_and_members_json(bot: Any, guild_id: int, max_members_per_role: int = 50) -> str:
    """Все роли гильдии и участники в каждой роли: id, name, members (id, display_name)."""
    guild = bot.get_guild(guild_id)
    if not guild:
        return json.dumps({"error": "Гильдия не найдена (бот не на сервере или нет кэша)."}, ensure_ascii=False)
    roles_data = []
    for role in guild.roles:
        if role.is_default():
            continue
        members = [{"id": m.id, "display_name": m.display_name, "name": m.name} for m in role.members[:max_members_per_role]]
        roles_data.append({"id": role.id, "name": role.name, "member_count": len(role.members), "members": members})
    return json.dumps(roles_data, ensure_ascii=False)


def _member_json(member: Any) -> dict[str, Any]:
    return {
        "id": member.id,
        "display_name": _display(member),
        "name": getattr(member, "name", ""),
        "roles": [r.name for r in member.roles if not r.is_default()],
    }


async def get_member_roles_json_async(bot: Any, guild_id: int, query: str) -> str:
    """Найти участника по ID (с подгрузкой через API) или по подстроке имени и вернуть его роли."""
    guild = bot.get_guild(guild_id)
    if not guild:
        return json.dumps({"error": "Гильдия не найдена."}, ensure_ascii=False)
    q = (query or "").strip()
    if not q:
        return json.dumps({"error": "Укажи никнейм, имя или ID участника."}, ensure_ascii=False)
    if q.isdigit():
        member = guild.get_member(int(q))
        if member is None:
            try:
                member = await guild.fetch_member(int(q))
            except Exception as e:
                logger.warning("fetch_member(%s) не удался: %s (нужен Server Members Intent)", q, e)
        if member is None:
            return json.dumps({"error": f"Участник с ID {q} не найден."}, ensure_ascii=False)
        return json.dumps([_member_json(member)], ensure_ascii=False)
    q_lower = q.lower()
    matches = [
        _member_json(m) for m in guild.members
        if not getattr(m, "bot", False) and (q_lower in (m.display_name or "").lower() or q_lower in (m.name or "").lower())
    ]
    if not matches:
        return json.dumps({"error": f"Никто не найден по запросу «{q}»."}, ensure_ascii=False)
    return json.dumps(matches[:20], ensure_ascii=False)


async def get_channel_content_async(bot: Any, channel_id: int, limit: int = 40) -> str:
    """Последние сообщения канала (закреплённые первыми) с авторами — для чтения обычных каналов."""
    channel = bot.get_channel(int(channel_id))
    if not channel:
        return json.dumps({"error": f"Канал {channel_id} не найден."}, ensure_ascii=False)
    lines = []
    try:
        for msg in (await channel.pins())[:10]:
            content = (msg.content or "").strip()
            if content:
                lines.append(f"[Закреплено | {_display(msg.author)}]: {content[:800]}")
        recent = []
        async for msg in channel.history(limit=min(limit, 50)):
            if msg.pinned:
                continue
            content = (msg.content or "").strip()
            if content:
                recent.append(f"[{_display(msg.author)}]: {content[:800]}")
        lines.extend(reversed(recent))
    except Exception as e:
        return json.dumps({"error": f"Не удалось прочитать канал: {e!r}"}, ensure_ascii=False)
    return "\n---\n".join(lines) if lines else "В канале нет сообщений или нет доступа на чтение."


def has_role(member: Any, role_id: int | None) -> bool:
    if not role_id or member is None:
        return False
    return any(getattr(r, "id", None) == int(role_id) for r in getattr(member, "roles", []) or [])


async def resolve_member(guild: Any, user_id: int) -> Any:
    """Участник из кэша или через API."""
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            return None
    return member


def author_block(member: Any, fallback_name: str, author_id: int) -> tuple[str, list[str]]:
    """Блок «КОМУ ТЫ ОТВЕЧАЕШЬ» с ролями автора."""
    role_names = [r.name for r in member.roles if not r.is_default()] if member is not None else []
    name = _display(member) if member is not None else (fallback_name or str(author_id))
    roles_str = ", ".join(role_names) if role_names else "нет ролей (только @everyone)"
    block = f"[ КОМУ ТЫ ОТВЕЧАЕШЬ: {name} (id {author_id}). Роли: {roles_str}. ]\n"
    return block, role_names
