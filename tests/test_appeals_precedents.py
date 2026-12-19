"""Апелляции, прецеденты и машина состояний дела."""
from datetime import timedelta

from src.core.db import utcnow
from src.core.runtime import APPEAL_FILED, bus
from src.office.precedents import format_precedent
from src.services import appeals as appeals_svc
from src.services import cases as case_svc
from src.services import court as court_svc
from src.services import precedents as precedent_svc
from tests.fakes import GUILD_ID, make_office, run_db


def collect(event):
    got = []

    async def handler(**payload):
        got.append(payload)
    bus.subscribe(event, handler)
    return got


async def decided_case(outcome=court_svc.APPROVED, votes=(("1", "yes"), ("2", "yes")), text="Законопроект о роли Наблюдатель"):
    case = await case_svc.create_case(GUILD_ID, 3, 101, None, text, "bill", decision="referendum_approved", reasoning="ст. 19")
    await case_svc.transition(case.id, case_svc.IN_COURT, event="sent_to_court",
                              sent_to_court_at=utcnow() - timedelta(minutes=30), court_deadline_minutes=960)
    for judge, vote in votes:
        await court_svc.record_vote(GUILD_ID, case.id, int(judge), vote)
    await court_svc.finalize(case.id, outcome, summary="…")
    return await case_svc.get_case_by_id(case.id)


# --- Машина состояний ---

def test_transitions_are_checked_and_logged():
    async def body():
        case = await case_svc.create_case(GUILD_ID, 3, 101, None, "текст дела", "bill", decision="referendum_approved", reasoning="ст. 19")
        assert not await case_svc.transition(case.id, case_svc.IN_COUNCIL, event="x")  # из accepted в совет нельзя
        assert await case_svc.transition(case.id, case_svc.IN_COURT, event="sent_to_court")
        assert not await case_svc.transition(case.id, case_svc.IN_COURT, event="sent_to_court")  # уже в суде
        assert await case_svc.transition(case.id, case_svc.COURT_REJECTED, event="court_decision")
        fresh = await case_svc.get_case_by_id(case.id)
        assert fresh.stage == case_svc.COURT_REJECTED and fresh.status == "closed"
        events = await case_svc.history(case.id)
        assert [(e.stage_from, e.stage_to) for e in events] == [
            (None, "accepted"), ("accepted", "in_court"), ("in_court", "court_rejected")]
        assert "закрыто" in case_svc.case_status_ru(fresh)
    run_db(body)


# --- Апелляции ---

def test_appeal_admissibility():
    async def body():
        approved = await decided_case()
        assert appeals_svc.admissibility_problem(approved, None, 72) is None
        assert "истёк" in appeals_svc.admissibility_problem(approved, None, 72, now=utcnow() + timedelta(hours=73))
        split = await decided_case(court_svc.SPLIT, (("1", "yes"), ("2", "no")), text="второе дело")
        assert "нет решения суда" in appeals_svc.admissibility_problem(split, None, 72)
        assert "не найдено" in appeals_svc.admissibility_problem(None, None, 72)
    run_db(body)


def test_file_appeal_publishes_and_requests_elder():
    async def body():
        office, bots = make_office()
        filed = collect(APPEAL_FILED)
        case = await decided_case()
        out = await office.appeals.file(GUILD_ID, case_svc.case_number(case), 3, "Судья Анна — автор законопроекта, конфликт интересов")
        assert "зарегистрирована" in out
        assert "Апелляция по делу №1" in bots["elder"].ch("elder_decisions").sent[-1].content
        await bus.drain()
        assert len(filed) == 1
        again = await office.appeals.file(GUILD_ID, "1", 3, "ещё одна апелляция по делу")
        assert "уже подана" in again
        assert "доводы" in (await office.appeals.file(GUILD_ID, "1", 3, "")).lower()
    run_db(body)


