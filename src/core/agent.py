"""
Агент: вызов LLM с инструментами (function calling), выполнение tool_calls, цикл до финального ответа.

Порядок сообщений рассчитан на кэширование промпта у OpenAI: сначала неизменные части
(системный промпт роли, затем закон), потом история и текущее сообщение. Повторяющийся префикс
≥1024 токенов OpenAI кэширует автоматически — такие токены дешевле и обрабатываются быстрее.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Any

from src.core.tools import Tool

logger = logging.getLogger("basuni.agent")

# Резервная модель, если к основной нет доступа (403/404)
FALLBACK_MODEL = "gpt-4o-mini"

Message = dict[str, Any]

_clients: dict[tuple[str, str | None], Any] = {}


class ModelUnavailable(RuntimeError):
    """Модель недоступна. reason: quota — закончился баланс API (повторы бесполезны); busy — лимит запросов или сеть."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


QUOTA_MESSAGE = ("На счёте OpenAI закончились средства (insufficient_quota). Пополните баланс: "
                 "https://platform.openai.com/settings/organization/billing/")


def is_quota_error(error: Any) -> bool:
    """429 из-за пустого баланса (а не из-за частоты запросов) — повторять бесполезно."""
    code = getattr(error, "code", None)
    return code in ("insufficient_quota", "credit_balance_exhausted") or "insufficient_quota" in str(error)


def _get_client(api_key: str, base_url: str | None) -> Any:
    """Один AsyncOpenAI на пару (ключ, base_url) — переиспользуем соединения."""
    key = (api_key, base_url)
    client = _clients.get(key)
    if client is None:
        from openai import AsyncOpenAI
        kwargs: dict[str, Any] = {"api_key": api_key, "max_retries": 0}  # повторы — в Agent._create
        if base_url:
            kwargs["base_url"] = base_url
        client = AsyncOpenAI(**kwargs)
        _clients[key] = client
    return client


def _parse_retry_after(error_text: str) -> float | None:
    m = re.search(r"try again in (\d+(?:\.\d+)?)\s*s", error_text, re.IGNORECASE)
    if m:
        return float(m.group(1)) + 0.5
    m = re.search(r"try again in (\d+)\s*ms", error_text, re.IGNORECASE)
    if m:
        return int(m.group(1)) / 1000.0 + 0.5
    return None


@dataclass
class ToolCallRecord:
    name: str
    args: dict[str, Any]
    result: str


@dataclass
class AgentResult:
    reply: str
    calls: list[ToolCallRecord] = field(default_factory=list)
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    ok: bool = True

    @property
    def tools_called(self) -> list[str]:
        return [c.name for c in self.calls]

    def called(self, name: str) -> bool:
        return any(c.name == name for c in self.calls)


