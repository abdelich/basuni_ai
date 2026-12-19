"""
Данные гильдии Discord для агентов: каналы (с доступом), роли, участники, содержимое каналов.
Текст закона — в src/core/law.py (кэш).
"""
from __future__ import annotations

import json
import re
import unicodedata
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
    total = getattr(guild, "member_count", None) or len(getattr(guild, "members", []) or [])
    roles, service = _roles_split(guild)
    lines = ["[ СЕРВЕР ]",
             f"Роли сервера: {len(roles)}, от старшей к младшей, с участниками. Это единственный источник правды «кто есть кто»: "
             f"на вопросы о ролях и людях отвечай по этому списку полностью. Всего участников: {total}."]
    lines.extend(role_lines(guild, config, roles, members_per_role=members_per_role))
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


def fold_name(text: str) -> str:
    """Имя для поиска: без регистра и «украшений» (подчёркивания-комбинаторы вроде «͟», ударения, ё → е)."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().replace("ё", "е").strip()


def _roles_split(guild: Any) -> tuple[list[Any], list[Any]]:
    """Роли от старшей к младшей: (обычные, служебные роли интеграций ботов)."""
    roles = sorted((r for r in guild.roles if not r.is_default()), key=lambda r: -int(getattr(r, "position", 0) or 0))
    return [r for r in roles if not getattr(r, "managed", False)], [r for r in roles if getattr(r, "managed", False)]


def role_lines(guild: Any, config: Any, roles: list[Any] | None = None, *, members_per_role: int = 30,
               with_ids: bool = True) -> list[str]:
    """Строки ««роль» — N: имена» для списка ролей (по умолчанию — все обычные роли сервера)."""
    key_by_role_id = {int(rid): key for key, rid in (config.role_ids() if config else {}).items() if rid}
    out = []
    for role in (roles if roles is not None else _roles_split(guild)[0]):
        members = list(role.members)
        key = key_by_role_id.get(int(role.id))
        tag = f" [гос-роль: {ROLE_LABELS_RU.get(key, key)}]" if key and with_ids else ""
        show_ids = with_ids and len(members) <= 5
        names = ", ".join(f"{_display(m)}{f' ({m.id})' if show_ids else ''}{' [бот]' if getattr(m, 'bot', False) else ''}"
                          for m in members[:members_per_role])
        more = f" и ещё {len(members) - members_per_role}" if len(members) > members_per_role else ""
        rid = f" ({role.id})" if with_ids else ""
        out.append(f"«{role.name}»{rid}{tag} — {len(members)}: {names or 'никого'}{more}")
    return out


def roles_digest(guild: Any, config: Any, question: str) -> str:
    """Выписка ролей под вопрос: названная роль («кто судьи») — её строка; иначе все роли. Для подсказки модели."""
    roles, _ = _roles_split(guild)
    q = (question or "").lower().replace("ё", "е")
    stop = {"кто", "еще", "есть", "тут", "здесь", "какие", "какая", "какой", "роли", "роль", "ролей", "все", "всех", "вообще",
            "сейчас", "это", "там", "носит", "носят", "список", "полный", "давай", "целом"}
    stems = [w[:4] for w in re.findall(r"[а-яa-z]{3,}", q) if w not in stop]
    named = [r for r in roles if any(s and s in (r.name or "").lower().replace("ё", "е") for s in stems)]
    picked = named or roles
    head = "Кто носит эти роли" if named else f"Все роли сервера ({len(roles)}), от старшей к младшей"
    return head + ":\n" + "\n".join(role_lines(guild, config, picked, members_per_role=15, with_ids=False))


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
        **({"bot": True} if getattr(member, "bot", False) else {}),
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
    q_fold = fold_name(q)
    matches = [  # боты тоже: судья робот, члены совета — носители ролей
        _member_json(m) for m in guild.members
        if q_fold in fold_name(m.display_name) or q_fold in fold_name(m.name)
    ]
    # Запрос — название роли («судья», «судьи», «прокурор»): главное — кто её носит, а не у кого это слово в имени
    stem = q_fold[:4] if len(q_fold) >= 4 else q_fold
    roles = [r for r in _roles_split(guild)[0] if fold_name(r.name) == q_fold or (len(stem) >= 4 and stem in fold_name(r.name))]
    if roles:
        return json.dumps({
            "note": f"«{q}» — это роль. Её носители — ниже, в holders; совпадения по имени — в name_matches.",
            "holders": {r.name: [_display(m) + (" [бот]" if getattr(m, "bot", False) else "") for m in r.members] for r in roles},
            "name_matches": matches[:10],
        }, ensure_ascii=False)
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


async def find_members(guild: Any, query: str) -> list[Any]:
    """Участники по упоминанию <@id>, ID или имени: точное совпадение имени важнее подстроки. Боты — в конце."""
    q = (query or "").strip().lstrip("@")
    if not q or guild is None:
        return []
    digits = q.strip("<@!>")
    if digits.isdigit():
        member = await resolve_member(guild, int(digits))
        return [member] if member is not None else []
    low = fold_name(q)
    names = lambda m: {fold_name(getattr(m, "display_name", "")), fold_name(getattr(m, "name", ""))}  # noqa: E731
    exact = [m for m in guild.members if low in names(m)]
    found = exact or [m for m in guild.members if any(low in n for n in names(m))]
    return sorted(found, key=lambda m: bool(getattr(m, "bot", False)))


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
