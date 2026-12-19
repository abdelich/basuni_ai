"""
Правила старейшин (конституция: ст. IV, XV, ст. 19): типы дел, допустимые решения, проверки.
Чистые функции без Discord и БД — легко тестировать.
"""
from __future__ import annotations

import re

from src.core.law_index import Article, find_articles, find_by_title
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
    "same_reply", "asks_to_remind", "wants_full_text", "article_refs", "topic_words", "requested_articles",
    "asks_about_law", "law_topic_articles",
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
    r"(\bрол[ьиейяю]\w*|кто\s+(ещ[её]\s+)?(тут|здесь|есть)\b|кто есть кто"
    r"|\bкто\b[^?.!]{0,25}\b(судь|член\w* совет|в совет|прокурор|старейшин|кгб|кпп)"
    r"|\b(судь\w*|прокурор\w*|совет\w*|старейшин\w*|кгб|кпп)\b[^?.!]{0,25}\bкто\b)",
    re.IGNORECASE,
)


_NEWS_Q_RE = re.compile(
    r"(что\s+нового|что\s+происходит|что\s+творится|какие\s+(сейчас\s+)?дела|что\s+(с|по)\s+делам|что\s+приняли|"
    r"новост|какие\s+новые\s+закон|что\s+в\s+суде|что\s+решил\s+суд|\bдел[оау]?\b[^?.!]{0,30}(стоит|висит|двига|застрял)|"
    r"проголосова|не\s+голосова|\bголос(а|ов)?\b|в\s+процессе|в\s+работе|на\s+рассмотрении|напомн|поторопи|позов|позвони|звони)",
    re.IGNORECASE,
)


_PROCESS_Q_RE = re.compile(
    r"(процесс|процедур|как\s+(будет\s+)?(проход|пройд|ид[её]т|рассматрива)|что\s+(будет\s+)?дальше|путь\s+дела|этап|"
    r"совет\w*\s+(что|просто|только|голосу|исполня)|кто\s+исполня|куда\s+(пойд|уйд)[её]т)",
    re.IGNORECASE,
)


_REMIND_RE = re.compile(r"(напомн|поторопи|позов|позвони|\bзвони|пингани|тегни|дёрни|дерни|подгони)", re.IGNORECASE)
_YES_RE = re.compile(r"^\W*(да|давай|ага|ок|окей|угу|го|конечно|валяй|напомни|звони|пиши)\b", re.IGNORECASE)


def asks_to_remind(content: str, last_reply: str = "") -> bool:
    """Гражданин просит поторопить судей — словами или согласием на предложение старейшины «напомнить?»."""
    t = (content or "").strip()
    return bool(_REMIND_RE.search(t)) or ("напомн" in (last_reply or "").lower() and bool(_YES_RE.search(t)) and len(t) < 40)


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


# --- «Пришли статью целиком»: текст статьи код берёт из закона сам, без модели ---

_FULL_RE = re.compile(r"полност|целиком|дословно|(весь|полный)\s+текст|текст\s+(стать|ст\.)", re.IGNORECASE)
_SEND_VERBS = r"пришли|присылай|скинь|кинь|покажи|процитируй|выложи|дай|напиши|отправь|скопируй|вставь"
_SEND_RE = re.compile(rf"\b({_SEND_VERBS}|можно|давай)\b|текст", re.IGNORECASE)
_SEND_ARTICLE_RE = re.compile(rf"\b({_SEND_VERBS})\s+(е[её]|их|статью|статьи|ст\.|стать\w*)(?!\w)", re.IGNORECASE)
# «статья 16», «ст. 6.6», «статьи 2.11 и 5.3», «Статья №23»
_ARTICLE_LIST_RE = re.compile(r"(?:\bстать\w*|\bст\.)\s*№?\s*(\d{1,3}(?:\.\d+)?(?:\s*(?:,|и|или)\s*№?\s*\d{1,3}(?:\.\d+)?)*)",
                              re.IGNORECASE)
