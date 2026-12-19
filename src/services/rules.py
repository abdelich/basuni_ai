"""
Правила конституции для дел (ст. IV, XV, ст. 19): типы дел, решения старейшин, проверка причин отказа.
Чистые функции без Discord и БД. Используются и канцелярией (src/office), и ботами.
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
