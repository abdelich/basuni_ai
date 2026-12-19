"""Старейшина передаёт жалобы в прокуратуру; свободной отправки в каналы суда и совета у него нет."""
from sqlalchemy import select

from src.core.agent_ctx import AgentContext
from src.core.db import get_db
from src.core.models import ElderCourtLog
from src.roles.elder.tools import make_elder_tools
from tests.fakes import CH, GUILD_ID, make_office, run_db

COMPLAINT = "Вася (id 77) вчера удалил чужие сообщения в общем чате и угрожал баном без решения суда."


def elder_tools(mode="inbox", content=COMPLAINT, author_id=3):
    _, bots = make_office()
    bot = bots["elder"]
    ctx = AgentContext(guild_id=GUILD_ID, channel_ids={}, bot=bot, db_session_factory=get_db, extra={
        "mode": mode, "author_id": author_id, "channel_id": CH["elder_inbox"], "thread_id": None,
        "message_id": 555, "message_content": content, "author_has_pmj": True,
    })
    return bot, {t.name: t for t in make_elder_tools(ctx, mode="inbox")}


def test_refer_to_prosecutor_posts_once_with_author_and_link():
    async def body():
        bot, tools = elder_tools()
        result = await tools["refer_to_prosecutor"].execute(summary=COMPLAINT, reason="есть состав нарушения")
        assert "Передано в приёмную прокуратуры" in result

        sent = bot.channels[CH["prosecutor_inbox"]].sent
        assert len(sent) == 1
        text = sent[0].content
        assert "<@3>" in text and COMPLAINT in text and "есть состав нарушения" in text
        assert f"https://discord.com/channels/{GUILD_ID}/{CH['elder_inbox']}/555" in text

        again = await tools["refer_to_prosecutor"].execute(summary=COMPLAINT)
        assert "уже передано" in again
        assert len(bot.channels[CH["prosecutor_inbox"]].sent) == 1

        async with get_db() as session:
            logs = (await session.execute(select(ElderCourtLog))).scalars().all()
        assert [log.event_type for log in logs] == ["elder_referral_prosecutor"]
    run_db(body)


def test_refer_to_prosecutor_needs_inbox_and_summary():
    async def body():
        _, tools = elder_tools(mode="returned")
        assert "только обращение гражданина" in await tools["refer_to_prosecutor"].execute(summary=COMPLAINT)

        bot, tools = elder_tools()
        assert "Опиши суть" in await tools["refer_to_prosecutor"].execute(summary="плохо")
        assert bot.channels[CH["prosecutor_inbox"]].sent == []
    run_db(body)


def test_elder_has_no_free_form_channel_posting():
    async def body():
        _, tools = elder_tools()
        assert "send_message" not in tools
        assert {"accept_petition", "reject_petition", "file_appeal", "refer_to_prosecutor"} <= set(tools)
    run_db(body)


def test_strip_boilerplate_closers():
    from src.roles.elder.inbox import strip_boilerplate_closers as strip
    assert strip("ПМЖ даёт суд (ст. 7). Если есть ещё вопросы по статусам, спрашивай!") == "ПМЖ даёт суд (ст. 7)."
    assert strip("Судья — одна из твоих ролей.\n\nЕсли есть вопросы по ролям, дай знать! Удачи!") == "Судья — одна из твоих ролей."
    assert strip("Если есть идеи или вопросы по процессу, могу помочь с оформлением.") == \
        "Если есть идеи или вопросы по процессу, могу помочь с оформлением."  # ответ целиком не режем
    assert strip("Судей трое. Если что-то конкретное интересует, спрашивай!") == "Судей трое."
    assert strip("Роли:\n1. **DJ** — 1: Minerea\n\nЕсли есть вопросы по ролям, спрашивай!") == "Роли:\n1. **DJ** — 1: Minerea"
    keep = "Если хочешь снять роль — оформлю инициативу. Если вопрос в сроках, суд решает за 16 часов."
    assert strip(keep) == keep  # «если …» без призыва «спрашивай/дай знать» — содержательная фраза
