"""
Действия совета на сервере (исполнение решений). Каталог: имя → описание, параметры, функция.

Модель не вызывает действия напрямую: она составляет план (executor.py), план проверяется защитой
(guard.py), и только потом действия выполняются по одному. Ссылки на роли/каналы/участников можно
давать по ID или по точному имени — так план может сослаться на роль, созданную шагом раньше.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Awaitable, Callable

import discord  # type: ignore[reportMissingImports]
from discord import Object, PermissionOverwrite  # type: ignore[reportMissingImports]

logger = logging.getLogger("basuni.council.actions")

REASON = "По решению совета"


class ActionFailed(Exception):
    """Действие не выполнено (объект не найден, нет прав и т.п.)."""


@dataclass
class ActionEnv:
    client: Any            # бот-исполнитель
    guild: Any
    config: Any
    office: Any = None


@dataclass(frozen=True)
class ActionSpec:
    name: str
    description: str
    params: dict[str, tuple[str, str]]  # имя → (тип JSON, описание)
    required: tuple[str, ...]
    run: Callable[..., Awaitable[str]]
    destructive: bool = False


# Аргументы-ссылки и тип объекта, на который они ссылаются
REF_KINDS = {
    "member_id": "member", "user_id": "member",
    "role_id": "role",
    "channel_id": "channel", "category_id": "channel", "voice_channel_id": "channel",
}


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    s = str(value or "").strip().lstrip("<@&#!").rstrip(">")
    return int(s) if s.isdigit() else None


def find_object(guild: Any, kind: str, value: Any) -> Any | None:
    """Найти участника/роль/канал по ID или точному имени (без учёта регистра)."""
    if guild is None or value in (None, ""):
        return None
    oid = _as_int(value)
    if kind == "member":
        if oid is not None:
            return guild.get_member(oid)
        q = str(value).strip().lstrip("@").lower()
        return next((m for m in guild.members if q in ((m.name or "").lower(), (getattr(m, "display_name", "") or "").lower())), None)
    if kind == "role":
        if oid is not None:
            return guild.get_role(oid)
        q = str(value).strip().lstrip("@").lower()
        return next((r for r in guild.roles if (r.name or "").lower() == q), None)
    if oid is not None:
        return guild.get_channel(oid)
    q = str(value).strip().lstrip("#").lower()
    return next((c for c in guild.channels if (c.name or "").lower() == q), None)


def resolve_refs(guild: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Заменить имена существующих объектов на их ID (для проверки защитой и выполнения)."""
    out = dict(args)
    for key, kind in REF_KINDS.items():
        if key in out and out[key] not in (None, "", 0):
            if _as_int(out[key]) is not None:
                out[key] = _as_int(out[key])
                continue
            obj = find_object(guild, kind, out[key])
            if obj is not None:
                out[key] = obj.id
    if "target_id" in out:
        kind = "member" if (out.get("target_type") or "role") == "member" else "role"
        obj = find_object(guild, kind, out["target_id"])
        if obj is not None:
            out["target_id"] = obj.id
    return out


async def _member(env: ActionEnv, value: Any) -> Any:
    member = find_object(env.guild, "member", value)
    if member is None and _as_int(value) is not None:
        try:
            member = await env.guild.fetch_member(_as_int(value))
        except Exception:
            member = None
    if member is None:
        raise ActionFailed(f"участник {value} не найден")
    return member


def _role(env: ActionEnv, value: Any) -> Any:
    role = find_object(env.guild, "role", value)
    if role is None:
        raise ActionFailed(f"роль {value} не найдена")
    return role


def _channel(env: ActionEnv, value: Any) -> Any:
    channel = find_object(env.guild, "channel", value)
    if channel is None:
        raise ActionFailed(f"канал {value} не найден")
    return channel


async def _message(env: ActionEnv, channel_id: Any, message_id: Any) -> Any:
    channel = _channel(env, channel_id)
    try:
        return await channel.fetch_message(int(message_id))
    except Exception:
        raise ActionFailed(f"сообщение {message_id} не найдено")


