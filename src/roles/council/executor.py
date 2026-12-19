"""
Исполнение решения совета: план → проверка защитой → действия → отчёт.

1. Планировщик (агент) смотрит справку (роли, каналы, участники) и сдаёт план инструментом
   submit_execution_plan: [{action, args, reason}] из каталога actions.py.
2. План проверяется кодом: известные действия, обязательные аргументы, ссылки на объекты, защита
   (guard.check_plan). Ошибки возвращаются планировщику один раз на исправление.
3. План публикуется в канале обсуждений; действия выполняются по порядку, каждое ещё раз через защиту.
4. Отчёт (что сделано / заблокировано / не удалось) — в блог исполнения; итог дела — через канцелярию.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.core.discord_guild import get_guild_roles_and_members_json
from src.core.messaging import send_long
from src.core.tools import Tool, build_parameters
from src.roles.council.actions import ACTIONS, ActionEnv, ActionFailed, catalog_text, describe, find_object, lookup_json, resolve_refs, run_action
from src.roles.council.guard import ExecutionGuard
from src.services import precedents as precedent_svc

if TYPE_CHECKING:
    from src.roles.council.bot import CouncilBot

logger = logging.getLogger("basuni.council.executor")

MAX_STEPS = 25
CREATES = {"create_role": "role", "create_text_channel": "channel", "create_voice_channel": "channel", "create_category": "channel"}
REF_KEYS = {"member_id": "member", "user_id": "member", "role_id": "role", "channel_id": "channel",
            "category_id": "channel", "voice_channel_id": "channel"}


@dataclass
class Step:
    action: str
    args: dict[str, Any]
    reason: str = ""
    blocked: str | None = None
    result: str | None = None
    ok: bool | None = None


@dataclass
class Plan:
    summary: str
    steps: list[Step] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {"summary": self.summary,
                "actions": [{"action": s.action, "args": s.args, "reason": s.reason, "blocked": s.blocked,
                             "ok": s.ok, "result": s.result} for s in self.steps]}


def parse_plan(summary: str, actions: Any) -> Plan:
    steps = []
    for item in actions or []:
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except ValueError:
                item = {"action": item}
        if not isinstance(item, dict):
            continue
        args = item.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        steps.append(Step(str(item.get("action") or "").strip(), dict(args), str(item.get("reason") or "")))
    # Сначала снять роли, потом выдать (порядок остальных шагов сохраняется)
    steps.sort(key=lambda s: 0 if s.action in ("remove_role_from_member", "remove_all_roles") else 1)
    return Plan((summary or "").strip(), steps)


def validate_plan(plan: Plan, guild: Any, law_article: int | None = None) -> list[str]:
    """Ошибки плана, которые планировщик должен исправить (пустой список — план корректен).
    law_article — номер статьи закона, которую по этому делу уже опубликовал суд (тогда публиковать нельзя)."""
    errors: list[str] = []
    if len(plan.steps) > MAX_STEPS:
        errors.append(f"слишком много шагов ({len(plan.steps)} > {MAX_STEPS})")
    publishes = sum(1 for s in plan.steps if s.action == "publish_law_article")
    if publishes and law_article:
        errors.append(f"статья закона по этому делу уже опубликована судом (Статья №{law_article}) — убери publish_law_article")
    elif publishes > 1:
        errors.append("publish_law_article — не больше одного раза")
    created: dict[str, set[str]] = {"role": set(), "channel": set()}
    for i, step in enumerate(plan.steps, 1):
        spec = ACTIONS.get(step.action)
        if spec is None:
            errors.append(f"шаг {i}: неизвестное действие «{step.action}»")
            continue
        missing = [k for k in spec.required if step.args.get(k) in (None, "")]
        if missing:
            errors.append(f"шаг {i} ({step.action}): нет аргументов {', '.join(missing)}")
        for key, kind in REF_KEYS.items():
            value = step.args.get(key)
            if value in (None, "", 0, "0") or (key == "voice_channel_id" and str(value) == "0"):
                continue
            if find_object(guild, kind, value) is None and str(value).strip().lower() not in created.get(kind, set()):
                if not (kind == "member" and str(value).strip().isdigit()):  # участник может быть не в кэше — проверим при выполнении
                    errors.append(f"шаг {i} ({step.action}): {key}={value!r} не найден на сервере и не создаётся раньше в плане")
        if step.action in CREATES and step.args.get("name"):
            created[CREATES[step.action]].add(str(step.args["name"]).strip().lower())
    return errors


def report_text(case_id: int, elder_case_number: int | None, plan: Plan, executor_name: str) -> str:
    head = f"**Исполнение дела совета №{case_id}**" + (f" (дело №{elder_case_number})" if elder_case_number else "")
    lines = [f"{head} — исполняет {executor_name}.", plan.summary or ""]
    for s in plan.steps:
        if s.blocked:
            lines.append(f"⛔ {describe(s.action, s.args)} — заблокировано защитой: {s.blocked}")
        elif s.ok:
            lines.append(f"✅ {s.result}")
        elif s.ok is False:
            lines.append(f"❌ {describe(s.action, s.args)} — не удалось: {s.result}")
    if not plan.steps:
        lines.append("Действий на сервере не требуется.")
    return "\n".join(line for line in lines if line)


class CouncilExecutor:
    def __init__(self, bot: "CouncilBot") -> None:
        self.bot = bot

    def _planner_tools(self, guild: Any, sink: dict[str, Any], law_article: int | None = None) -> list[Tool]:
        bot = self.bot

        async def get_roles_and_members() -> str:
            return get_guild_roles_and_members_json(bot, guild.id)

        async def get_channels_list() -> str:
            return json.dumps([{"id": c.id, "name": c.name, "type": str(c.type), "category": c.category.name if c.category else None}
                               for c in guild.channels], ensure_ascii=False)

        async def lookup(query: str) -> str:
            return lookup_json(guild, query)

        async def submit_execution_plan(summary: str, actions: list[Any] | None = None) -> str:
            plan = parse_plan(summary, actions)
            errors = validate_plan(plan, guild, law_article)
            sink["plan"], sink["errors"] = plan, errors
            if errors:
                return "План не принят:\n" + "\n".join(f"— {e}" for e in errors)
            return "План принят и будет исполнен."

        action_names = list(ACTIONS)
        plan_schema = {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Что будет сделано (1–2 предложения)"},
                "actions": {
                    "type": "array",
                    "description": "Шаги по порядку. Пустой список — действий не требуется.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": action_names},
                            "args": {"type": "object", "description": "Аргументы действия по каталогу"},
                            "reason": {"type": "string", "description": "Какое место решения этот шаг исполняет"},
                        },
                        "required": ["action", "args"],
                    },
                },
            },
            "required": ["summary", "actions"],
        }
        return [
            Tool("get_roles_and_members", "Роли сервера и участники в каждой роли.", build_parameters({}, required=[]), get_roles_and_members),
            Tool("get_channels_list", "Каналы и категории сервера: id, имя, тип, категория.", build_parameters({}, required=[]), get_channels_list),
            Tool("lookup", "Найти участника, роль или канал по ID или имени (роли участника — тоже).",
                 build_parameters({"query": ("string", "ID, ник, имя роли или канала")}), lookup),
            Tool("submit_execution_plan", "Сдать план исполнения (один раз).", plan_schema, submit_execution_plan),
        ]

    async def make_plan(self, guild: Any, case: Any, elder_case: Any) -> tuple[Plan | None, list[str]]:
        bot = self.bot
        system = (bot.load_prompt("council_executor.md") or "Составь план исполнения решения совета.") + \
            "\n\n## Каталог действий\n" + catalog_text()
        sink: dict[str, Any] = {}
        law = await precedent_svc.law_for_case(elder_case.id) if elder_case else None
        law_article = law.number if law else None
        agent = bot.make_agent(system, self._planner_tools(guild, sink, law_article), context_blocks=[],
                               max_tool_rounds=bot.config.council_settings().planner_max_rounds, name=f"{bot.role_key}-planner")
        petitioner = f"Обратившийся (подал запрос, НЕ цель действий): <@{elder_case.author_id}>.\n" if elder_case else ""
        user = (
            f"ИСПОЛНИ РЕШЕНИЕ СОВЕТА — ДЕЛО СОВЕТА №{case.id}.\n{petitioner}"
            f"ТЕКСТ РЕШЕНИЯ:\n\"\"\"\n{(case.content or '')[:5000]}\n\"\"\"\n\n"
            + (f"Статья закона по этому делу УЖЕ опубликована судом (Статья №{law_article}) — publish_law_article не вызывай; "
               "исполни только остальное (например, create_role, если закон создаёт роль).\n\n" if law_article else "")
            + "Уточни факты справочными инструментами и сдай план через submit_execution_plan."
        )
        messages = [{"role": "user", "content": user}]
        await agent.run(messages, finish_tool="submit_execution_plan")
        if sink.get("errors"):
            logger.info("Совет: план по делу №%s отклонён проверкой, повторная попытка: %s", case.id, sink["errors"])
            retry = messages + [{"role": "user", "content": "Предыдущий план не принят:\n" + "\n".join(sink["errors"])
                                 + "\nИсправь и сдай план заново через submit_execution_plan."}]
            sink.clear()
            await agent.run(retry, finish_tool="submit_execution_plan")
        return sink.get("plan"), sink.get("errors") or []

    async def execute(self, case: Any, elder_case: Any) -> tuple[bool, Plan | None, str]:
        """(успех, план, отчёт). Вызывается только после claim_execution."""
        bot = self.bot
        guild = bot.get_guild(case.guild_id)
        if guild is None:
            return False, None, "Сервер недоступен боту-исполнителю."
        plan, errors = await self.make_plan(guild, case, elder_case)
        if plan is None:
            return False, None, "Планировщик не сдал план исполнения."
        if errors:
            return False, plan, "План исполнения не прошёл проверку: " + "; ".join(errors)

        guard = ExecutionGuard(bot, bot.config, guild.id)
        reasons = guard.check_plan([(s.action, resolve_refs(guild, s.args)) for s in plan.steps])
        for step, reason in zip(plan.steps, reasons):
            if reason:
                step.blocked = reason
                guard.block(step.action, step.args, reason)

        await self._post_plan(case, plan)
        env = ActionEnv(client=bot, guild=guild, config=bot.config, office=bot.office)
        for step in plan.steps:
            if step.blocked:
                continue
            args = resolve_refs(guild, step.args)
            reason = guard.check(step.action, args)
            if reason:
                step.blocked = reason
                guard.block(step.action, args, reason)
                continue
            try:
                step.result = await run_action(env, step.action, args)
                step.ok = True
            except ActionFailed as e:
                step.result, step.ok = str(e), False
            except Exception as e:
                logger.exception("Совет: ошибка действия %s", step.action)
                step.result, step.ok = f"ошибка: {e!r}"[:300], False
            guard.record(step.action, bool(step.ok))
            logger.info("Совет: дело №%s — %s → %s", case.id, step.action, step.result)
        failed = [s for s in plan.steps if s.ok is False]
        blocked = [s for s in plan.steps if s.blocked]
        done = [s for s in plan.steps if s.ok]
        ok = not failed and (bool(done) or not plan.steps)
        report = f"выполнено {len(done)}, заблокировано {len(blocked)}, не удалось {len(failed)}"
        return ok, plan, report

    async def _post_plan(self, case: Any, plan: Plan) -> None:
        channel_id = self.bot.config.channel_for_role(self.bot.role_key, "deliberations")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        lines = [f"**План исполнения по делу совета №{case.id}:** {plan.summary or ''}"]
        for i, s in enumerate(plan.steps, 1):
            mark = f" — ⛔ заблокировано: {s.blocked}" if s.blocked else ""
            lines.append(f"{i}. {describe(s.action, s.args)}{(' — ' + s.reason) if s.reason and not mark else ''}{mark}")
        try:
            await send_long(channel, "\n".join(lines))
        except Exception:
            logger.exception("Совет: не удалось опубликовать план")
