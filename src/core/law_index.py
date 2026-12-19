"""
Указатель статей закона: заголовки «Статья 7.» / «СТАТЬЯ 14.» / «Статья №20.» в тексте закона.

Нужен коду, а не модели: проверить, что статья, на которую ссылается старейшина, действительно есть
и даёт нужное право (новые законы появляются, пока бот работает), и показать последние изменения закона.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_HEAD_RE = re.compile(r"^стать[яи]\s*№?\s*(\d{1,3})(?!\.\d)\b[.:)]?\s*(.*)$", re.IGNORECASE)
_LEAD_RE = re.compile(r"^[^0-9A-Za-zА-Яа-яЁё]+")
_REJECTED_RE = re.compile(r"решени[ея]\s+суда\W{0,4}отклон", re.IGNORECASE)
# Метка, которую law.read_channel_as_document ставит перед каждым сообщением канала закона
_PUB_RE = re.compile(r"^\(опубликовано (\d{2}\.\d{2}\.\d{4})\)$")
# Конец собственно закона: дальше идёт карта закона (в ней тоже встречаются «Статья N»)
_MAP_MARK = "[ КАРТА ЗАКОНА ]"


@dataclass
class Article:
    number: int
    title: str
    text: str
    published: str = ""  # дата сообщения со статьёй, ДД.ММ.ГГГГ

    @property
    def rejected(self) -> bool:
        """Запись судебного решения «отклонено»: права не даёт."""
        return bool(_REJECTED_RE.search(self.text))

    def mentions(self, *words: str) -> bool:
        low = self.text.lower().replace("ё", "е")
        return all(w.lower().replace("ё", "е") in low for w in words)

    def has_point_with(self, *groups: tuple[str, ...]) -> bool:
        """Есть пункт (строка), где встречается хотя бы одно слово из каждой группы — норма об одном и том же."""
        for line in self.text.lower().replace("ё", "е").splitlines():
            if all(any(w in line for w in group) for group in groups):
                return True
        return False


def _heading(line: str) -> tuple[int, str] | None:
    m = _HEAD_RE.match(_LEAD_RE.sub("", line.strip()))
    if not m:
        return None
    return int(m.group(1)), m.group(2).strip().strip('*_"«» ').strip()


def parse_articles(law_text: str) -> list[Article]:
    """Статьи в порядке появления в тексте (сначала база, потом прецеденты — от старых к новым)."""
    text = (law_text or "").split(_MAP_MARK, 1)[0]
    out: list[Article] = []
    head: tuple[int, str] | None = None
    buf: list[str] = []
    pub = head_pub = ""

    def flush() -> None:
        if head is not None:
            out.append(Article(head[0], head[1], "\n".join(buf).strip(), head_pub))

    for line in text.splitlines():
        if line.startswith("=== "):  # заголовок раздела (канала)
            flush()
            head, buf, pub = None, [], ""
            continue
        stamp = _PUB_RE.match(line.strip())
        if stamp:  # новое сообщение канала; продолжение длинной статьи — без заголовка, остаётся в ней
            pub = stamp.group(1)
            continue
        found = _heading(line)
        if found:
            flush()
            head, buf, head_pub = found, [line], pub
        elif head is not None:
            buf.append(line)
    flush()
    return out


def find_articles(law_text: str, number: int | str) -> list[Article]:
    """Все статьи с этим номером (номера в законе бывают дублированы)."""
    try:
        n = int(str(number).strip().lstrip("№").split(".")[0])
    except ValueError:
        return []
    return [a for a in parse_articles(law_text) if a.number == n]


def latest_articles(law_text: str, count: int = 3) -> list[Article]:
    """Последние статьи текста закона — самые новые изменения (прецеденты идут в конце)."""
    return parse_articles(law_text)[-count:]


def _fold(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def find_by_title(law_text: str, words: list[str]) -> list[Article]:
    """Статьи, в названии которых больше всего слов темы (по основе: «службе» → «служ»): «роли Z» → роль Z, а не DJ."""
    stems = [_fold(w)[:4] for w in words if len(w) >= 3 or re.fullmatch(r"[a-z0-9]+", w or "")]
    if not stems:
        return []
    scored = [(sum(s in _fold(a.title) for s in stems), a) for a in parse_articles(law_text)]
    best = max((score for score, _ in scored), default=0)
    return [a for score, a in scored if best and score == best]


def quote_articles(articles: list[Article]) -> str:
    """Дословный текст статей из закона (дубли номеров — все, с пометкой)."""
    numbers = [a.number for a in articles]
    dups = sorted({n for n in numbers if numbers.count(n) > 1})
    parts = [f"В законе несколько статей с номером {', '.join(map(str, dups))} — присылаю все."] if dups else []
    for a in articles:
        parts.append(a.text.strip() + (f"\n_(опубликовано {a.published})_" if a.published else ""))
    return "\n\n".join(parts)