# ---------- Участники ----------
async def add_role_to_member(env: ActionEnv, member_id: Any, role_id: Any) -> str:
    member, role = await _member(env, member_id), _role(env, role_id)
    await member.add_roles(role, reason=REASON)
    return f"роль «{role.name}» выдана {member.display_name}"


async def remove_role_from_member(env: ActionEnv, member_id: Any, role_id: Any) -> str:
    member, role = await _member(env, member_id), _role(env, role_id)
    await member.remove_roles(role, reason=REASON)
    return f"роль «{role.name}» снята у {member.display_name}"


async def remove_all_roles(env: ActionEnv, member_id: Any) -> str:
    member = await _member(env, member_id)
    roles = [r for r in member.roles if not r.is_default() and not getattr(r, "managed", False)]
    if roles:
        await member.remove_roles(*roles, reason=REASON)
    return f"у {member.display_name} сняты роли: {', '.join(r.name for r in roles) or 'нет ролей'}"


async def timeout_member(env: ActionEnv, member_id: Any, duration_minutes: Any = 60) -> str:
    member = await _member(env, member_id)
    minutes = max(1, min(int(duration_minutes or 60), 40320))
    await member.timeout(timedelta(minutes=minutes), reason=REASON)
    return f"таймаут {member.display_name} на {minutes} мин"


async def remove_timeout(env: ActionEnv, member_id: Any) -> str:
    member = await _member(env, member_id)
    await member.timeout(None, reason=REASON)
    return f"таймаут снят с {member.display_name}"


async def kick_member(env: ActionEnv, member_id: Any, reason: str = "") -> str:
    member = await _member(env, member_id)
    await member.kick(reason=(reason or REASON)[:512])
    return f"{member.display_name} исключён (kick)"


async def ban_member(env: ActionEnv, member_id: Any, reason: str = "", delete_message_days: Any = 0) -> str:
    mid = _as_int(member_id)
    if mid is None:
        mid = (await _member(env, member_id)).id
    days = min(7, max(0, int(delete_message_days or 0)))
    await env.guild.ban(Object(id=mid), reason=(reason or REASON)[:512], delete_message_seconds=days * 86400)
    return f"участник {mid} забанен"


async def unban_member(env: ActionEnv, user_id: Any, reason: str = "") -> str:
    uid = _as_int(user_id)
    if uid is None:
        raise ActionFailed("для разбана нужен Discord ID")
    await env.guild.unban(Object(id=uid), reason=(reason or REASON)[:512])
    return f"пользователь {uid} разбанен"


async def set_member_nick(env: ActionEnv, member_id: Any, nick: str = "") -> str:
    member = await _member(env, member_id)
    await member.edit(nick=(nick or "")[:32] or None, reason=REASON)
    return f"ник {member.name}: {nick or '(сброшен)'}"


async def move_member_voice(env: ActionEnv, member_id: Any, voice_channel_id: Any = 0) -> str:
    member = await _member(env, member_id)
    if not member.voice or not member.voice.channel:
        raise ActionFailed(f"{member.display_name} не в голосовом канале")
    target = None if not voice_channel_id else _channel(env, voice_channel_id)
    await member.move_to(target, reason=REASON)
    return f"{member.display_name} {'перемещён в ' + target.name if target else 'отключён от голосового канала'}"


# ---------- Роли ----------
async def create_role(env: ActionEnv, name: str, color: Any = 0, hoist: Any = False, mentionable: Any = False,
                      permissions_value: Any = 0) -> str:
    existing = find_object(env.guild, "role", name)
    if existing is not None:
        return f"роль «{existing.name}» уже есть (id={existing.id}) — не создаю повторно"
    role = await env.guild.create_role(
        name=(name or "Новая роль")[:100], color=discord.Color(int(color or 0)), hoist=bool(hoist),
        mentionable=bool(mentionable), permissions=discord.Permissions(permissions=int(permissions_value or 0)), reason=REASON,
    )
    return f"роль «{role.name}» создана (id={role.id})"


