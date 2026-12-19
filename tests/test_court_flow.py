"""Сквозной путь дела: заявка → суд → голоса судей → совет. Discord подменён фейками, модель не вызывается."""
from datetime import timedelta
from types import SimpleNamespace

from src.core.agent_ctx import AgentContext
from src.core.db import get_db, utcnow
from src.core.runtime import CASE_SENT_TO_COURT, COUNCIL_CASE_REQUESTED, bus
from src.roles.elder.court import CourtCoordinator
from src.roles.elder.tools import make_elder_tools
from src.services import cases as case_svc
from src.services import court as court_svc
from tests.fakes import GUILD_ID, ROLE, FakeBot, FakeMessage, make_config, run_db

PETITION = "Законопроект о создании роли «Наблюдатель»: 1) роль выдаётся судом; 2) роль без прав модерации."


def setup_bot(**config_overrides):
    bot = FakeBot(make_config(**config_overrides))
    bot.court = CourtCoordinator(bot)
    g = bot.guild
    g.add_role(ROLE["judge"], "Судья")
    g.add_role(ROLE["council"], "Совет")
    g.add_member(1, "Судья Анна", (ROLE["judge"],))
    g.add_member(2, "Судья Борис", (ROLE["judge"],))
    g.add_member(3, "Гражданин", (ROLE["pmj"],))
    return bot


def inbox_tools(bot, content=PETITION, author_id=3):
    ctx = AgentContext(guild_id=GUILD_ID, channel_ids={}, bot=bot, db_session_factory=get_db, extra={
        "mode": "inbox", "author_id": author_id, "channel_id": 101, "thread_id": None,
        "message_id": 555, "message_content": content,
    })
    return {t.name: t for t in make_elder_tools(ctx, mode="inbox")}, ctx


def collect(event):
    got = []

    async def handler(**payload):
        got.append(payload)
    bus.subscribe(event, handler)
    return got


async def judge_vote(bot, judge_id, text, case):
    court_ch = bot.ch("court_inbox")
    msg = FakeMessage(text, bot.guild.get_member(judge_id), court_ch,
                      reference=SimpleNamespace(message_id=case.court_message_id, resolved=None))
    await bot.court.handle_court_message(msg, bot.guild.get_member(judge_id))
    return msg