class Agent:
    """Агент с набором инструментов; общается с LLM и выполняет вызовы инструментов."""

    def __init__(
        self,
        system_prompt: str,
        tools: list[Tool],
        api_key: str | None = None,
        model: str = FALLBACK_MODEL,
        max_tool_rounds: int = 6,
        base_url: str | None = None,
        stop_after_tools: set[str] | None = None,
        context_blocks: list[str] | None = None,
        cache_key: str | None = None,
        tool_priority: tuple[str, ...] = (),
        client: Any = None,
        temperature: float | None = None,
        name: str = "agent",
        require_tool: bool = False,
        parallel_tool_calls: bool | None = None,
        force_finish: Callable[[], bool] | None = None,
    ) -> None:
        self.system_prompt = system_prompt
        self.tools = tools
        self.api_key = api_key
        self.model = model
        self.max_tool_rounds = max_tool_rounds
        self.base_url = base_url
        self.stop_after_tools = stop_after_tools or set()
        self.context_blocks = [b for b in (context_blocks or []) if b]
        self.cache_key = cache_key
        self.tool_priority = tool_priority
        self.temperature = temperature
        self.name = name
        # require_tool: каждый раунд модель обязана вызвать инструмент (ответ — через finish_tool, без лишнего раунда)
        self.require_tool = require_tool
        # parallel_tool_calls=False: по одному инструменту за раунд — ответ пишется уже после результата действия
        self.parallel_tool_calls = parallel_tool_calls
        # force_finish() → True: следующим раундом модель обязана вызвать finish_tool (например, исчерпан лимит справок)
        self.force_finish = force_finish
        self._client = client
        self._tool_by_name = {t.name: t for t in tools}

    # --- API ---
    def _client_or_create(self) -> Any:
        if self._client is None:
            if not self.api_key:
                raise RuntimeError("OPENAI_API_KEY не задан")
            self._client = _get_client(self.api_key, self.base_url)
        return self._client

    async def _create(self, kwargs: dict[str, Any], max_retries: int = 5) -> Any:
        """Вызов API с повторами при 429/сетевых ошибках и переходом на резервную модель при 403/404."""
        try:
            from openai import (APIConnectionError, APITimeoutError, InternalServerError, NotFoundError,
                                PermissionDeniedError, RateLimitError)
        except ImportError:  # тестовые клиенты без пакета openai
            APIConnectionError = APITimeoutError = InternalServerError = NotFoundError = PermissionDeniedError = RateLimitError = ()  # type: ignore
        client = self._client_or_create()
        for attempt in range(max_retries):
            try:
                return await client.chat.completions.create(**kwargs)
            except RateLimitError as e:  # type: ignore[misc]
                if is_quota_error(e):
                    logger.error("[%s] %s", self.name, QUOTA_MESSAGE)
                    raise ModelUnavailable("quota", QUOTA_MESSAGE) from e
                wait = _parse_retry_after(str(e)) or min(2 ** attempt, 30)
                logger.warning("[%s] Rate limit (429), повтор %d/%d через %.1fs", self.name, attempt + 1, max_retries, wait)
                await asyncio.sleep(wait)
            except (APIConnectionError, APITimeoutError, InternalServerError) as e:  # type: ignore[misc]
                wait = min(2 ** attempt, 20)
                logger.warning("[%s] Ошибка сети/сервера API (%s), повтор через %ds", self.name, type(e).__name__, wait)
                await asyncio.sleep(wait)
            except (PermissionDeniedError, NotFoundError) as e:  # type: ignore[misc]
                if kwargs.get("model") != FALLBACK_MODEL:
                    logger.warning("[%s] Нет доступа к модели %s (%s). Переключаюсь на %s", self.name, kwargs.get("model"), e, FALLBACK_MODEL)
                    kwargs = {**kwargs, "model": FALLBACK_MODEL}
                    continue
                raise
        raise ModelUnavailable("busy", "Модель не ответила после повторных попыток (лимит запросов или сеть).")

    def _api_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        for block in self.context_blocks:
            out.append({"role": "system", "content": block})
        for m in messages:
            out.append({"role": m.get("role", "user"), "content": m.get("content") or ""})
        return out

    def _ordered(self, tool_calls: list[Any]) -> list[Any]:
        if not self.tool_priority:
            return list(tool_calls)
        prio = {n: i for i, n in enumerate(self.tool_priority)}
        return sorted(tool_calls, key=lambda tc: prio.get(tc.function.name, len(prio)))

    async def _execute(self, name: str, args_str: str) -> tuple[dict[str, Any], str]:
        try:
            args = json.loads(args_str or "{}")
            if not isinstance(args, dict):
                args = {}
        except json.JSONDecodeError:
            args = {}
        # Модель иногда отдаёт ключи вида "reasoning="
        args = {str(k).rstrip("="): v for k, v in args.items()}
        tool = self._tool_by_name.get(name)
        if not tool:
            return args, f"Неизвестный инструмент: {name}"
        try:
            return args, str(await tool.execute(**args))
        except TypeError as e:
            return args, f"Ошибка: неверные аргументы для {name}: {e}"
        except Exception as e:
            logger.exception("[%s] Ошибка выполнения инструмента %s", self.name, name)
            return args, f"Ошибка: {e!r}"

    async def run(self, messages: list[Message], *, force_tool: str | None = None,
                  finish_tool: str | None = None) -> AgentResult:
        """
        Запуск агента.
        force_tool  — модель обязана вызвать этот инструмент в первом раунде (структурированное решение);
                      после его выполнения агент завершается.
        finish_tool — модель может сначала вызвать справочные инструменты, но в последнем раунде обязана
                      вызвать finish_tool; после его выполнения агент завершается.
        """
        result = AgentResult(reply="")
        if not self.api_key and self._client is None:
            result.reply = "Не настроен API ключ для языковой модели. Ответы недоступны."
            result.ok = False
            return result

        openai_tools = [t.to_openai_function() for t in self.tools]
        api_messages = self._api_messages(messages)

        must_finish = False
        for round_ in range(1, self.max_tool_rounds + 1):
            kwargs: dict[str, Any] = {"model": self.model, "messages": api_messages}
            if openai_tools:
                kwargs["tools"] = openai_tools
                if force_tool and round_ == 1:
                    kwargs["tool_choice"] = {"type": "function", "function": {"name": force_tool}}
                elif finish_tool and (must_finish or round_ == self.max_tool_rounds):
                    kwargs["tool_choice"] = {"type": "function", "function": {"name": finish_tool}}
                else:
                    kwargs["tool_choice"] = "required" if self.require_tool else "auto"
                if self.parallel_tool_calls is not None:
                    kwargs["parallel_tool_calls"] = self.parallel_tool_calls
            if self.temperature is not None:
                kwargs["temperature"] = self.temperature
            if self.cache_key and not self.base_url:
                kwargs["prompt_cache_key"] = self.cache_key

            resp = await self._create(kwargs)
            self._account_usage(result, resp)
            choice = resp.choices[0] if getattr(resp, "choices", None) else None
            if choice is None:
                result.reply = "Нет ответа от модели."
                result.ok = False
                return result
            msg = choice.message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls and finish_tool and round_ < self.max_tool_rounds:
                # Модель ответила текстом, не вызвав финальный инструмент — следующим раундом вызов обязателен
                api_messages.append({"role": "assistant", "content": msg.content or ""})
                api_messages.append({"role": "user", "content": f"Заверши работу вызовом {finish_tool}."})
                must_finish = True
                continue
            if not tool_calls:
                result.reply = (msg.content or "").strip()
                self._log_done(result)
                return result

            api_messages.append({
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
                    for tc in tool_calls
                ],
            })
            names_this_round = []
            for tc in self._ordered(tool_calls):
                name = tc.function.name
                args, output = await self._execute(name, tc.function.arguments)
                result.calls.append(ToolCallRecord(name=name, args=args, result=output))
                names_this_round.append(name)
                api_messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})
            logger.info("[%s] Раунд %d — вызовы: %s", self.name, round_, names_this_round)
            if (force_tool and force_tool in names_this_round) or (finish_tool and finish_tool in names_this_round):
                result.reply = (msg.content or "").strip()
                self._log_done(result)
                return result
            if finish_tool and self.force_finish is not None and self.force_finish():
                must_finish = True
            if self.stop_after_tools & set(names_this_round):
                result.reply = "Исполнение завершено."
                self._log_done(result)
                return result

        logger.warning("[%s] Превышено %d раундов, вызваны: %s", self.name, self.max_tool_rounds, result.tools_called)
        result.reply = result.reply or "Превышено число шагов; ответ не сформирован."
        result.ok = False
        return result

    @staticmethod
    def _account_usage(result: AgentResult, resp: Any) -> None:
        usage = getattr(resp, "usage", None)
        if not usage:
            return
        result.prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
        result.completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
        details = getattr(usage, "prompt_tokens_details", None)
        result.cached_tokens += int(getattr(details, "cached_tokens", 0) or 0) if details else 0

    def _log_done(self, result: AgentResult) -> None:
        logger.info(
            "[%s] Готово (%s): токены вход=%d (из кэша %d), выход=%d; инструменты: %s",
            self.name, self.model, result.prompt_tokens, result.cached_tokens, result.completion_tokens,
            result.tools_called or "—",
        )


async def check_model_access(api_key: str | None, model: str, base_url: str | None = None) -> str | None:
    """Проверка при запуске (один короткий запрос): None — модель доступна, иначе понятная причина."""
    if not api_key:
        return "OPENAI_API_KEY не задан — боты не смогут отвечать."
    try:
        await _get_client(api_key, base_url).chat.completions.create(
            model=model, messages=[{"role": "user", "content": "Ответь: ok"}])  # без max_tokens: новые модели его не принимают
    except Exception as e:
        if is_quota_error(e):
            return QUOTA_MESSAGE
        return f"Модель {model} недоступна: {type(e).__name__}: {str(e)[:200]}"
    return None