async def delete_role(env: ActionEnv, role_id: Any) -> str:
    role = _role(env, role_id)
    await role.delete(reason=REASON)
    return f"роль «{role.name}» удалена"


async def edit_role(env: ActionEnv, role_id: Any, name: str = "", color: Any = -1, hoist: Any = None, mentionable: Any = None) -> str:
    role = _role(env, role_id)
    kwargs: dict[str, Any] = {}
    if name:
        kwargs["name"] = name[:100]
    if color not in (None, "", -1) and int(color) >= 0:
        kwargs["color"] = discord.Color(int(color))
    if hoist is not None:
        kwargs["hoist"] = bool(hoist)
    if mentionable is not None:
        kwargs["mentionable"] = bool(mentionable)
    await role.edit(reason=REASON, **kwargs)
    return f"роль «{role.name}» изменена"


# ---------- Каналы ----------
async def create_text_channel(env: ActionEnv, name: str, category_id: Any = 0, topic: str = "", slowmode_seconds: Any = 0) -> str:
    kwargs: dict[str, Any] = {"name": (name or "канал")[:100], "topic": (topic or "")[:1024],
                              "slowmode_delay": min(21600, max(0, int(slowmode_seconds or 0)))}
    if category_id:
        kwargs["category"] = _channel(env, category_id)
    ch = await env.guild.create_text_channel(reason=REASON, **kwargs)
    return f"текстовый канал #{ch.name} создан (id={ch.id})"


async def create_voice_channel(env: ActionEnv, name: str, category_id: Any = 0, user_limit: Any = 0) -> str:
    kwargs: dict[str, Any] = {"name": (name or "голос")[:100], "user_limit": min(99, max(0, int(user_limit or 0)))}
    if category_id:
        kwargs["category"] = _channel(env, category_id)
    ch = await env.guild.create_voice_channel(reason=REASON, **kwargs)
    return f"голосовой канал {ch.name} создан (id={ch.id})"


async def create_category(env: ActionEnv, name: str) -> str:
    cat = await env.guild.create_category(name=(name or "Категория")[:100], reason=REASON)
    return f"категория {cat.name} создана (id={cat.id})"


async def delete_channel(env: ActionEnv, channel_id: Any) -> str:
    ch = _channel(env, channel_id)
    await ch.delete(reason=REASON)
    return f"канал {ch.name} удалён"


async def edit_channel(env: ActionEnv, channel_id: Any, name: str = "", topic: Any = None, slowmode_seconds: Any = -1,
                       category_id: Any = 0) -> str:
    ch = _channel(env, channel_id)
    kwargs: dict[str, Any] = {}
    if name:
        kwargs["name"] = name[:100]
    if topic is not None:
        kwargs["topic"] = str(topic)[:1024]
    if slowmode_seconds not in (None, "") and int(slowmode_seconds) >= 0:
        kwargs["slowmode_delay"] = min(21600, int(slowmode_seconds))
    if category_id:
        kwargs["category"] = _channel(env, category_id)
    await ch.edit(reason=REASON, **kwargs)
    return f"канал {ch.name} изменён"


def _perm(value: Any) -> bool | None:
    v = str(value or "inherit").strip().lower()
    return True if v == "allow" else False if v == "deny" else None


async def set_channel_permission(env: ActionEnv, channel_id: Any, target_id: Any, target_type: str = "role",
                                 view: str = "inherit", send: str = "inherit") -> str:
    ch = _channel(env, channel_id)
    if (target_type or "role") == "member":
        target = await _member(env, target_id)
    else:
        target = _role(env, target_id)
    await ch.set_permissions(target, overwrite=PermissionOverwrite(view_channel=_perm(view), send_messages=_perm(send)), reason=REASON)
    return f"права канала {ch.name} для {getattr(target, 'name', target_id)}: просмотр={view}, отправка={send}"


async def purge_channel_messages(env: ActionEnv, channel_id: Any, limit: Any = 50) -> str:
    ch = _channel(env, channel_id)
    deleted = await ch.purge(limit=min(100, max(1, int(limit or 50))), reason=REASON)
    return f"в {ch.name} удалено сообщений: {len(deleted)}"


