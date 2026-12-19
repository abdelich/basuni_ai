"""
Разбор голоса из текста сообщения («за» / «против»).

Раньше голос определялся поиском подстроки, из-за чего «не одобряю» считалось «за»
(содержит «одобряю»), а «закон» или «дело» — голосом (содержат «за»/«да»).
Здесь — разбор по словам с учётом отрицания «не» и неоднозначности.
"""
from __future__ import annotations

import re

_STRONG_YES = {
    "одобряю", "одобряем", "одобрить", "одобрено", "поддерживаю", "поддерживаем",
    "согласен", "согласна", "согласны", "принимаю", "принимаем", "yes", "👍", "✅", "✔",
}
_STRONG_NO = {
    "против", "отклоняю", "отклоняем", "отклонить", "отклонено", "отказываю", "отказать",
    "no", "👎", "❌", "✖",
}
# Короткие слова, которые часто встречаются в обычной речи («за последние дни», «да ладно»):
# считаем голосом только в коротком сообщении или в начале сообщения с пунктуацией («За. Потому что…»).
_WEAK_YES_WORDS = {"за", "да"}
_WEAK_NO_WORDS = {"нет"}
# Символы «+» / «-» — только если это всё сообщение или его начало («+ согласен»), иначе ловится «по-моему»
_SYMBOL_VOTES = {"+": "yes", "-": "no"}

_TOKEN_RE = re.compile(r"[a-zа-я]+|[+\-]|👍|👎|✅|❌|✔|✖")
_NOISE_RE = re.compile(r"<[@#][!&]?\d+>|<a?:\w+:\d+>|(?:дел[оау]|case)\s*(?:№|#|n)?\s*\d+", re.IGNORECASE)
_EXPLICIT_RE = re.compile(r"\b(?:голосую|голос|я|мы|мое решение)\s*[:\-—]?\s*(за|против|да|нет)\b")
_LEADING_RE = re.compile(r"^\s*(за|да|нет|\+|-)(?:\s*[.,!:;—–]|\s*$)")
_CASE_NO_RE = re.compile(r"(?:дел[оау]|case)\s*(?:№|#|n)?\s*(\d+)", re.IGNORECASE)

SHORT_MESSAGE_WORDS = 4


def _normalize(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def extract_case_number(text: str) -> int | None:
    """«по делу №3», «дело 3», «case 3» → 3."""
    m = _CASE_NO_RE.search(text or "")
    return int(m.group(1)) if m else None


def parse_vote(text: str) -> str | None:
    """Вернуть "yes", "no" или None (не голос / неоднозначно)."""
    cleaned = _NOISE_RE.sub(" ", _normalize(text)).strip()
    if not cleaned:
        return None
    explicit = _EXPLICIT_RE.search(cleaned)
    if explicit:
        return "yes" if explicit.group(1) in ("за", "да") else "no"
    tokens = _TOKEN_RE.findall(cleaned)
    if not tokens:
        return None
    short = len(tokens) <= SHORT_MESSAGE_WORDS
    leading = _LEADING_RE.match(cleaned) is not None
    yes = no = 0
    for i, tok in enumerate(tokens):
        negated = i > 0 and tokens[i - 1] == "не"
        value: str | None = None
        if tok in _STRONG_YES:
            value = "yes"
        elif tok in _STRONG_NO:
            value = "no"
        elif tok in _WEAK_YES_WORDS and (short or (i == 0 and leading)):
            value = "yes"
        elif tok in _WEAK_NO_WORDS and (short or (i == 0 and leading)):
            value = "no"
        elif tok in _SYMBOL_VOTES and (len(tokens) == 1 or (i == 0 and leading)):
            value = _SYMBOL_VOTES[tok]
        if value is None:
            continue
        if negated:  # «не одобряю» = против, «не против» = за
            value = "no" if value == "yes" else "yes"
        if value == "yes":
            yes += 1
        else:
            no += 1
    if yes and not no:
        return "yes"
    if no and not yes:
        return "no"
    return None


def looks_like_vote(text: str) -> bool:
    return parse_vote(text) is not None
