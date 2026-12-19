from datetime import timedelta

from src.core.db import utcnow
from src.services import cases as case_svc
from src.services import court as court_svc
from tests.fakes import GUILD_ID, run_db


def test_tally_outcome():
    assert court_svc.tally_outcome(1, 0, 2) is None
    assert court_svc.tally_outcome(2, 0, 2) == court_svc.APPROVED
    assert court_svc.tally_outcome(0, 2, 2) == court_svc.REJECTED
    assert court_svc.tally_outcome(1, 1, 2) == court_svc.SPLIT
    assert court_svc.tally_outcome(1, 0, 1) == court_svc.APPROVED


async def _case_in_court(text="Законопроект о роли Наблюдатель"):
    case = await case_svc.create_case(GUILD_ID, 42, 101, None, text, "bill", decision="referendum_approved", reasoning="ст. 19")
    assert await case_svc.transition(case.id, case_svc.IN_COURT, event="sent_to_court",
                                     sent_to_court_at=utcnow(), court_deadline_minutes=60)
    return await case_svc.get_case(GUILD_ID, case.id)


def test_case_numbers_and_lookup():
    async def body():
        a = await _case_in_court("первое дело по закону")
        b = await _case_in_court("второе дело по закону")
        assert (case_svc.case_number(a), case_svc.case_number(b)) == (1, 2)
        assert (await case_svc.get_case_by_number(GUILD_ID, "2")).id == b.id
        assert await case_svc.get_case_by_number(GUILD_ID, 99) is None
    run_db(body)


def test_votes_upsert_and_finalize_once():
    async def body():
        case = await _case_in_court()
        assert await court_svc.record_vote(GUILD_ID, case.id, 1, "no")
        assert await court_svc.record_vote(GUILD_ID, case.id, 1, "yes")  # судья передумал — голос заменён
        assert await court_svc.record_vote(GUILD_ID, case.id, 2, "yes", source="ai", reasoning="ст. 1")
        t = await court_svc.tally(case.id, 2)
        assert (t.yes, t.no, t.outcome) == (2, 0, court_svc.APPROVED)
        assert await court_svc.finalize(case.id, t.outcome)
        assert not await court_svc.finalize(case.id, t.outcome)  # повторно не фиксируется
        assert not await court_svc.record_vote(GUILD_ID, case.id, 3, "no")  # дело уже не в суде
    run_db(body)


def test_rejected_closes_case():
    async def body():
        case = await _case_in_court()
        assert await court_svc.finalize(case.id, court_svc.REJECTED)
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.status == "closed" and fresh.stage == case_svc.COURT_REJECTED
    run_db(body)


def test_votes_after_deadline_only_from_elder():
    async def body():
        case = await _case_in_court()
        await case_svc.update_case(case.id, sent_to_court_at=utcnow() - timedelta(minutes=61))
        assert not await court_svc.record_vote(GUILD_ID, case.id, 1, "yes")
        assert not await court_svc.record_vote(GUILD_ID, case.id, 2, "yes", source=court_svc.AI)
        assert await court_svc.record_vote(GUILD_ID, case.id, 9, "yes", source=court_svc.ELDER, reasoning="ст. 19")
        t = await court_svc.tally(case.id, 2)
        # голос старейшины занимает место отсутствующих: решение по поданным голосам
        assert t.elder_voted and t.judge_votes == 0 and t.outcome == court_svc.APPROVED
    run_db(body)


def test_split_returns_to_elder_and_retrial():
    async def body():
        case = await _case_in_court()
        await court_svc.record_vote(GUILD_ID, case.id, 1, "yes")
        await court_svc.record_vote(GUILD_ID, case.id, 2, "no")
        assert (await court_svc.tally(case.id, 2)).outcome == court_svc.SPLIT
        assert await court_svc.finalize(case.id, court_svc.SPLIT, summary="за; против")
        assert not await court_svc.finalize(case.id, court_svc.SPLIT)
        assert [c.id for c in await case_svc.cases_awaiting_elder(GUILD_ID)] == [case.id]
        assert await case_svc.pending_court_cases(GUILD_ID) == []

        await court_svc.reset_for_retrial(case.id)
        fresh = await case_svc.get_case(GUILD_ID, case.id)
        assert fresh.returned_to_court_count == 1
        assert fresh.returned_to_elder_at is None and fresh.court_deadline_expired_at is None
        assert await court_svc.get_votes(case.id) == []
    run_db(body)


def test_deadline_helpers():
    async def body():
        case = await _case_in_court()
        assert not case_svc.is_deadline_passed(case)
        assert case_svc.is_deadline_passed(case, utcnow() + timedelta(minutes=61))
    run_db(body)


def test_find_duplicate():
    async def body():
        await _case_in_court("Законопроект о  роли   Наблюдатель")
        assert await case_svc.find_duplicate(GUILD_ID, 42, "законопроект о роли наблюдатель") is not None
        assert await case_svc.find_duplicate(GUILD_ID, 43, "законопроект о роли наблюдатель") is None
    run_db(body)
