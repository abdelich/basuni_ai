"""Карта закона: сборка в фоне, кэш по версии закона, файл переживает перезапуск, ошибки не ломают ответы."""
import asyncio

from src.core.law_map import MAP_HEADER, STALE_NOTE, LawMap, law_hash
from tests.fakes import make_config

LAW_V1 = "Статья 2. Суд\n14) Суд работает только по запросу граждан с ПМЖ, которые не являются судьями."
LAW_V2 = LAW_V1 + "\nСтатья 19. Решения суда становятся прецедентами автоматически."


def config(tmp_path, **extra):
    return make_config(law_map={"enabled": True, "model": "map-model", "path": str(tmp_path / "law_map.md"), **extra})


def fake_generator(calls):
    async def gen(law_text, cfg):
        calls.append(law_text)
        return f"## Связи\n- карта для версии {law_hash(law_text)}: ст. 7.5 ограничена ст. 2.14 для судей." + " ." * 200
    return gen


def test_builds_in_background_then_attaches_and_saves(tmp_path):
    async def body():
        calls = []
        lm, cfg = LawMap(fake_generator(calls)), config(tmp_path)
        assert lm.attach(LAW_V1, cfg) == LAW_V1  # карты ещё нет — закон как есть, сборка в фоне
        assert lm.attach(LAW_V1, cfg) == LAW_V1  # повторный вызов не запускает вторую сборку
        await lm.wait()
        assert len(calls) == 1

        text = lm.attach(LAW_V1, cfg)
        assert text.startswith(LAW_V1) and MAP_HEADER in text and law_hash(LAW_V1) in text
        saved = (tmp_path / "law_map.md").read_text(encoding="utf-8")
        assert f"law-hash: {law_hash(LAW_V1)}" in saved and "map-model" in saved
    asyncio.run(body())


def test_changed_law_uses_stale_map_until_rebuilt(tmp_path):
    async def body():
        calls = []
        lm, cfg = LawMap(fake_generator(calls)), config(tmp_path)
        lm.attach(LAW_V1, cfg)
        await lm.wait()

        stale = lm.attach(LAW_V2, cfg)
        assert STALE_NOTE in stale and law_hash(LAW_V1) in stale
        await lm.wait()
        fresh = lm.attach(LAW_V2, cfg)
        assert STALE_NOTE not in fresh and law_hash(LAW_V2) in fresh
        assert len(calls) == 2
    asyncio.run(body())


def test_map_survives_restart(tmp_path):
    async def body():
        first = LawMap(fake_generator([]))
        first.attach(LAW_V1, config(tmp_path))
        await first.wait()

        calls = []
        restarted = LawMap(fake_generator(calls))
        text = restarted.attach(LAW_V1, config(tmp_path))
        assert MAP_HEADER in text and STALE_NOTE not in text
        await restarted.wait()
        assert calls == []  # из файла, без нового запроса к модели
    asyncio.run(body())


def test_failure_does_not_break_and_waits_before_retry(tmp_path):
    async def body():
        calls = []

        async def broken(law_text, cfg):
            calls.append(1)
            raise RuntimeError("429")
        lm, cfg = LawMap(broken), config(tmp_path, retry_minutes=30)
        assert lm.attach(LAW_V1, cfg) == LAW_V1
        await lm.wait()
        assert lm.attach(LAW_V1, cfg) == LAW_V1
        await lm.wait()
        assert calls == [1]  # повтор не раньше retry_minutes
    asyncio.run(body())


def test_disabled_returns_law_unchanged(tmp_path):
    calls = []
    lm = LawMap(fake_generator(calls))
    assert lm.attach(LAW_V1, make_config(law_map={"enabled": False, "path": str(tmp_path / "m.md")})) == LAW_V1
    assert calls == []