async def create_thread(env: ActionEnv, channel_id: Any, name: str, message_id: Any = 0) -> str:
    ch = _channel(env, channel_id)
    if message_id:
        msg = await _message(env, channel_id, message_id)
        thread = await msg.create_thread(name=(name or "Тред")[:100])
    else:
        thread = await ch.create_thread(name=(name or "Тред")[:100], type=discord.ChannelType.public_thread, reason=REASON)
    return f"тред {thread.name} создан (id={thread.id})"


async def create_invite(env: ActionEnv, channel_id: Any, max_age_seconds: Any = 0, max_uses: Any = 0) -> str:
    ch = _channel(env, channel_id)
    inv = await ch.create_invite(max_age=int(max_age_seconds or 0), max_uses=int(max_uses or 0), reason=REASON)
    return f"приглашение {inv.url}"


# ---------- Сообщения ----------
async def send_message_to_channel(env: ActionEnv, channel_id: Any, content: str) -> str:
    from src.core.messaging import send_long
    ch = _channel(env, channel_id)
    await send_long(ch, content or "")
    return f"сообщение отправлено в #{ch.name}"


async def delete_message(env: ActionEnv, channel_id: Any, message_id: Any) -> str:
    msg = await _message(env, channel_id, message_id)
    await msg.delete()
    return "сообщение удалено"


async def pin_message(env: ActionEnv, channel_id: Any, message_id: Any) -> str:
    await (await _message(env, channel_id, message_id)).pin(reason=REASON)
    return "сообщение закреплено"


async def unpin_message(env: ActionEnv, channel_id: Any, message_id: Any) -> str:
    await (await _message(env, channel_id, message_id)).unpin(reason=REASON)
    return "сообщение откреплено"


# ---------- Закон ----------
async def publish_law_article(env: ActionEnv, title: str, text: str) -> str:
    """Новая статья закона в канал права: номер = последний «Статья №N» + 1."""
    from src.core.law import law_cache
    from src.core.messaging import send_long
    from src.office.precedents import last_article_number

    cid = env.config.channels().get("law_judicial_precedents")
    ch = env.client.get_channel(cid) if cid else None
    if ch is None:
        raise ActionFailed("канал закона (law_judicial_precedents) не найден")
    body = (text or "").strip()
    if len(body) < 5:
        raise ActionFailed("пустой текст статьи")
    number = await last_article_number(ch, env.guild.id) + 1
    await send_long(ch, f"**Статья №{number}. {(title or 'Без названия').strip()[:200]}**\n\n{body[:3800]}")
    law_cache.invalidate(env.guild.id)
    return f"опубликована статья №{number} «{title}»"


def _spec(name: str, description: str, run, params: dict[str, tuple[str, str]], required: tuple[str, ...],
          destructive: bool = False) -> ActionSpec:
    return ActionSpec(name, description, params, required, run, destructive)


