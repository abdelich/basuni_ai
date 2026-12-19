"""Исполнитель совета: разбор и проверка плана, защита, выполнение действий (план подставлен, модель не вызывается)."""
import asyncio

import discord  # type: ignore[reportMissingImports]

from src.core.runtime import reset_runtime
from src.roles.council.actions import ACTIONS, ActionEnv, ActionFailed, catalog_text, resolve_refs, run_action
from src.roles.council.executor import CouncilExecutor, parse_plan, report_text, validate_plan
from tests.fakes import CH, ROLE, FakeBot, make_config, run_db


def make_bot():
    reset_runtime()
    bot = FakeBot(make_config(), "council_3")
    g = bot.guild
    g.add_role(ROLE["council"], "Совет", discord.Permissions(administrator=True))
    g.add_role(500, "Художник")
    g.add_role(501, "Гражданин")
    g.add_member(10, "1mpol", (500, 501))
    g.add_member(11, "поляк", (501,))
    bot.load_prompt = lambda name: ""
    return bot


def test_parse_plan_puts_role_removal_first():
    plan = parse_plan("s", [
        {"action": "add_role_to_member", "args": {"member_id": "10", "role_id": "500"}},
        {"action": "remove_all_roles", "args": {"member_id": "10"}},
        '{"action": "create_role", "args": {"name": "X"}}',
    ])
    assert [s.action for s in plan.steps] == ["remove_all_roles", "add_role_to_member", "create_role"]


def test_validate_plan_errors_and_forward_refs():
    bot = make_bot()
    plan = parse_plan("s", [
        {"action": "create_role", "args": {"name": "Наблюдатель"}},
        {"action": "add_role_to_member", "args": {"member_id": "1mpol", "role_id": "Наблюдатель"}},  # роль создаётся выше
        {"action": "add_role_to_member", "args": {"member_id": "1mpol", "role_id": "Несуществующая"}},
        {"action": "fly_to_moon", "args": {}},
        {"action": "kick_member", "args": {}},
    ])
    errors = validate_plan(plan, bot.guild)
    assert len(errors) == 3
    assert any("Несуществующая" in e for e in errors)
    assert any("fly_to_moon" in e for e in errors)
    assert any("member_id" in e and "kick_member" in e for e in errors)


def test_resolve_refs_by_name():
    bot = make_bot()
    args = resolve_refs(bot.guild, {"member_id": "@1mpol", "role_id": "художник", "content": "x"})
    assert args == {"member_id": 10, "role_id": 500, "content": "x"}


def test_actions_change_roles_and_report_failures():
    bot = make_bot()
    env = ActionEnv(client=bot, guild=bot.guild, config=bot.config)

    async def run():
        out = await run_action(env, "remove_all_roles", {"member_id": 10})
        assert "Художник" in out and bot.guild.get_member(10).roles == []
        await run_action(env, "create_role", {"name": "Наблюдатель"})
        again = await run_action(env, "create_role", {"name": "наблюдатель"})
        assert "уже есть" in again and len(bot.guild.created_roles) == 1
        await run_action(env, "add_role_to_member", resolve_refs(bot.guild, {"member_id": "1mpol", "role_id": "Наблюдатель"}))
        assert [r.name for r in bot.guild.get_member(10).roles] == ["Наблюдатель"]
        try:
            await run_action(env, "add_role_to_member", {"member_id": 999999, "role_id": 500})
        except ActionFailed as e:
            assert "не найден" in str(e)
        else:
            raise AssertionError("ожидалась ошибка")
    asyncio.run(run())


def test_publish_law_article_numbers_by_headers():
    async def run():
        bot = make_bot()
        law = bot.ch("law_judicial_precedents")
        await law.send("**Статья №7. О ролях**\n\n1) ...")
        await law.send("Обсуждение дела №2 — см. ст. 19 и ст. 40")
        env = ActionEnv(client=bot, guild=bot.guild, config=bot.config)
        out = await run_action(env, "publish_law_article", {"title": "О наблюдателях", "text": "1) Роль выдаёт суд."})
        assert "№8" in out
        assert law.sent[-1].content.startswith("**Статья №8. О наблюдателях**")
    run_db(run)


def test_law_already_published_by_court_blocks_duplicate():
    bot = make_bot()
    plan = parse_plan("s", [
        {"action": "publish_law_article", "args": {"title": "X", "text": "1) a"}},
        {"action": "create_role", "args": {"name": "Наблюдатель"}},
    ])
    assert validate_plan(plan, bot.guild) == []
    errors = validate_plan(plan, bot.guild, law_article=23)
    assert len(errors) == 1 and "Статья №23" in errors[0]


def test_execute_blocks_guarded_steps_and_reports():
    bot = make_bot()
    executor = CouncilExecutor(bot)
    plan = parse_plan("Снять роли у 1mpol и удалить канал суда", [
        {"action": "remove_role_from_member", "args": {"member_id": "10", "role_id": "500"}, "reason": "п. 1"},
        {"action": "delete_channel", "args": {"channel_id": str(CH["court_inbox"])}, "reason": "п. 2"},
        {"action": "add_role_to_member", "args": {"member_id": "10", "role_id": str(ROLE["council"])}, "reason": "п. 3"},
    ])

    async def fake_make_plan(guild, case, elder_case):
        return plan, []
    executor.make_plan = fake_make_plan  # type: ignore[method-assign]
    case = type("C", (), {"id": 5, "guild_id": bot.guild.id, "content": "решение"})()

    ok, result_plan, report = asyncio.run(executor.execute(case, None))
    assert ok  # заблокированные шаги не считаются сбоем исполнения разрешённых
    assert [s.ok for s in result_plan.steps] == [True, None, None]
    assert result_plan.steps[1].blocked and result_plan.steps[2].blocked  # служебный канал; роль с админкой
    assert "заблокировано 2" in report
    text = report_text(5, 1, result_plan, "член совета 3")
    assert "⛔" in text and "✅" in text and "(дело №1)" in text
    posted = bot.ch("council_deliberations").sent[-1].content
    assert posted.startswith("**План исполнения по делу совета №5:**")


def test_catalog_lists_all_actions():
    text = catalog_text()
    assert all(f"- {name}(" in text for name in ACTIONS)
