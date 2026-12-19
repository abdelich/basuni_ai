"""
Правила старейшин (конституция: ст. IV, XV, ст. 19): типы дел, допустимые решения, проверки.
Чистые функции без Discord и БД — легко тестировать.
"""
from __future__ import annotations

import re

from src.services.rules import (  # noqa: F401 — правила живут в services/rules.py, здесь реэкспорт
    PETITION_TYPES,
    RETURNED_DECISION_LABELS,
    ElderCaseType,
    ReturnedDecision,
    check_returned_decision,
    is_petition_type,
    rejection_reason_problem,
)

__all__ = [
    "PETITION_TYPES", "RETURNED_DECISION_LABELS", "ElderCaseType", "ReturnedDecision", "check_returned_decision",
    "is_petition_type", "rejection_reason_problem", "is_emoji_only", "looks_like_petition",
]


# --- Эвристики для подсказки модели (не влияют на действия) ---

_PETITION_MARKERS = (
    "законопроект", "референдум", "гражданская инициатива", "гражданскую инициативу", "прошение",
    "подай в суд", "передай в суд", "подай прошение", "предлагаю закон", "статья 19", "ст. 19",
)
_QUESTION_STARTS = ("какие", "какой", "какая", "когда", "кто ", "что такое", "что значит", "как ", "сколько", "где ", "почему", "зачем")


def looks_like_petition(content: str) -> bool:
    """Похоже на заявку (законопроект/референдум/инициатива), а не на вопрос. Только подсказка для модели."""
    t = (content or "").strip().lower().replace("ё", "е")
    if len(t) < 15 or t.endswith("?") or t.startswith(_QUESTION_STARTS):
        return False
    return any(m in t for m in _PETITION_MARKERS)


def guess_case_type(content: str) -> str:
    t = (content or "").lower()
    if "референдум" in t:
        return ElderCaseType.REFERENDUM_REQUEST.value
    if "законопроект" in t or "закон о" in t or "закон про" in t:
        return ElderCaseType.BILL.value
    return ElderCaseType.CIVIL_INITIATIVE.value


def is_emoji_only(content: str) -> bool:
    """Только эмодзи (:word:, <:name:id>, Unicode) — отвечаем эмодзи без вызова модели."""
    s = (content or "").strip()
    if not s:
        return False
    if re.fullmatch(r"(:\w+:\s*)+", s) or re.fullmatch(r"(<a?:\w+:\d+>\s*)+", s):
        return True
    if len(s) <= 8 and all(not c.isalnum() for c in s) and any(ord(c) >= 0x2600 for c in s):
        return True
    return False
