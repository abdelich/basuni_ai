"""Сводка сервера (все роли с людьми), «Путь дела» из конфига и расписанный процесс при приёме заявки."""
from datetime import datetime, timezone
from types import SimpleNamespace

from src.core.agent_ctx import AgentContext
from src.core.db import get_db
from src.core.discord_guild import get_server_brief
from src.office.route import next_steps, route_block
from src.roles.elder.tools import make_elder_tools
from tests.fakes import CH, GUILD_ID, make_config, make_office, run_db


def _role(rid, name, members, position, managed=False):
    return SimpleNamespace(id=rid, name=name, members=members, position=position, managed=managed,
                           is_default=lambda: name == "@everyone")


def test_server_brief_lists_every_role_with_members_before_channels():
    people = [SimpleNamespace(id=i, display_name=f"гражданин{i}", bot=False) for i in range(40)]
    bot_member = SimpleNamespace(id=900, display_name="судья робот 1", bot=True)
    roles = [
        _role(0, "@everyone", people, 0),
        _role(201, "пмж", people[:35], 2),           # гос-роль из конфига, много людей
        _role(204, "судья", [people[0], bot_member], 5),
        _role(300, "кгб", [people[1]], 4),           # роли нет в конфиге — всё равно видна
        _role(301, "судья робот 1", [bot_member], 6, managed=True),
    ]
    channel = SimpleNamespace(id=55, name="обращения", category=SimpleNamespace(name="старейшины"), overwrites={})
    guild = SimpleNamespace(roles=roles, members=people, member_count=41, text_channels=[channel])
    brief = get_server_brief(SimpleNamespace(get_guild=lambda gid: guild), GUILD_ID, make_config())

    assert "@everyone" not in brief
    assert "«кгб» (300) — 1: гражданин1 (1)" in brief
    assert "«судья» (204) [гос-роль: Судьи] — 2: гражданин0 (0), судья робот 1 (900) [бот]" in brief
    assert "Роли сервера: 3," in brief  # служебные роли ботов не считаются
    assert "Служебные роли ботов (интеграции, людям не выдаются): «судья робот 1»" in brief
    assert "«пмж» (201) [гос-роль: ПМЖ] — 35:" in brief and "и ещё 5" in brief
    assert brief.index("«судья»") < brief.index("«кгб»") < brief.index("«пмж»") < brief.index("Служебные роли ботов")
    assert brief.index("Служебные роли ботов") < brief.index("#обращения — 55 — старейшины")
    assert "Всего участников: 41" in brief


def test_route_block_follows_config():
    block = route_block(make_config())
    assert "Нужно голосов: 2" in block and "16 ч" in block and "72 ч" in block
    assert "дело уходит в совет" in block and "голосуют «за» или «против»" in block
    assert "в законе их нет" in block

    other = route_block(make_config(court={"on_approved": "none", "on_split": "send_to_council"}))
    assert "в совет дело не передаётся" in other and "дело сразу уходит в совет" in other


def test_next_steps_uses_discord_time():
    due = datetime(2026, 12, 20, 10, 13, tzinfo=timezone.utc)
    text = next_steps(make_config(), due)
    assert f"<t:{int(due.timestamp())}:f>" in text and "совет" in text and "только по процедуре" in text


def test_accept_petition_spells_out_the_process():
    async def body():
        _, bots = make_office()
        bot = bots["elder"]
        content = "Законопроект о роли «Наблюдатель»: 1) роль выдаёт суд; 2) без прав модерации."
        ctx = AgentContext(guild_id=GUILD_ID, channel_ids={}, bot=bot, db_session_factory=get_db, extra={
            "mode": "inbox", "author_id": 3, "channel_id": CH["elder_inbox"], "thread_id": None,
            "message_id": 555, "message_content": content, "author_has_pmj": True})
        tools = {t.name: t for t in make_elder_tools(ctx, mode="inbox")}
        result = await tools["accept_petition"].execute(case_type="bill", petition_text=content, reasoning="ст. 19")
        assert "<t:" in result and "[ ПУТЬ ДЕЛА ]" in result and "распиши по шагам" in result

        decision = bot.channels[CH["elder_decisions"]].sent[-1].content
        assert "одобрено, передано в суд" in decision and "**Дальше:**" in decision and "<t:" in decision
    run_db(body)