_ID = "ID или точное имя"
ACTIONS: dict[str, ActionSpec] = {s.name: s for s in (
    _spec("publish_law_article", "Опубликовать новую статью закона (номер — автоматически). Только для принятого законопроекта.",
          publish_law_article, {"title": ("string", "Название закона"), "text": ("string", "ТОЛЬКО пронумерованные положения 1) 2) 3)")},
          ("title", "text")),
    _spec("add_role_to_member", "Выдать роль участнику.", add_role_to_member,
          {"member_id": ("string", f"Участник: {_ID}"), "role_id": ("string", f"Роль: {_ID}")}, ("member_id", "role_id")),
    _spec("remove_role_from_member", "Снять роль у участника.", remove_role_from_member,
          {"member_id": ("string", f"Участник: {_ID}"), "role_id": ("string", f"Роль: {_ID}")}, ("member_id", "role_id")),
    _spec("remove_all_roles", "Снять у участника ВСЕ роли.", remove_all_roles,
          {"member_id": ("string", f"Участник: {_ID}")}, ("member_id",)),
    _spec("timeout_member", "Таймаут (мут) участнику.", timeout_member,
          {"member_id": ("string", f"Участник: {_ID}"), "duration_minutes": ("integer", "Минут (≤40320)")}, ("member_id",)),
    _spec("remove_timeout", "Снять таймаут.", remove_timeout, {"member_id": ("string", f"Участник: {_ID}")}, ("member_id",)),
    _spec("kick_member", "Исключить участника (kick).", kick_member,
          {"member_id": ("string", f"Участник: {_ID}"), "reason": ("string", "Причина")}, ("member_id",), destructive=True),
    _spec("ban_member", "Забанить участника.", ban_member,
          {"member_id": ("string", f"Участник: {_ID}"), "reason": ("string", "Причина"),
           "delete_message_days": ("integer", "Удалить сообщения за 0–7 дней")}, ("member_id",), destructive=True),
    _spec("unban_member", "Разбанить пользователя.", unban_member,
          {"user_id": ("string", "Discord ID"), "reason": ("string", "Причина")}, ("user_id",)),
    _spec("set_member_nick", "Сменить ник участника (пусто — сбросить).", set_member_nick,
          {"member_id": ("string", f"Участник: {_ID}"), "nick": ("string", "Новый ник")}, ("member_id",)),
    _spec("move_member_voice", "Переместить участника в голосовой канал (0 — отключить).", move_member_voice,
          {"member_id": ("string", f"Участник: {_ID}"), "voice_channel_id": ("string", f"Канал: {_ID} или 0")}, ("member_id",)),
    _spec("create_role", "Создать роль (если такой ещё нет).", create_role,
          {"name": ("string", "Название"), "color": ("integer", "Цвет 0xRRGGBB десятичным"), "hoist": ("boolean", "Показывать отдельно"),
           "mentionable": ("boolean", "Можно упоминать"), "permissions_value": ("integer", "Битовая маска прав (0 — без прав)")}, ("name",)),
    _spec("delete_role", "Удалить роль.", delete_role, {"role_id": ("string", f"Роль: {_ID}")}, ("role_id",), destructive=True),
    _spec("edit_role", "Изменить роль.", edit_role,
          {"role_id": ("string", f"Роль: {_ID}"), "name": ("string", "Новое название"), "color": ("integer", "Цвет или -1"),
           "hoist": ("boolean", "Показывать отдельно"), "mentionable": ("boolean", "Можно упоминать")}, ("role_id",)),
    _spec("create_text_channel", "Создать текстовый канал.", create_text_channel,
          {"name": ("string", "Название"), "category_id": ("string", f"Категория: {_ID}"), "topic": ("string", "Тема"),
           "slowmode_seconds": ("integer", "Медленный режим, сек")}, ("name",)),
    _spec("create_voice_channel", "Создать голосовой канал.", create_voice_channel,
          {"name": ("string", "Название"), "category_id": ("string", f"Категория: {_ID}"), "user_limit": ("integer", "Лимит (0 — нет)")},
          ("name",)),
    _spec("create_category", "Создать категорию.", create_category, {"name": ("string", "Название")}, ("name",)),
    _spec("delete_channel", "Удалить канал или категорию.", delete_channel,
          {"channel_id": ("string", f"Канал: {_ID}")}, ("channel_id",), destructive=True),
    _spec("edit_channel", "Изменить канал.", edit_channel,
          {"channel_id": ("string", f"Канал: {_ID}"), "name": ("string", "Новое название"), "topic": ("string", "Тема"),
           "slowmode_seconds": ("integer", "Медленный режим или -1"), "category_id": ("string", f"Категория: {_ID}")}, ("channel_id",)),
    _spec("set_channel_permission", "Права канала для роли или участника.", set_channel_permission,
          {"channel_id": ("string", f"Канал: {_ID}"), "target_id": ("string", f"Роль или участник: {_ID}"),
           "target_type": ("string", "role | member"), "view": ("string", "allow | deny | inherit"),
           "send": ("string", "allow | deny | inherit")}, ("channel_id", "target_id")),
    _spec("purge_channel_messages", "Удалить последние сообщения канала (≤100).", purge_channel_messages,
          {"channel_id": ("string", f"Канал: {_ID}"), "limit": ("integer", "Сколько")}, ("channel_id",), destructive=True),
    _spec("create_thread", "Создать тред.", create_thread,
          {"channel_id": ("string", f"Канал: {_ID}"), "name": ("string", "Название"), "message_id": ("string", "От сообщения (необязательно)")},
          ("channel_id", "name")),
    _spec("create_invite", "Создать приглашение.", create_invite,
          {"channel_id": ("string", f"Канал: {_ID}"), "max_age_seconds": ("integer", "Срок, сек (0 — бессрочно)"),
           "max_uses": ("integer", "Использований (0 — без лимита)")}, ("channel_id",)),
    _spec("send_message_to_channel", "Отправить сообщение в канал.", send_message_to_channel,
          {"channel_id": ("string", f"Канал: {_ID}"), "content": ("string", "Текст")}, ("channel_id", "content")),
    _spec("delete_message", "Удалить сообщение.", delete_message,
          {"channel_id": ("string", f"Канал: {_ID}"), "message_id": ("string", "ID сообщения")}, ("channel_id", "message_id"), destructive=True),
    _spec("pin_message", "Закрепить сообщение.", pin_message,
          {"channel_id": ("string", f"Канал: {_ID}"), "message_id": ("string", "ID сообщения")}, ("channel_id", "message_id")),
    _spec("unpin_message", "Открепить сообщение.", unpin_message,
          {"channel_id": ("string", f"Канал: {_ID}"), "message_id": ("string", "ID сообщения")}, ("channel_id", "message_id")),
)}


