"""
Карта закона: связи статей, процедуры, коллизии.

Текст закона боты видят целиком, но слабая модель плохо связывает статьи между собой
(например, что ст. 7.5 даёт ПМЖ право обращаться в суд, а ст. 2.14 запрещает это судьям).
Поэтому на каждую версию закона более сильная модель один раз составляет карту.
Карта сохраняется в файл (её можно прочитать) и прикладывается к тексту закона для всех ботов.

- Версия закона — хэш его текста. Закон изменился — карта пересобирается в фоне.
- Пока новая карта не готова, боты получают предыдущую с пометкой «по прошлой версии», а если её нет — закон без карты.
- Ошибка генерации не ломает ответы: карта просто не прикладывается, повтор через retry_minutes.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("basuni.law_map")

ROOT = Path(__file__).resolve().parents[2]
PROMPT_PATH = ROOT / "prompts" / "law_map.md"
_HASH_RE = re.compile(r"<!--\s*law-hash:\s*([0-9a-f]+)\s*-->")

MAP_HEADER = ("[ КАРТА ЗАКОНА ]\n"
              "Связи статей, процедуры и коллизии. Составлена моделью по тексту закона выше. "
              "Используй её, чтобы видеть, как статьи связаны, но последнее слово — за текстом закона.\n\n")
STALE_NOTE = ("(Карта составлена по предыдущей версии закона: новые статьи и прецеденты в ней могут не учитываться. "
              "При расхождении верь тексту закона.)\n\n")

Generator = Callable[[str, Any], Awaitable[str]]


def law_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


async def generate_with_model(law_text: str, config: Any) -> str:
    """Составить карту моделью law_map.model (по умолчанию gpt-4o)."""
    from src.core.agent import Agent

    settings = config.law_map_settings()
    agent = Agent(PROMPT_PATH.read_text(encoding="utf-8"), [], api_key=config.openai_api_key, model=settings.model,
                  base_url=config.openai_base_url, context_blocks=[law_text], cache_key="basuni-law-map", name="law-map")
    result = await agent.run([{"role": "user", "content": "Составь карту закона по инструкции."}])
    text = (result.reply or "").strip()
    if not result.ok or len(text) < 300:
        raise RuntimeError(f"карта не составлена (ok={result.ok}, {len(text)} символов)")
    return text


class LawMap:
    def __init__(self, generator: Generator | None = None) -> None:
        self._generator = generator or generate_with_model
        self._maps: dict[str, str] = {}          # хэш закона → карта
        self._latest: tuple[str, str] | None = None  # (хэш, карта) последней готовой — для пометки «по прошлой версии»
        self._tasks: dict[str, asyncio.Task] = {}
        self._failed_at: dict[str, float] = {}
        self._loaded_file = False

    def _path(self, config: Any) -> Path:
        p = Path(config.law_map_settings().path)
        return p if p.is_absolute() else ROOT / p

    def _load_file(self, config: Any) -> None:
        if self._loaded_file:
            return
        self._loaded_file = True
        path = self._path(config)
        if not path.exists():
            return
        raw = path.read_text(encoding="utf-8")
        m = _HASH_RE.search(raw)
        body = "\n".join(line for line in raw.splitlines() if not line.strip().startswith("<!--")).strip()
        if m and body:
            self._maps[m.group(1)] = body
            self._latest = (m.group(1), body)

    def _save_file(self, config: Any, h: str, body: str) -> None:
        path = self._path(config)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            path.write_text(f"<!-- law-hash: {h} -->\n<!-- составлена: {stamp}, модель: {config.law_map_settings().model} -->\n\n"
                            f"{body}\n", encoding="utf-8")
        except OSError as e:
            logger.warning("Не удалось сохранить карту закона в %s: %s", path, e)

    async def _build(self, law_text: str, h: str, config: Any) -> None:
        started = time.monotonic()
        try:
            body = await self._generator(law_text, config)
        except Exception as e:
            self._failed_at[h] = time.monotonic()
            logger.warning("Карта закона не составлена: %s", e)
            return
        finally:
            self._tasks.pop(h, None)
        self._maps[h] = body
        self._latest = (h, body)
        self._save_file(config, h, body)
        logger.info("Карта закона составлена: %d символов за %.0f с (%s)", len(body), time.monotonic() - started,
                    config.law_map_settings().model)

    def _schedule(self, law_text: str, h: str, config: Any) -> None:
        if h in self._tasks:
            return
        failed = self._failed_at.get(h)
        if failed is not None and time.monotonic() - failed < config.law_map_settings().retry_minutes * 60:
            return
        try:
            self._tasks[h] = asyncio.get_running_loop().create_task(self._build(law_text, h, config))
        except RuntimeError:  # нет цикла событий (синхронный вызов) — соберём в следующий раз
            pass

    def attach(self, law_text: str, config: Any) -> str:
        """Текст закона + карта (готовая для этой версии или прошлая с пометкой). Нет карты — запустить сборку в фоне."""
        settings = config.law_map_settings()
        if not settings.enabled:
            return law_text
        self._load_file(config)
        h = law_hash(law_text)
        body = self._maps.get(h)
        if body:
            return f"{law_text}\n\n{MAP_HEADER}{body}"
        self._schedule(law_text, h, config)
        if self._latest:
            return f"{law_text}\n\n{MAP_HEADER}{STALE_NOTE}{self._latest[1]}"
        return law_text

    async def wait(self) -> None:
        """Дождаться фоновых сборок (для тестов и скриптов)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)


law_map = LawMap()
