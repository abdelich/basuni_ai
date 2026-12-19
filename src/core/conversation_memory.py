"""
Память переписок агентов: история по каналу/треду/автору и краткий контекст веток («о чём речь»).
"""
from __future__ import annotations

from sqlalchemy import select

from .db import get_db, utcnow
from .models import AgentConversationBranch, AgentConversationMessage


async def save_message(
    role_key: str,
    guild_id: int,
    channel_id: int,
    thread_id: int | None,
    case_id: int | None,
    discord_message_id: int | None,
    author_id: int | None,
    author_display_name: str | None,
    role: str,
    content: str,
) -> None:
    """Сохранить сообщение. Для ответа ассистента author_id — тот, кому он отвечал (для фильтра по собеседнику)."""
    async with get_db() as session:
        session.add(AgentConversationMessage(
            guild_id=guild_id,
            role_key=role_key,
            channel_id=channel_id,
            thread_id=thread_id,
            case_id=case_id,
            discord_message_id=discord_message_id,
            author_id=author_id,
            author_display_name=author_display_name,
            role=role,
            content=content,
        ))
        await _upsert_branch_activity(session, role_key, guild_id, channel_id, thread_id, author_id, case_id)


async def load_recent_messages(
    role_key: str,
    guild_id: int,
    channel_id: int,
    thread_id: int | None,
    limit: int = 20,
    author_id: int | None = None,
    max_chars: int = 12000,
) -> list[dict[str, str]]:
    """
    Последние сообщения переписки (в хронологическом порядке) для контекста LLM.
    author_id — только диалог с этим собеседником. max_chars — бюджет на историю (старое отбрасывается).
    """
    q = select(AgentConversationMessage).where(
        AgentConversationMessage.guild_id == guild_id,
        AgentConversationMessage.role_key == role_key,
        AgentConversationMessage.channel_id == channel_id,
        AgentConversationMessage.thread_id.is_(None) if thread_id is None else AgentConversationMessage.thread_id == thread_id,
    )
    if author_id is not None:
        q = q.where(AgentConversationMessage.author_id == author_id)
    q = q.order_by(AgentConversationMessage.id.desc()).limit(limit)
    async with get_db() as session:
        rows = (await session.execute(q)).scalars().all()
    out: list[dict[str, str]] = []
    used = 0
    for r in rows:  # от новых к старым
        content = r.content or ""
        if used + len(content) > max_chars and out:
            break
        used += len(content)
        out.append({"role": r.role, "content": content})
    out.reverse()
    # История для API не должна начинаться с ответа ассистента
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _branch_query(role_key: str, guild_id: int, channel_id: int, thread_id: int | None, author_id: int | None):
    return select(AgentConversationBranch).where(
        AgentConversationBranch.guild_id == guild_id,
        AgentConversationBranch.role_key == role_key,
        AgentConversationBranch.channel_id == channel_id,
        AgentConversationBranch.thread_id.is_(None) if not thread_id else AgentConversationBranch.thread_id == thread_id,
        AgentConversationBranch.author_id.is_(None) if not author_id else AgentConversationBranch.author_id == author_id,
    )


async def _upsert_branch_activity(session, role_key: str, guild_id: int, channel_id: int, thread_id: int | None,
                                  author_id: int | None, case_id: int | None) -> None:
    branch = (await session.execute(_branch_query(role_key, guild_id, channel_id, thread_id, author_id))).scalars().first()
    now = utcnow()
    if branch:
        branch.last_activity_at = now
        branch.updated_at = now
        if case_id is not None:
            branch.current_case_id = case_id
    else:
        session.add(AgentConversationBranch(
            guild_id=guild_id, role_key=role_key, channel_id=channel_id, thread_id=thread_id,
            author_id=author_id, current_case_id=case_id, last_activity_at=now, updated_at=now,
        ))


async def save_branch_summary(role_key: str, guild_id: int, channel_id: int, thread_id: int | None,
                              author_id: int | None, summary: str, case_id: int | None = None) -> None:
    """Сохранить краткий контекст ветки «о чём речь» (строка КОНТЕКСТ: в ответе агента)."""
    async with get_db() as session:
        branch = (await session.execute(_branch_query(role_key, guild_id, channel_id, thread_id, author_id))).scalars().first()
        now = utcnow()
        text = (summary or "").strip()[:2000]
        if branch:
            branch.summary = text
            branch.updated_at = now
            if case_id is not None:
                branch.current_case_id = case_id
        else:
            session.add(AgentConversationBranch(
                guild_id=guild_id, role_key=role_key, channel_id=channel_id, thread_id=thread_id,
                author_id=author_id, summary=text, current_case_id=case_id, last_activity_at=now, updated_at=now,
            ))


async def load_branch_summary(role_key: str, guild_id: int, channel_id: int, thread_id: int | None,
                              author_id: int | None) -> tuple[str | None, int | None]:
    """(summary, current_case_id) ветки."""
    async with get_db() as session:
        branch = (await session.execute(_branch_query(role_key, guild_id, channel_id, thread_id, author_id))).scalars().first()
    return (branch.summary, branch.current_case_id) if branch else (None, None)


async def load_all_branch_summaries(role_key: str, guild_id: int, limit: int = 8,
                                    channel_names: dict[int, str] | None = None) -> list[dict]:
    """Последние активные ветки с контекстом — общий обзор «что происходит в других разговорах»."""
    q = (
        select(AgentConversationBranch)
        .where(AgentConversationBranch.guild_id == guild_id, AgentConversationBranch.role_key == role_key,
               AgentConversationBranch.summary.isnot(None))
        .order_by(AgentConversationBranch.last_activity_at.desc())
        .limit(limit)
    )
    async with get_db() as session:
        rows = (await session.execute(q)).scalars().all()
    return [{
        "channel_id": r.channel_id,
        "channel_name": (channel_names or {}).get(r.channel_id) or str(r.channel_id),
        "thread_id": r.thread_id,
        "author_id": r.author_id,
        "summary": r.summary,
        "current_case_id": r.current_case_id,
    } for r in rows]