_CASE_RE = re.compile(r"\bдел[оау]?\b|законопроект|обращени|заявк", re.IGNORECASE)
_CASE_REF_RE = re.compile(r"\bдел[оау]?\s*№\s*\d|законопроект", re.IGNORECASE)
_TOPIC_RE = re.compile(r"\b(?:о|об|про)\s+([^\s?!.,]+(?:\s+[^\s?!.,]+){0,2})", re.IGNORECASE)
_TOPIC_STOP = {"полностью", "целиком", "дословно", "пришли", "скинь", "кинь", "покажи", "текст", "статью", "статья",
               "статьи", "закон", "закона", "законе", "мне", "плиз", "пожалуйста", "весь", "всю", "сюда", "есть", "ли",
               "какая", "какие", "такая", "такой", "нибудь", "что", "там", "вообще", "сказано", "написано"}
# «а о кгб есть статья ?», «по какой статье…», «что говорит закон про…» — ответ в законе, справки не нужны
_LAW_Q_RE = re.compile(
    r"\b(есть|существует)\b[^?.!]{0,20}\b(стать|закон)|\b(стать\w*|закон)\b[^?.!]{0,20}\bесть\b|какая\s+стать|"
    r"по\s+какой\s+стать|что\s+(говорит|сказано|написано)[^?.!]{0,20}\b(закон|стать)|\bгде\s+в\s+законе",
    re.IGNORECASE,
)
_PLURAL_RE = re.compile(r"\b(их|все|обе|оба)\b|\bстатьи\b", re.IGNORECASE)


def wants_full_text(content: str) -> bool:
    """«полностью пришли», «скинь ст. 7 целиком», «покажи статью о КГБ». «Полностью согласен со ст. 7» — нет."""
    t = (content or "").strip()
    if _FULL_RE.search(t):
        return bool(_SEND_RE.search(t)) or len(t) <= 25
    return bool(_SEND_ARTICLE_RE.search(t))


def article_refs(text: str) -> list[int]:
    """Номера статей, на которые ссылается текст, по порядку и без повторов (пункт «6.6» → статья 6)."""
    out: list[int] = []
    for m in _ARTICLE_LIST_RE.finditer(text or ""):
        for n in re.findall(r"(\d{1,3})(?:\.\d+)?", m.group(1)):
            if int(n) not in out:
                out.append(int(n))
    return out


def topic_words(content: str) -> list[str]:
    """«пришли статью о КГБ полностью» → ["кгб"]."""
    m = _TOPIC_RE.search(content or "")
    if not m:
        return []
    return [w for w in (x.strip("«»\"'").lower() for x in m.group(1).split()) if w and w not in _TOPIC_STOP]


def asks_about_law(content: str) -> bool:
    """Вопрос о том, что есть в законе (не о деле): ответ в блоке закона, справки по делам не нужны."""
    t = (content or "").strip()
    return len(t) < 120 and bool(_LAW_Q_RE.search(t)) and not _CASE_RE.search(t)


def law_topic_articles(content: str, law_text: str) -> list[Article]:
    """Статьи закона по теме вопроса: по номерам или по словам после «о/об/про» (не больше трёх)."""
    numbers = article_refs(content)
    if numbers:
        return [a for n in numbers[:3] for a in find_articles(law_text, n)][:3]
    words = topic_words(content)
    return find_by_title(law_text, words)[:3] if words else []


def requested_articles(content: str, last_reply: str, law_text: str, last_question: str = "") -> list[Article]:
    """Гражданин просит прислать статью закона целиком: по номеру, по теме («о КГБ») или ту, о которой был
    прошлый разговор («полностью пришли»): номер из прошлого ответа, иначе тема прошлого вопроса.
    Пусто — не такая просьба или статья не найдена (тогда отвечает модель)."""
    t = (content or "").strip()
    if not t or len(t) > 100 or not wants_full_text(t) or _CASE_RE.search(t):
        return []
    if article_refs(t) or topic_words(t):
        return law_topic_articles(t, law_text)
    if _CASE_REF_RE.search(last_reply or ""):
        return []  # прошлый ответ был о деле — «полностью» может значить текст дела, решает модель
    prev = article_refs(last_reply)
    if prev:
        return [a for n in (prev[:3] if _PLURAL_RE.search(t) else prev[:1]) for a in find_articles(law_text, n)]
    if asks_about_law(last_question) or (wants_full_text(last_question) and not _CASE_RE.search(last_question)):
        return law_topic_articles(last_question, law_text)[:1]
    return []