def test_appeal_return_to_court_retries_once():
    async def body():
        office, bots = make_office()
        case = await decided_case(court_svc.REJECTED, (("1", "no"), ("2", "no")))
        await office.appeals.file(GUILD_ID, "1", 3, "Голосовал не судья, нарушение кворума")
        appeal = await appeals_svc.appeal_for_case(case.id)

        _, _, facts = await office.appeals.facts(appeal.id)
        assert facts["decided_in_time"] and facts["judge_votes"] == 2 and facts["deadline_within_constitution"]
        assert facts["human_votes_without_judge_role"] == []

        assert "Суд не одобрил" in await office.appeals.decide(appeal.id, appeals_svc.SEND, "x")
        out = await office.appeals.decide(appeal.id, appeals_svc.RETURN, "Нарушение кворума, ст. 7")
        assert "возвращено в суд" in out
        fresh = await case_svc.get_case_by_id(case.id)
        assert fresh.stage == case_svc.IN_COURT and fresh.returned_to_court_count == 1
        assert "по апелляции" in bots["elder"].ch("court_inbox").sent[-1].content
        assert "уже принято" in await office.appeals.decide(appeal.id, appeals_svc.CONFIRM, "x")
        # после вмешательства старейшин повторная апелляция по делу недопустима
        assert appeals_svc.admissibility_problem(fresh, None, 72)
    run_db(body)


def test_appeal_send_to_council_when_court_approved_without_execution():
    async def body():
        office, bots = make_office()
        case = await decided_case()
        await case_svc.transition(case.id, case_svc.CLOSED, event="closed")  # on_approved=none: решение без исполнения
        await office.appeals.file(GUILD_ID, "1", 3, "Решение суда не исполнено, прошу передать в совет")
        appeal = await appeals_svc.appeal_for_case(case.id)
        out = await office.appeals.decide(appeal.id, appeals_svc.SEND, "Процесс суда корректен")
        assert "передано в совет" in out
        assert (await case_svc.get_case_by_id(case.id)).stage == case_svc.IN_COUNCIL
    run_db(body)


# --- Прецеденты ---

def test_header_numbering_ignores_article_refs_in_text():
    texts = [
        "**Судебный прецедент №4**\nДело №9 — см. ст. 19, прецедент №40 упоминается в тексте",
        "## Судебный прецедент № 2",
        "Обсуждение: судебный прецедент №99 не является заголовком? — является, если в начале строки",
        "Текст без заголовка, ст. 120",
    ]
    assert precedent_svc.max_header_number(texts[:2], precedent_svc.PRECEDENT_HEADER_RE) == 4
    assert precedent_svc.max_header_number(["**Статья №12. О суде**", "см. статья 50"], precedent_svc.ARTICLE_HEADER_RE) == 12
    assert precedent_svc.max_header_number(["Текст: ст. 120"], precedent_svc.ARTICLE_HEADER_RE) == 0


def test_precedent_numbering_continues_channel_and_is_once_per_case():
    async def body():
        office, bots = make_office()
        channel = bots["elder"].ch("law_judicial_precedents")
        await channel.send("**Судебный прецедент №5**\nстарый прецедент")
        case = await decided_case()
        votes = await court_svc.get_votes(case.id)
        assert await office.precedents.publish(case, court_svc.APPROVED, votes) == 6
        assert await office.precedents.publish(case, court_svc.APPROVED, votes) is None  # не дублируется
        other = await decided_case(court_svc.REJECTED, (("1", "no"), ("2", "no")), text="другое дело")
        assert await office.precedents.publish(other, court_svc.REJECTED, await court_svc.get_votes(other.id)) == 7
        assert channel.sent[-1].content.startswith("**Судебный прецедент №7**")
        assert "отклонено" in channel.sent[-1].content
    run_db(body)


def test_precedents_disabled_or_rejected_excluded():
    async def body():
        from tests.fakes import make_config
        office, bots = make_office(make_config(precedents={"include_rejected": False}))
        case = await decided_case(court_svc.REJECTED, (("1", "no"), ("2", "no")))
        assert await office.precedents.publish(case, court_svc.REJECTED, []) is None
        assert bots["elder"].ch("law_judicial_precedents").sent == []
    run_db(body)


def test_format_precedent_contains_reasoning():
    case = type("C", (), {"id": 1, "guild_case_number": 3, "initial_content": "Законопроект", "case_type": "bill",
                          "court_decided_at": utcnow()})()
    vote = type("V", (), {"judge_id": 1, "vote": "yes", "source": "ai", "reasoning": "Не противоречит ст. 4"})()
    text = format_precedent(2, case, court_svc.APPROVED, [vote], lambda v: "Судья ИИ")
    assert text.startswith("**Судебный прецедент №2**") and "Дело №3" in text
    assert "Не противоречит ст. 4" in text and "одобрено" in text