def test_accept_petition_sends_case_to_court():
    async def body():
        bot = setup_bot()
        sent_events = collect(CASE_SENT_TO_COURT)
        tools, ctx = inbox_tools(bot)
        out = await tools["accept_petition"].execute(case_type="bill", petition_text="роль наблюдатель", reasoning="ст. 19")
        assert "дело №1" in out

        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        assert case.initial_content == PETITION  # пересказ модели заменён полным текстом гражданина
        assert case.sent_to_court_at and case.court_message_id
        court_msg = bot.ch("court_inbox").sent[0]
        assert "<@1>" in court_msg.content and "<@2>" in court_msg.content  # судьи упомянуты
        assert "Дело №1" in court_msg.content
        assert "одобрено, передано в суд" in bot.ch("elder_decisions").sent[0].content
        assert sent_events and sent_events[0]["case_id"] == case.id

        # второе решение по тому же сообщению запрещено
        again = await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        assert "уже принято" in again
        # повторная подача того же текста — дубликат, новое дело не создаётся
        tools2, _ = inbox_tools(bot)
        dup = await tools2["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        assert "уже подано" in dup
        assert len(await case_svc.list_cases(GUILD_ID, None)) == 1
    run_db(body)


def test_reject_petition_requires_formal_reason():
    async def body():
        bot = setup_bot()
        tools, _ = inbox_tools(bot)
        moral = await tools["reject_petition"].execute(reasoning="Инициатива дискриминационная и неэтичная")
        assert "не допускается" in moral
        assert bot.ch("elder_decisions").sent == []
        ok = await tools["reject_petition"].execute(reasoning="Дубликат дела №1, ст. 19 ч. 3")
        assert "опубликован" in ok
        assert "отклонено" in bot.ch("elder_decisions").sent[0].content
    run_db(body)


def test_two_judges_approve_case_goes_to_council():
    async def body():
        bot = setup_bot()
        council_events = collect(COUNCIL_CASE_REQUESTED)
        tools, _ = inbox_tools(bot)
        await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        case = await case_svc.get_case_by_number(GUILD_ID, 1)

        m1 = await judge_vote(bot, 1, "за", case)
        assert "🗳️" in m1.reactions
        assert bot.ch("council_inbox").sent == []  # одного голоса мало
        await judge_vote(bot, 2, "Одобряю", case)

        case = await case_svc.get_case(GUILD_ID, case.id)
        assert case.court_result == court_svc.APPROVED and case.status == "closed" and case.sent_to_council_at
        assert "суд одобрил" in bot.ch("elder_decisions").sent[-1].content
        assert PETITION in bot.ch("council_inbox").sent[0].content
        assert council_events and council_events[0]["elder_case_id"] == case.id
    run_db(body)


def test_non_judge_vote_is_ignored():
    async def body():
        bot = setup_bot()
        tools, _ = inbox_tools(bot)
        await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        msg = await judge_vote(bot, 3, "за", case)
        assert "👎" in msg.reactions
        assert await court_svc.get_votes(case.id) == []
    run_db(body)


def test_split_votes_return_case_to_elder():
    async def body():
        bot = setup_bot(court={"on_split": "ask_elder"})
        tools, _ = inbox_tools(bot)
        await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        await judge_vote(bot, 1, "за", case)
        await judge_vote(bot, 2, "против", case)

        case = await case_svc.get_case(GUILD_ID, case.id)
        assert case.court_result == court_svc.SPLIT and case.returned_to_elder_at
        assert bot.returned_calls and bot.returned_calls[0][0] == case.id  # модель старейшины спросили
        # фейковая модель ничего не решила → по умолчанию дело уходит в совет
        assert case.returned_decision == "send_to_council" and case.sent_to_council_at
    run_db(body)


def test_return_to_court_only_once():
    async def body():
        bot = setup_bot()
        tools, _ = inbox_tools(bot)
        await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        await court_svc.return_to_elder(case.id, "судьи разошлись")
        case = await case_svc.get_case(GUILD_ID, case.id)

        out = await bot.court.apply_returned_decision(case, "return_to_court", "Судья голосовал единолично, ст. 7")
        assert "повторно передано в суд" in out
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.returned_to_court_count == 1 and fresh.returned_to_elder_at is None
        assert "повторно" in bot.ch("court_inbox").sent[-1].content
        assert fresh.court_message_id == bot.ch("court_inbox").sent[-1].id

        await court_svc.return_to_elder(case.id, "опять разошлись")
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        out = await bot.court.apply_returned_decision(fresh, "return_to_court", "ещё раз")
        assert "уже возвращали" in out
    run_db(body)


def test_deadline_expired_case_goes_to_council():
    async def body():
        bot = setup_bot()
        tools, _ = inbox_tools(bot)
        await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        await case_svc.update_case(case.id, sent_to_court_at=utcnow() - timedelta(hours=17))

        await bot.court.check_deadlines()
        case = await case_svc.get_case(GUILD_ID, case.id)
        assert case.court_deadline_expired_at and case.returned_to_elder_at
        assert case.returned_decision == "send_to_council" and case.sent_to_council_at
        assert "срок суда истёк" in bot.ch("court_inbox").sent[-1].content
        await bot.court.check_deadlines()  # повторная проверка ничего не дублирует
        assert len(bot.ch("council_inbox").sent) == 1
    run_db(body)


def test_reminder_is_not_spammed():
    async def body():
        bot = setup_bot(court={"reminder_interval_minutes": 60})
        tools, _ = inbox_tools(bot)
        await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        court = bot.ch("court_inbox")

        await bot.court.remind_judges()
        assert len(court.sent) == 1  # дело только что отправлено — рано напоминать
        await case_svc.update_case(case.id, sent_to_court_at=utcnow() - timedelta(minutes=61))
        await bot.court.remind_judges()
        await bot.court.remind_judges()
        reminders = [m for m in court.sent if "Напоминание" in m.content]
        assert len(reminders) == 1
    run_db(body)
