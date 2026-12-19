"""
Оркестратор: загрузка конфига, инициализация БД, запуск всех включённых ролей в одном event loop.
Боты общаются через общую шину событий (src/core/runtime.py) и общую БД; процессы органов власти
(суд, совет, апелляции, прецеденты, сроки) ведёт общая канцелярия (src/office).
"""
from __future__ import annotations

import asyncio
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src.core.config import load_config
from src.core.agent import check_model_access
from src.core.db import async_init_db, get_db, init_db
from src.office import Office
from src.roles import ROLE_REGISTRY, load_all_roles
from src.roles.base import RoleBot, RoleDeps

logger = logging.getLogger("basuni.orchestrator")


def _mask(key: str | None) -> str:
    if not key or not key.strip():
        return "(не задан)"
    k = key.strip()
    return f"{k[:4]}… ({len(k)} симв.)" if len(k) <= 12 else f"{k[:7]}…{k[-4:]}"


def run(config_path: Path | None = None) -> None:
    """Синхронная точка входа."""
    fmt = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
    logging.basicConfig(level=logging.INFO, format=fmt)
    # Тот же лог — в файл data/logs/basuni.log (5 файлов по 5 МБ), чтобы разбирать, что делали боты
    log_dir = Path("data") / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(log_dir / "basuni.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(fmt))
    logging.getLogger().addHandler(file_handler)
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_config(config_path)
    logger.info("OpenAI API key: %s; модель по умолчанию: %s", _mask(config.openai_api_key), config.openai_model)
    init_db(config.database_url)
    load_all_roles()
    try:
        asyncio.run(_run_bots(config))
    except KeyboardInterrupt:
        logger.info("Остановлено.")


async def _start_bot(role_key: str, bot: RoleBot, token: str) -> None:
    try:
        await bot.start(token)
    except Exception:
        logger.exception("Бот %s остановился с ошибкой (проверь токен DISCORD_TOKEN_%s и интенты)", role_key, role_key.upper())
    finally:
        if not bot.is_closed():
            await bot.close()


async def _run_bots(config) -> None:
    await async_init_db()
    problem = await check_model_access(config.openai_api_key, config.openai_model, config.openai_base_url)
    if problem:
        logger.error("ПРОВЕРКА МОДЕЛИ: %s Боты запустятся, но отвечать не смогут.", problem)
    else:
        logger.info("Проверка модели: %s отвечает.", config.openai_model)
    prompts_dir = Path(__file__).resolve().parents[2] / "prompts"
    office = Office(config)
    deps = RoleDeps(config=config, db_session_factory=get_db, prompts_dir=prompts_dir, openai_api_key=config.openai_api_key,
                    office=office)

    tasks = []
    for role_key in config.enabled_roles:
        descriptor = ROLE_REGISTRY.get(role_key)
        if not descriptor:
            logger.warning("Роль %s не реализована (есть: %s) — пропуск.", role_key, ", ".join(sorted(ROLE_REGISTRY)))
            continue
        try:
            token = config.token_for_role(role_key)
        except RuntimeError as e:
            logger.error("Роль %s: %s", role_key, e)
            continue
        logger.info("Запуск бота: %s (модель %s)", role_key, config.model_for_role(role_key))
        tasks.append(_start_bot(role_key, descriptor.create_bot(deps), token))

    if not tasks:
        logger.error("Нет ботов для запуска. Проверьте enabled_roles и токены в .env")
        return
    if "elder" not in config.enabled_roles:
        logger.warning("Старейшина не включён: дела не будут подаваться в суд, а голоса за отсутствующих — подаваться.")
    await asyncio.gather(office.run(), *tasks)
