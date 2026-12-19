"""Суд в канцелярии: заявка → суд → голоса → решение → прецедент → совет. Discord — фейки, модель не вызывается."""
from datetime import timedelta
from types import SimpleNamespace

from src.core.agent_ctx import AgentContext
from src.core.db import get_db, utcnow
from src.core.runtime import CASE_SENT_TO_COURT, COUNCIL_CASE_OPENED, ELDER_VOTE_REQUESTED, RETURNED_CASE_DECISION_REQUESTED, bus
from src.roles.elder.tools import make_elder_tools
from src.services import cases as case_svc
from src.services import council as council_svc
from src.services import court as court_svc
from src.services import precedents as precedent_svc
from tests.fakes import CH, GUILD_ID, FakeMessage, make_config, make_office, run_db

PETITION = "Законопроект о создании роли «Наблюдатель»: 1) роль выдаётся судом; 2) роль без прав модерации."


def setup(**config_overrides):
    office, bots = make_office(make_config(**config_overrides) if config_overrides else None)
    return office, bots["elder"]


def inbox_tools(bot, content=PETITION, author_id=3):
    ctx = AgentContext(guild_id=GUILD_ID, channel_ids={}, bot=bot, db_session_factory=get_db, extra={
        "mode": "inbox", "author_id": author_id, "channel_id": 101, "thread_id": None,
        "message_id": 555, "message_content": content, "author_has_pmj": True,
    })
    return {t.name: t for t in make_elder_tools(ctx, mode="inbox")}, ctx


def collect(event):
    got = []

    async def handler(**payload):
        got.append(payload)
    bus.subscribe(event, handler)
    return got


async def accept(bot, content=PETITION):
    tools, _ = inbox_tools(bot, content)
    await tools["accept_petition"].execute(case_type="bill", petition_text=content, reasoning="ст. 19")
    return await case_svc.get_case_by_number(GUILD_ID, 1)


async def judge_vote(office, bot, judge_id, text, case):
    court_ch = bot.ch("court_inbox")
    msg = FakeMessage(text, bot.guild.get_member(judge_id), court_ch,
                      reference=SimpleNamespace(message_id=case.court_message_id, resolved=None))
    await office.on_human_message("elder", msg)
    return msg


