"""
Единая загрузка конфигурации: .env (секреты) + YAML (структура).
Роли, каналы, ID, сроки — в YAML; токены и API-ключи — в .env.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# Загружаем .env из корня проекта; override=True — значения из .env имеют приоритет над переменными окружения
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(_PROJECT_ROOT / ".env", override=True)

DEFAULT_MODEL = "gpt-4o-mini"


def _env(key: str, default: str | None = None) -> str:
    val = os.getenv(key, default)
    if val is None or val == "":
        raise RuntimeError(f"Не задана переменная окружения: {key}")
    return val


def _env_optional(key: str, default: str | None = None) -> str | None:
    return os.getenv(key, default) or default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def base_role_key(role_key: str) -> str:
    """council_2 -> council, judge_2 -> judge, elder -> elder."""
    return re.sub(r"_\d+$", "", role_key or "")


@dataclass(frozen=True)
class CourtSettings:
    """Правила суда. Источник: конституция сервера (двое судей, срок рассмотрения)."""
    judges_required: int = 2
    deadline_hours: float = 16.0
    reminder_interval_minutes: int = 120
    # Что делать, когда суд одобрил дело: send_to_council — передать в совет на исполнение; none — только опубликовать
    on_approved: str = "send_to_council"
    # Что делать, когда судьи разошлись: ask_elder — старейшина решает (LLM); send_to_council — сразу в совет
    on_split: str = "ask_elder"
    ai_vote_delay_seconds: int = 5
    # Срок истёк, а голосов не хватает: недостающий голос подаёт старейшина; если он не ответил — повторный запрос через N мин
    elder_vote_retry_minutes: int = 10

    @property
    def deadline_minutes(self) -> int:
        return max(1, round(self.deadline_hours * 60))


@dataclass(frozen=True)
class LawMapSettings:
    enabled: bool = True
    model: str = "gpt-4o"
    path: str = "data/law_map.md"
    retry_minutes: int = 30


@dataclass(frozen=True)
class LlmSettings:
    model: str = DEFAULT_MODEL
    law_max_chars: int = 24000
    law_cache_minutes: int = 10
    law_messages_per_channel: int = 300


# Права Discord, которые совет не может выдавать создаваемым ролям (защита от захвата сервера через законопроект)
DEFAULT_FORBIDDEN_ROLE_PERMISSIONS = ("administrator", "manage_guild", "manage_roles", "manage_webhooks")


@dataclass(frozen=True)
class CouncilSettings:
    max_destructive_actions: int = 5
    forbidden_role_permissions: tuple[str, ...] = DEFAULT_FORBIDDEN_ROLE_PERMISSIONS
    # Каналы и роли из конфига (закон, inbox-каналы, гос-роли) нельзя удалять/менять
    protect_config_channels: bool = True
    protect_config_roles: bool = True
    extra_protected_channel_ids: tuple[int, ...] = field(default_factory=tuple)
    extra_protected_role_ids: tuple[int, ...] = field(default_factory=tuple)
    # Срок голосования совета; после него недостающие голоса подаёт старейшина (если исход ещё не ясен)
    vote_deadline_minutes: int = 60
    # Сколько шагов поиска (участники, роли, каналы) у исполнителя перед планом
    planner_max_rounds: int = 6


@dataclass(frozen=True)
class AppealSettings:
    # Сколько часов после решения суда можно подать апелляцию по процедуре
    window_hours: int = 72


@dataclass(frozen=True)
class PrecedentSettings:
    enabled: bool = True
    # Публиковать прецедент и по отклонённым делам (иначе — только по одобренным)
    include_rejected: bool = True
    channel_key: str = "law_judicial_precedents"
    # Оформлять статью моделью ИИ-судьи (название, положения); false или судья не запущен — шаблон
    use_llm: bool = True


class Config:
    """Единый объект конфигурации для всех ботов и оркестратора."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self._raw = raw or {}

    # --- Секреты из .env ---
    @property
    def database_url(self) -> str:
        url = _env_optional("DATABASE_URL")
        if url:
            return url
        path = (_PROJECT_ROOT / "data" / "basuni.db").resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite+aiosqlite:///{path.as_posix()}"

    def token_for_role(self, role_key: str) -> str:
        """Токен Discord бота для роли: DISCORD_TOKEN_<ROLE_KEY>."""
        return _env(f"DISCORD_TOKEN_{role_key.upper()}")

    @property
    def openai_api_key(self) -> str | None:
        return _env_optional("OPENAI_API_KEY")

    @property
    def openai_base_url(self) -> str | None:
        """Базовый URL API (OpenRouter, локальная модель и т.д.)."""
        return _env_optional("OPENAI_BASE_URL") or self._raw.get("openai_base_url") or (self._raw.get("llm") or {}).get("base_url")

    # --- LLM ---
    def llm_settings(self) -> LlmSettings:
        llm = self._raw.get("llm") or {}
        return LlmSettings(
            model=str(llm.get("model") or self._raw.get("openai_model") or DEFAULT_MODEL),
            law_max_chars=_as_int(llm.get("law_max_chars"), LlmSettings.law_max_chars),
            law_cache_minutes=_as_int(llm.get("law_cache_minutes"), LlmSettings.law_cache_minutes),
            law_messages_per_channel=_as_int(llm.get("law_messages_per_channel"), LlmSettings.law_messages_per_channel),
        )

    @property
    def openai_model(self) -> str:
        """Модель по умолчанию: OPENAI_MODEL из .env, иначе llm.model / openai_model из YAML."""
        return _env_optional("OPENAI_MODEL") or self.llm_settings().model

    def model_for_role(self, role_key: str) -> str:
        """Модель для конкретной роли: roles.<role>.model (или базовой роли) > OPENAI_MODEL > llm.model."""
        model = self.role_config(role_key).get("model")
        return str(model) if model else self.openai_model

    def law_map_settings(self) -> LawMapSettings:
        raw = self._raw.get("law_map") or {}
        return LawMapSettings(
            enabled=bool(raw.get("enabled", LawMapSettings.enabled)),
            model=str(raw.get("model") or LawMapSettings.model),
            path=str(raw.get("path") or LawMapSettings.path),
            retry_minutes=_as_int(raw.get("retry_minutes"), LawMapSettings.retry_minutes),
        )

    def temperature_for_role(self, role_key: str) -> float | None:
        """roles.<role>.temperature (или базовой роли). None — не передавать (модели gpt-5+ принимают только значение по умолчанию)."""
        value = self.role_config(role_key).get("temperature")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    # --- Структура из YAML ---
    @property
    def guild_id(self) -> int:
        return _as_int(self._raw.get("guild_id"), 0)

    def channels(self) -> dict[str, int]:
        """Каналы по ключам (elder_inbox, court_inbox, ...). ID в int, нулевые пропускаются."""
        ch = self._raw.get("channels") or {}
        out: dict[str, int] = {}
        for k, v in ch.items():
            cid = _as_int(v, 0)
            if cid:
                out[k] = cid
        return out

    def role_ids(self) -> dict[str, int]:
        """ID ролей Discord: pmj, vnj, elder, council, prosecutor, kpp, judge, ..."""
        r = self._raw.get("role_ids") or {}
        return {k: _as_int(v, 0) for k, v in r.items()}

    def role_config(self, role_key: str) -> dict[str, Any]:
        """Конфиг роли; для judge_2/council_3 без своего блока — блок базовой роли (judge/council)."""
        roles = self._raw.get("roles") or {}
        cfg = roles.get(role_key)
        if cfg is None:
            cfg = roles.get(base_role_key(role_key))
        return cfg if isinstance(cfg, dict) else {}

    def channel_for_role(self, role_key: str, purpose: str) -> int | None:
        """
        ID канала для роли и назначения.
        purpose: inbox, decisions, outbox, notify_court, notify_council, referrals, deliberations,
                 court_decisions, execution_blog. В YAML: roles.<role>.<purpose>_channel_key.
        """
        rcfg = self.role_config(role_key)
        base = base_role_key(role_key)
        key_map = {
            "inbox": rcfg.get("inbox_channel_key") or f"{base}_inbox",
            "decisions": rcfg.get("decisions_channel_key") or f"{base}_decisions",
            "outbox": rcfg.get("outbox_channel_key") or rcfg.get("inbox_channel_key") or f"{base}_inbox",
            "notify_court": rcfg.get("notify_court_channel_key") or "court_inbox",
            "notify_council": rcfg.get("notify_council_channel_key") or "council_inbox",
            "referrals": rcfg.get("referrals_channel_key") or "referrals",
            "deliberations": rcfg.get("deliberations_channel_key") or "council_deliberations",
            "court_decisions": rcfg.get("court_decisions_channel_key") or "court_decisions",
            "execution_blog": rcfg.get("execution_blog_channel_key") or "council_execution_blog",
        }
        channel_key = key_map.get(purpose) or purpose
        return self.channels().get(channel_key) if isinstance(channel_key, str) else None

    def watch_channel_ids(self, role_key: str) -> list[int]:
        """ID каналов, которые роль отслеживает (roles.<role>.watch_channel_keys)."""
        keys = self.role_config(role_key).get("watch_channel_keys") or []
        ch = self.channels()
        return [ch[k] for k in keys if isinstance(k, str) and ch.get(k)]

    def channel_ids_for_keys(self, keys: list[str] | tuple[str, ...]) -> list[int]:
        ch = self.channels()
        return [ch[k] for k in keys if isinstance(k, str) and ch.get(k)]

    @property
    def reference_category_name(self) -> str:
        """Название категории Discord с законом и прецедентами."""
        return self._raw.get("reference_category_name") or "право"

    def law_channel_ids(self) -> list[int]:
        """ID приоритетных каналов закона: [база (гос-образующие прецеденты), судебные прецеденты]."""
        law = self._raw.get("law_channels") or {}
        ch = self.channels()
        out: list[int] = []
        for key in ("base_precedents_key", "judicial_precedents_key"):
            k = law.get(key)
            if k and ch.get(k):
                out.append(int(ch[k]))
        return out

    @property
    def enabled_roles(self) -> list[str]:
        """Список ролей, которые оркестратор должен запустить."""
        return list(self._raw.get("enabled_roles") or ["elder"])

    # --- Суд ---
    def court_settings(self) -> CourtSettings:
        court = self._raw.get("court") or {}
        elder = (self._raw.get("roles") or {}).get("elder") or {}
        # Совместимость: раньше срок задавался в roles.elder.court_deadline_hours
        deadline = court.get("deadline_hours", elder.get("court_deadline_hours", CourtSettings.deadline_hours))
        deadline_hours = _as_float(deadline, CourtSettings.deadline_hours)
        if deadline_hours <= 0:
            deadline_hours = CourtSettings.deadline_hours
        return CourtSettings(
            judges_required=max(1, _as_int(court.get("judges_required"), CourtSettings.judges_required)),
            deadline_hours=deadline_hours,
            reminder_interval_minutes=max(1, _as_int(court.get("reminder_interval_minutes"), CourtSettings.reminder_interval_minutes)),
            on_approved=str(court.get("on_approved") or CourtSettings.on_approved),
            on_split=str(court.get("on_split") or CourtSettings.on_split),
            ai_vote_delay_seconds=max(0, _as_int(court.get("ai_vote_delay_seconds"), CourtSettings.ai_vote_delay_seconds)),
            elder_vote_retry_minutes=max(1, _as_int(court.get("elder_vote_retry_minutes"), CourtSettings.elder_vote_retry_minutes)),
        )

    # --- Совет ---
    def council_settings(self) -> CouncilSettings:
        c = self._raw.get("council") or {}
        perms = c.get("forbidden_role_permissions")
        return CouncilSettings(
            max_destructive_actions=max(0, _as_int(c.get("max_destructive_actions"), CouncilSettings.max_destructive_actions)),
            forbidden_role_permissions=tuple(perms) if isinstance(perms, list) else DEFAULT_FORBIDDEN_ROLE_PERMISSIONS,
            protect_config_channels=bool(c.get("protect_config_channels", True)),
            protect_config_roles=bool(c.get("protect_config_roles", True)),
            extra_protected_channel_ids=tuple(_as_int(x, 0) for x in (c.get("protected_channel_ids") or []) if _as_int(x, 0)),
            extra_protected_role_ids=tuple(_as_int(x, 0) for x in (c.get("protected_role_ids") or []) if _as_int(x, 0)),
            vote_deadline_minutes=max(1, _as_int(c.get("vote_deadline_minutes"), CouncilSettings.vote_deadline_minutes)),
            planner_max_rounds=max(1, _as_int(c.get("planner_max_rounds"), CouncilSettings.planner_max_rounds)),
        )

    # --- Апелляции, прецеденты, канцелярия ---
    def appeal_settings(self) -> AppealSettings:
        a = self._raw.get("appeals") or {}
        return AppealSettings(window_hours=max(1, _as_int(a.get("window_hours"), AppealSettings.window_hours)))

    def precedent_settings(self) -> PrecedentSettings:
        p = self._raw.get("precedents") or {}
        return PrecedentSettings(
            enabled=bool(p.get("enabled", True)),
            include_rejected=bool(p.get("include_rejected", True)),
            channel_key=str(p.get("channel_key") or PrecedentSettings.channel_key),
            use_llm=bool(p.get("use_llm", True)),
        )

    @property
    def office_check_interval_minutes(self) -> int:
        """Как часто канцелярия проверяет сроки, напоминания и незавершённые дела."""
        office = self._raw.get("office") or {}
        elder = (self._raw.get("roles") or {}).get("elder") or {}
        return max(1, _as_int(office.get("check_interval_minutes", elder.get("deadline_check_interval_minutes")), 2))

    def get(self, key: str, default: Any = None) -> Any:
        return self._raw.get(key, default)


def load_config(config_path: Path | None = None) -> Config:
    """Загружает YAML и возвращает Config. Путь по умолчанию: config/default.yaml."""
    path = config_path or (_PROJECT_ROOT / "config" / "default.yaml")
    raw: dict[str, Any] = {}
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    return Config(raw)
