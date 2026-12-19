"""
Правила старейшин (конституция: ст. IV, XV, ст. 19): типы дел, допустимые решения, проверки.
Чистые функции без Discord и БД — легко тестировать.
"""
from __future__ import annotations

import re
from enum import Enum


class ElderCaseType(str, Enum):
    APPEAL_PROCEDURE = "appeal_procedure"
    REFERENDUM_REQUEST = "referendum_request"
    CIVIL_INITIATIVE = "civil_initiative"
    BILL = "bill"
    NOT_ESTABLISHED_BY_COURT = "not_established_by_court"


class ReturnedDecision(str, Enum):
    """Решения по делу, возвращённому старейшинам (срок суда истёк / судьи разошлись)."""
    SEND_TO_COUNCIL = "send_to_council"
    RETURN_TO_COURT = "return_to_court"
    CONFIRM_PROCESS = "confirm_process"


RETURNED_DECISION_LABELS = {
    "send_to_council": "передать на исполнение в совет",
    "return_to_court": "вернуть в суд (однократно)",
    "confirm_process": "подтвердить процесс суда, дело закрыто без исполнения",
}

PETITION_TYPES = (ElderCaseType.REFERENDUM_REQUEST.value, ElderCaseType.CIVIL_INITIATIVE.value, ElderCaseType.BILL.value)


def is_petition_type(case_type: str) -> bool:
    return case_type in PETITION_TYPES


def check_returned_decision(decision: str, returned_to_court_count: int) -> str | None:
    """None — решение допустимо; иначе текст причины отказа."""
    allowed = {d.value for d in ReturnedDecision}
    if decision not in allowed:
        return f"Недопустимое решение «{decision}». Допустимо: {', '.join(sorted(allowed))}."
    if decision == ReturnedDecision.RETURN_TO_COURT.value and returned_to_court_count >= 1:
        return ("Старейшины уже возвращали это дело в суд. Повторно вмешиваться нельзя (ст. IV): "
                "выбери send_to_council или confirm_process.")
    return None


# --- Отклонение заявки: только по формальным основаниям ---
# По правилам этого сервера старейшина — процедурный орган: содержание инициативы оценивает суд.
# Отказ допустим только по процедуре (дубликат, нет ПМЖ, нарушение конкретной статьи).
_MORAL_REASON_STEMS = (
    "дискриминац", "равенств", "гуманн", "гуманизм", "толерант", "расизм", "расист", "ксенофоб",
    "достоинств", "права человек", "нравствен", "этическ", "этичн", "морал", "неуважени",
    "оскорбит", "неприемлем", "недопустим с точки", "конструктивн",
)
_ARTICLE_REF_RE = re.compile(r"(ст\.|стать[яеиюй]|пункт|п\.\s*\d|част[ьи]\s*\d|§)", re.IGNORECASE)


def rejection_reason_problem(reasoning: str) -> str | None:
    """
    Проверка причины отказа. None — причина допустима.
    Отказ без ссылки на статью закона или по моральным мотивам не принимается.
    """
    text = (reasoning or "").strip()
    if len(text) < 10:
        return "Причина отказа пуста. Укажи формальное основание со ссылкой на статью закона."
    lower = text.lower().replace("ё", "е")
    if any(stem in lower for stem in _MORAL_REASON_STEMS):
        return ("Отказ по моральным/этическим мотивам не допускается: оценку содержания даёт суд. "
                "Отклонить можно только по процедуре (дубликат, нет ПМЖ, нарушение конкретной статьи). "
                "Если формального основания нет — прими заявку через accept_petition.")
    if not _ARTICLE_REF_RE.search(text) and "дубликат" not in lower and "пмж" not in lower:
        return ("В причине отказа нет ссылки на статью закона. Укажи статью/пункт или прими заявку через accept_petition.")
    return None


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
