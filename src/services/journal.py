"""Журнал надзора (elder_court_log): события в каналах суда/совета и их легитимность."""
from __future__ import annotations

import json
import logging

from src.core.db import get_db, utcnow
from src.core.models import ElderCourtLog

logger = logging.getLogger("basuni.journal")


async def log_event(guild_id: int, channel_id: int, message_id: int | None, author_id: int | None,
                    event_type: str, summary: str | None, meta: dict | None = None, legitimacy: str | None = None) -> None:
    try:
        async with get_db() as session:
            session.add(ElderCourtLog(
                guild_id=guild_id, channel_id=channel_id, message_id=message_id, author_id=author_id,
                event_type=event_type, summary=summary, meta=json.dumps(meta, ensure_ascii=False) if meta else None,
                legitimacy=legitimacy, legitimacy_at=utcnow() if legitimacy else None,
            ))
    except Exception:
        logger.exception("Не удалось записать событие журнала")
