"""
Инструменты агента: контракт и схема для LLM (OpenAI function calling).
Каждая роль регистрирует свой набор инструментов; агент передаёт их в LLM и выполняет вызовы.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass
class Tool:
    """Один инструмент: имя, описание для LLM, JSON-schema параметров, асинхронный исполнитель."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema: {"type": "object", "properties": {...}, "required": [...]}
    execute: Callable[..., Awaitable[str]]

    def to_openai_function(self) -> dict[str, Any]:
        params = self.parameters
        if "type" not in params:
            params = {"type": "object", "properties": params, "required": list(params.keys())}
        if "required" not in params and "properties" in params:
            params = {**params, "required": list(params.get("properties", {}).keys())}
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": params},
        }


PropertySpec = tuple[str, str] | tuple[str, str, list[str]]


def build_parameters(properties: dict[str, PropertySpec], required: list[str] | None = None) -> dict[str, Any]:
    """
    properties: {"case_id": ("integer", "Номер дела"), "vote": ("string", "Голос", ["yes", "no"])}
    -> JSON Schema object. Третий элемент кортежа (необязательный) — допустимые значения (enum).
    """
    props: dict[str, Any] = {}
    for name, spec in properties.items():
        prop: dict[str, Any] = {"type": spec[0], "description": spec[1]}
        if len(spec) > 2 and spec[2]:
            prop["enum"] = list(spec[2])  # type: ignore[misc]
        props[name] = prop
    return {"type": "object", "properties": props, "required": required if required is not None else list(props.keys())}
