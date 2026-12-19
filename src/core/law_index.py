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
# Конец собственно закона: дальше идёт карта закона (в ней тоже встречаются «Статья N»)
_MAP_MARK = "[ КАРТА ЗАКОНА ]"


@dataclass
class Article:
    number: int
    title: str
    text: str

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

    def flush() -> None:
        if head is not None:
            out.append(Article(head[0], head[1], "\n".join(buf).strip()))

    for line in text.splitlines():
        if line.startswith("=== "):  # заголовок раздела (канала)
            flush()
            head, buf = None, []
            continue
        found = _heading(line)
        if found:
            flush()
            head, buf = found, [line]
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