def test_accept_petition_sends_case_to_court():
    async def body():
        office, bot = setup()
        sent_events = collect(CASE_SENT_TO_COURT)
        tools, _ = inbox_tools(bot)
        out = await tools["accept_petition"].execute(case_type="bill", petition_text="роль наблюдатель", reasoning="ст. 19")
        assert "дело №1" in out

        case = await case_svc.get_case_by_number(GUILD_ID, 1)
        assert case.initial_content == PETITION  # пересказ модели заменён полным текстом гражданина
        assert case.stage == case_svc.IN_COURT and case.court_message_id
        court_msg = bot.ch("court_inbox").sent[0]
        assert "<@1>" in court_msg.content and "<@2>" in court_msg.content  # судьи упомянуты
        assert "одобрено, передано в суд" in bot.ch("elder_decisions").sent[0].content
        assert sent_events and sent_events[0]["case_id"] == case.id
        assert [e.event for e in await case_svc.history(case.id)] == ["accepted", "sent_to_court"]

        again = await tools["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        assert "уже принято" in again
        tools2, _ = inbox_tools(bot)
        dup = await tools2["accept_petition"].execute(case_type="bill", petition_text=PETITION, reasoning="ст. 19")
        assert "уже подано" in dup
        assert len(await case_svc.list_cases(GUILD_ID, None)) == 1
    run_db(body)


def test_reject_petition_requires_formal_reason():
    async def body():
        _, bot = setup()
        tools, _ = inbox_tools(bot)
        moral = await tools["reject_petition"].execute(reasoning="Инициатива дискриминационная и неэтичная")
        assert "не допускается" in moral
        assert bot.ch("elder_decisions").sent == []
        ok = await tools["reject_petition"].execute(reasoning="Дубликат дела №1, ст. 19 ч. 3")
        assert "опубликован" in ok
    run_db(body)


def test_two_judges_approve_precedent_and_council():
    async def body():
        office, bot = setup()
        opened = collect(COUNCIL_CASE_OPENED)
        case = await accept(bot)

        m1 = await judge_vote(office, bot, 1, "за", case)
        assert "🗳️" in m1.reactions
        assert bot.ch("council_inbox").sent == []  # одного голоса мало
        await judge_vote(office, bot, 2, "За, закон не запрещает создание ролей, ст. 4", case)

        case = await case_svc.get_case(GUILD_ID, case.id)
        assert case.court_result == court_svc.APPROVED and case.stage == case_svc.IN_COUNCIL
        assert "одобрено" in bot.ch("court_decisions").sent[-1].content
        assert PETITION in bot.ch("council_inbox").sent[0].content
        council_case = await council_svc.case_for_elder_case(case.id)
        assert council_case is not None and council_case.status == council_svc.OPEN
        assert opened and opened[0]["council_case_id"] == council_case.id

        # одобренный законопроект — сразу статья закона в общей нумерации (положения из текста законопроекта)
        prec = bot.ch("law_judicial_precedents").sent
        assert len(prec) == 1
        assert prec[0].content.startswith("**Статья №1. Законопроект о создании роли «Наблюдатель»**")
        assert "1) роль выдаётся судом\n2) роль без прав модерации" in prec[0].content
        assert "по делу №1" in prec[0].content
        record = await precedent_svc.for_case(GUILD_ID, case.id)
        assert record.number == 1 and record.kind == precedent_svc.LAW
        assert "Статья №1" in bot.ch("court_decisions").sent[-1].content  # решение суда ссылается на прецедент
    run_db(body)


def test_non_judge_vote_is_ignored():
    async def body():
        office, bot = setup()
        case = await accept(bot)
        msg = await judge_vote(office, bot, 3, "за", case)
        assert "👎" in msg.reactions
        assert await court_svc.get_votes(case.id) == []
    run_db(body)


def test_only_listener_bot_handles_court_messages():
    async def body():
        office, bots = make_office(roles=("elder", "judge"))
        case = await accept(bots["elder"])
        msg = FakeMessage("за", bots["elder"].guild.get_member(1), bots["elder"].ch("court_inbox"),
                          reference=SimpleNamespace(message_id=case.court_message_id, resolved=None))
        await office.on_human_message("elder", msg)  # слушатель суда — бот-судья, не старейшина
        assert await court_svc.get_votes(case.id) == []
        await office.on_human_message("judge", msg)
        assert len(await court_svc.get_votes(case.id)) == 1
    run_db(body)


def test_split_votes_ask_elder():
    async def body():
        office, bot = setup(court={"on_split": "ask_elder"})
        requests = collect(RETURNED_CASE_DECISION_REQUESTED)
        case = await accept(bot)
        await judge_vote(office, bot, 1, "за", case)
        await judge_vote(office, bot, 2, "против", case)
        await bus.drain()

        case = await case_svc.get_case(GUILD_ID, case.id)
        assert case.court_result == court_svc.SPLIT and case.stage == case_svc.RETURNED
        assert requests and requests[0]["case_id"] == case.id
        assert bot.ch("law_judicial_precedents").sent == []  # раскол — не прецедент
    run_db(body)


def test_split_without_elder_bot_goes_to_council():
    async def body():
        office, bot = setup(court={"on_split": "ask_elder"})  # подписчика нет — решение по умолчанию
        case = await accept(bot)
        await judge_vote(office, bot, 1, "за", case)
        await judge_vote(office, bot, 2, "против", case)
        case = await case_svc.get_case(GUILD_ID, case.id)
        assert case.returned_decision == "send_to_council" and case.stage == case_svc.IN_COUNCIL
    run_db(body)


def test_return_to_court_only_once():
    async def body():
        office, bot = setup()
        case = await accept(bot)
        await court_svc.finalize(case.id, court_svc.SPLIT, summary="за; против")
        case = await case_svc.get_case(GUILD_ID, case.id)

        out = await office.court.apply_returned_decision(case, "return_to_court", "Судья голосовал единолично, ст. 7")
        assert "повторно передано в суд" in out
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.stage == case_svc.IN_COURT and fresh.returned_to_court_count == 1
        assert "повторно" in bot.ch("court_inbox").sent[-1].content
        assert fresh.court_message_id == bot.ch("court_inbox").sent[-1].id

        await court_svc.finalize(case.id, court_svc.SPLIT, summary="опять")
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        out = await office.court.apply_returned_decision(fresh, "return_to_court", "ещё раз")
        assert "уже возвращали" in out
    run_db(body)


async def _expire(case):
    await case_svc.update_case(case.id, sent_to_court_at=utcnow() - timedelta(hours=17))


def test_deadline_expired_requests_elder_vote_once():
    async def body():
        office, bot = setup()
        requests = collect(ELDER_VOTE_REQUESTED)
        case = await accept(bot)
        await judge_vote(office, bot, 1, "за", case)
        await _expire(case)

        await office.court.check_deadlines()
        await office.court.check_deadlines()  # повторная проверка не дублирует (повтор — через elder_vote_retry_minutes)
        await bus.drain()
        assert len(requests) == 1 and requests[0] == {"guild_id": GUILD_ID, "body": "court", "case_id": case.id}
        notices = [m for m in bot.ch("court_inbox").sent if "срок суда истёк" in m.content]
        assert len(notices) == 1
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.stage == case_svc.IN_COURT and fresh.court_deadline_expired_at

        # после срока голос судьи не принимается
        late = await judge_vote(office, bot, 2, "против", case)
        assert "⏰" in late.reactions
    run_db(body)


def test_elder_vote_completes_unanimous_court():
    async def body():
        office, bot = setup()
        case = await accept(bot)
        await judge_vote(office, bot, 1, "за", case)
        # до срока голос старейшины не нужен
        assert "ещё не истёк" in await office.court.record_elder_vote(GUILD_ID, case.id, "yes", "ст. 19")
        await _expire(case)
        out = await office.court.record_elder_vote(GUILD_ID, case.id, "yes", "Закон не запрещает, ст. 19")
        assert "учтён" in out
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.court_result == court_svc.APPROVED and fresh.stage == case_svc.IN_COUNCIL
        votes = await court_svc.get_votes(case.id)
        assert sorted(v.source for v in votes) == [court_svc.ELDER, court_svc.HUMAN]
        assert "голосом старейшины" in bot.ch("court_decisions").sent[-1].content
        assert "старейшины вместо отсутствующего" in bot.ch("law_judicial_precedents").sent[-1].content
        assert "уже не в суде" in await office.court.record_elder_vote(GUILD_ID, case.id, "no", "ещё раз")
    run_db(body)


def test_elder_vote_against_judge_is_split():
    async def body():
        office, bot = setup()
        case = await accept(bot)
        await judge_vote(office, bot, 1, "за", case)
        await _expire(case)
        await office.court.record_elder_vote(GUILD_ID, case.id, "no", "Противоречит ст. 3")
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.court_result == court_svc.SPLIT  # обычные правила: единогласия нет → старейшинам
    run_db(body)


def test_elder_vote_alone_when_no_judges_voted():
    async def body():
        office, bot = setup()
        case = await accept(bot)
        await _expire(case)
        await office.court.record_elder_vote(GUILD_ID, case.id, "no", "Противоречит ст. 3")
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.court_result == court_svc.REJECTED and fresh.stage == case_svc.COURT_REJECTED
        assert fresh.status == "closed"
    run_db(body)


def test_reminder_is_not_spammed():
    async def body():
        office, bot = setup(court={"reminder_interval_minutes": 60})
        case = await accept(bot)
        court = bot.ch("court_inbox")
        await office.court.remind_judges()
        assert len(court.sent) == 1  # дело только что отправлено — рано напоминать
        await case_svc.update_case(case.id, sent_to_court_at=utcnow() - timedelta(minutes=61))
        await office.court.remind_judges()
        await office.court.remind_judges()
        assert len([m for m in court.sent if "Напоминание" in m.content]) == 1
    run_db(body)


def test_catch_up_counts_votes_cast_while_offline():
    async def body():
        office, bot = setup()
        case = await accept(bot)
        court = bot.ch("court_inbox")
        for judge_id in (1, 2):
            msg = FakeMessage("за", bot.guild.get_member(judge_id), court,
                              reference=SimpleNamespace(message_id=case.court_message_id, resolved=None))
            court.history_messages.append(msg)
        await office.court.catch_up_votes()
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.court_result == court_svc.APPROVED
    run_db(body)


def test_precedent_channel_id_matches_config():
    assert make_config().channels()["law_judicial_precedents"] == CH["law_judicial_precedents"]