def catalog_text() -> str:
    """Каталог действий для промпта планировщика."""
    lines = []
    for s in ACTIONS.values():
        params = ", ".join(f"{k}{'' if k in s.required else '?'}: {t} — {d}" for k, (t, d) in s.params.items())
        lines.append(f"- {s.name}({params}) — {s.description}")
    return "\n".join(lines)


def describe(action: str, args: dict[str, Any]) -> str:
    shown = ", ".join(f"{k}={str(v)[:60]}" for k, v in args.items() if k not in ("text", "content"))
    return f"{action}({shown})"


async def run_action(env: ActionEnv, action: str, args: dict[str, Any]) -> str:
    spec = ACTIONS.get(action)
    if spec is None:
        raise ActionFailed(f"неизвестное действие {action}")
    accepted = {k: v for k, v in args.items() if k in spec.params}
    missing = [k for k in spec.required if accepted.get(k) in (None, "")]
    if missing:
        raise ActionFailed(f"не хватает аргументов: {', '.join(missing)}")
    try:
        return await spec.run(env, **accepted)
    except ActionFailed:
        raise
    except discord.Forbidden:
        raise ActionFailed("у бота нет прав на это действие")
    except discord.HTTPException as e:
        raise ActionFailed(f"Discord отклонил запрос: {e.text or e.status}")
    except (TypeError, ValueError) as e:
        raise ActionFailed(f"некорректные аргументы: {e}")


def lookup_json(guild: Any, query: str) -> str:
    """Справка для планировщика: участник/роль/канал по ID или имени."""
    out: dict[str, Any] = {}
    member = find_object(guild, "member", query)
    if member is not None:
        out["member"] = {"id": member.id, "name": member.name, "display_name": member.display_name,
                         "roles": [{"id": r.id, "name": r.name} for r in member.roles if not r.is_default()]}
    role = find_object(guild, "role", query)
    if role is not None:
        out["role"] = {"id": role.id, "name": role.name, "members": len(role.members)}
    channel = find_object(guild, "channel", query)
    if channel is not None:
        out["channel"] = {"id": channel.id, "name": channel.name, "type": str(channel.type)}
    if not out:
        q = str(query or "").strip().lstrip("@#").lower()
        similar = [m.display_name for m in guild.members if q and q in (m.display_name or "").lower()][:10]
        return json.dumps({"found": False, "similar_members": similar}, ensure_ascii=False)
    return json.dumps(out, ensure_ascii=False)
