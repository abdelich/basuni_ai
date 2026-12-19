import discord  # type: ignore[reportMissingImports]

from src.core.runtime import register_bot, reset_runtime
from src.roles.council.guard import ExecutionGuard
from tests.fakes import CH, GUILD_ID, ROLE, FakeBot, FakeChannel, make_config


def make_guard(**council):
    reset_runtime()
    bot = FakeBot(make_config(council=council) if council else make_config())
    g = bot.guild
    g.add_role(ROLE["council"], "Совет", discord.Permissions(administrator=True))
    g.add_role(500, "Художник")
    # Категория «право» с каналом закона внутри
    category = FakeChannel(900, "📜 право", g)
    bot.channels[900] = category
    bot.channels[CH["law_base_precedents"]].category_id = 900
    bot.channels[777] = FakeChannel(777, "флудилка", g)
    return ExecutionGuard(bot, bot.config, GUILD_ID), bot


def test_protected_channels_and_categories():
    guard, _ = make_guard()
    assert guard.check("delete_channel", {"channel_id": CH["court_inbox"]})
    assert guard.check("purge_channel_messages", {"channel_id": CH["elder_decisions"]})
    assert guard.check("delete_channel", {"channel_id": 900})  # категория закона
    assert guard.check("delete_channel", {"channel_id": 777}) is None


def test_protected_roles_and_everyone():
    guard, _ = make_guard()
    assert guard.check("delete_role", {"role_id": ROLE["judge"]})
    assert guard.check("edit_role", {"role_id": GUILD_ID})  # @everyone
    assert guard.check("delete_role", {"role_id": 500}) is None


def test_dangerous_permissions():
    guard, _ = make_guard()
    admin = discord.Permissions(administrator=True).value
    assert guard.check("create_role", {"name": "x", "permissions_value": admin})
    assert guard.check("create_role", {"name": "x", "permissions_value": 0}) is None
    assert guard.check("add_role_to_member", {"member_id": 5, "role_id": ROLE["council"]})  # роль с админкой
    assert guard.check("add_role_to_member", {"member_id": 5, "role_id": 500}) is None


def test_own_bots_and_owner_untouchable():
    guard, bot = make_guard()
    register_bot("elder", 4242)
    assert guard.check("ban_member", {"member_id": 4242})
    assert guard.check("kick_member", {"member_id": bot.guild.owner_id})
    assert guard.check("timeout_member", {"member_id": 5, "duration_minutes": 5}) is None
    reset_runtime()


def test_check_plan_counts_destructive_and_protects():
    guard, _ = make_guard(max_destructive_actions=2)
    steps = [
        ("ban_member", {"member_id": 11}),
        ("create_role", {"name": "Наблюдатель", "permissions_value": 0}),
        ("ban_member", {"member_id": 12}),
        ("ban_member", {"member_id": 13}),  # третий разрушительный — сверх лимита
        ("delete_channel", {"channel_id": CH["court_inbox"]}),  # служебный канал
        ("add_role_to_member", {"member_id": 5, "role_id": "Ещё не создана"}),  # имя — проверим при выполнении
    ]
    reasons = guard.check_plan(steps)
    assert reasons[0] is None and reasons[1] is None and reasons[2] is None
    assert "лимит" in reasons[3]
    assert "служебный" in reasons[4]
    assert reasons[5] is None
    guard.record("ban_member", True)
    guard.record("ban_member", True)
    assert "лимит" in guard.check("kick_member", {"member_id": 14})
    register_bot("elder", 4242)
    assert guard.check("remove_all_roles", {"member_id": 4242})  # бот государства
    reset_runtime()
