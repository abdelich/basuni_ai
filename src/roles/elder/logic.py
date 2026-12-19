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
    "numbered_options", "resolve_choice", "asks_about_roles", "asks_about_news", "asks_about_process", "same_question",
    "same_reply",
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


# --- Выбор варианта из прошлого ответа («1», «первый», «давай второй») ---

_OPTION_RE = re.compile(r"^\s*(?:\*\*)?(\d{1,2})[.)](?:\*\*)?\s+(.+)$")
_ORDINALS = {"перв": 1, "втор": 2, "трет": 3, "четв": 4, "пят": 5}
_DIGIT_RE = re.compile(r"(?<![\d.,])(\d{1,2})(?![\d.,])")


def numbered_options(text: str) -> dict[int, str]:
    """Пронумерованные варианты («1. …», «2) …») в тексте ответа."""
    out: dict[int, str] = {}
    for line in (text or "").splitlines():
        m = _OPTION_RE.match(line)
        if m:
            out[int(m.group(1))] = m.group(2).strip().strip('*"«»').strip()
    return out if len(out) >= 2 else {}


def resolve_choice(content: str, last_reply: str) -> tuple[int, str] | None:
    """Короткий ответ гражданина, который выбирает вариант из прошлого ответа старейшины: (номер, текст варианта)."""
    options = numbered_options(last_reply)
    t = (content or "").strip().lower()
    if not options or not t or len(t) > 80:
        return None
    n = None
    m = _DIGIT_RE.search(t)
    if m:
        n = int(m.group(1))
    else:
        for stem, num in _ORDINALS.items():
            if re.search(rf"\b{stem}(ый|ой|ий|ая|ое|ую|ым|ого)\b", t):
                n = num
                break
    if n is None or n not in options:
        return None
    return n, options[n]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[а-яёa-z0-9]+", (text or "").lower().replace("ё", "е")) if len(w) > 1 or w.isdigit()}


def same_question(a: str, b: str) -> bool:
    """Человек переспросил то же самое («а кто судьи?» → «а судьи кто?»)."""
    wa, wb = _words(a), _words(b)
    return bool(wa) and bool(wb) and len(wa & wb) / len(wa | wb) >= 0.6


def same_reply(a: str, b: str) -> bool:
    """Ответ почти дословно повторяет прошлый."""
    wa, wb = _words(a), _words(b)
    return len(wa) >= 4 and len(wb) >= 4 and len(wa & wb) / len(wa | wb) >= 0.7


_ROLES_Q_RE = re.compile(
    r"(\bрол[ьиейяю]\w*|кто\s+(ещ[её]\s+)?(тут|здесь|есть)\b|кто есть кто|кто\s+(сейчас\s+)?(судь|в совете|прокурор|старейшин|в кгб|кпп)"
    r"|\b(судь\w*|прокурор\w*|совет\w*|старейшин\w*|кгб|кпп)\s+кто\b)",
    re.IGNORECASE,
)


_NEWS_Q_RE = re.compile(
    r"(что\s+нового|что\s+происходит|что\s+творится|какие\s+(сейчас\s+)?дела|что\s+(с|по)\s+делам|что\s+приняли|"
    r"новост|какие\s+новые\s+закон|что\s+в\s+суде|что\s+решил\s+суд)",
    re.IGNORECASE,
)


_PROCESS_Q_RE = re.compile(
    r"(процесс|процедур|как\s+(будет\s+)?(проход|пройд|ид[её]т|рассматрива)|что\s+(будет\s+)?дальше|путь\s+дела|этап|"
    r"совет\w*\s+(что|просто|только|голосу|исполня)|кто\s+исполня|куда\s+(пойд|уйд)[её]т)",
    re.IGNORECASE,
)


def asks_about_process(content: str) -> bool:
    """Вопрос о пути дела (суд → совет → исполнение) — ответ в блоке [ ПУТЬ ДЕЛА ]."""
    t = (content or "").strip()
    return len(t) < 200 and bool(_PROCESS_Q_RE.search(t))


def asks_about_news(content: str) -> bool:
    """Вопрос «что происходит на сервере» — ответ в сводке [ ЧТО ПРОИСХОДИТ ], справки не нужны."""
    t = (content or "").strip()
    return len(t) < 120 and bool(_NEWS_Q_RE.search(t))


def asks_about_roles(content: str) -> bool:
    """Вопрос о ролях и людях на сервере (отвечать по списку [ СЕРВЕР ], а не по описанию органов в законе)."""
    t = (content or "").strip()
    return len(t) < 80 and "«" not in t and bool(_ROLES_Q_RE.search(t))  # цитата или длинный текст — не вопрос о ролях
