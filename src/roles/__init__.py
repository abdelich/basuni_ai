"""
Реестр ролей. Добавление новой роли:
1. Папка src/roles/<role_key>/ с bot.py (фабрика бота) и __init__.py (register(RoleDescriptor(...))).
2. Импорт модуля в load_all_roles() ниже.
3. Ключ роли в enabled_roles (config/default.yaml) и токен DISCORD_TOKEN_<ROLE_KEY> в .env.
"""
from __future__ import annotations

from .base import RoleBot, RoleDeps, RoleDescriptor, get_registry, register

ROLE_REGISTRY: dict[str, RoleDescriptor] = {}


def get_role(role_key: str) -> RoleDescriptor | None:
    return ROLE_REGISTRY.get(role_key)


def load_all_roles() -> None:
    """Импортирует модули ролей, чтобы они зарегистрировались."""
    from . import council  # noqa: F401  — council_1, council_2, council_3
    from . import elder  # noqa: F401
    from . import judge  # noqa: F401  — judge, judge_2, judge_3
    # Позже: prosecutor, kpp
    ROLE_REGISTRY.update(get_registry())
