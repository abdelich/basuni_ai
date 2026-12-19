"""Совет в канцелярии: голосование, срок, голос старейшины за пустые места, захват исполнения, итог."""
from datetime import timedelta

from src.core.db import utcnow
from src.core.runtime import COUNCIL_EXECUTION_REQUESTED, ELDER_VOTE_REQUESTED, bus
from src.services import cases as case_svc
from src.services import council as council_svc
from tests.fakes import CH, GUILD_ID, make_office, run_db


def collect(event):
    got = []

    async def handler(**payload):
        got.append(payload)
    bus.subscribe(event, handler)
    return got


async def open_case(office, text="Создать канал #архив"):
    return await office.council.open_case(GUILD_ID, "elder_human", CH["council_inbox"], 9001, text)


async def expire(case):
    await council_svc.update_case(case.id, deadline_at=utcnow() - timedelta(minutes=1))


def test_open_case_is_idempotent():
    async def body():
        office, bots = make_office()
        a = await open_case(office)
        b = await open_case(office)
        assert a.id == b.id
        assert len([m for m in bots["elder"].ch("council_deliberations").sent if "Дело совета" in m.content]) == 1
    run_db(body)


def test_majority_approves_and_requests_execution():
    async def body():
        office, bots = make_office()
        execs = collect(COUNCIL_EXECUTION_REQUESTED)
        case = await open_case(office)
        await office.council.record_member_vote(GUILD_ID, case.id, 1, "yes", "поддерживаю")
        await office.council.record_member_vote(GUILD_ID, case.id, 2, "yes", "да")
        assert (await council_svc.get_case(case.id)).status == council_svc.OPEN  # до срока ждём всех троих
        out = await office.council.record_member_vote(GUILD_ID, case.id, 1, "no", "передумал")
        assert "не принят" in out
        await office.council.record_member_vote(GUILD_ID, case.id, 3, "no", "против")
        await bus.drain()
        assert (await council_svc.get_case(case.id)).status == council_svc.APPROVED
        assert execs == [{"guild_id": GUILD_ID, "council_case_id": case.id}]
        assert "исполнить" in bots["elder"].ch("council_deliberations").sent[-1].content
    run_db(body)


def test_deadline_with_majority_finalizes_without_elder():
    async def body():
        office, _ = make_office()
        requests = collect(ELDER_VOTE_REQUESTED)
        case = await open_case(office)
        await office.council.record_member_vote(GUILD_ID, case.id, 1, "no", "нет")
        await office.council.record_member_vote(GUILD_ID, case.id, 2, "no", "нет")
        await expire(case)
        await office.council.check_deadlines()
        await bus.drain()
        assert (await council_svc.get_case(case.id)).status == council_svc.REJECTED
        assert requests == []
    run_db(body)


def test_deadline_without_majority_elder_fills_missing_seats():
    async def body():
        office, bots = make_office()
        requests = collect(ELDER_VOTE_REQUESTED)
        case = await open_case(office)
        await office.council.record_member_vote(GUILD_ID, case.id, 1, "yes", "за")
        assert "ещё не истёк" in await office.council.record_elder_vote(GUILD_ID, case.id, "no", "ст. 3")
        await expire(case)
        await office.council.check_deadlines()
        await office.council.check_deadlines()  # повтор не раньше elder_vote_retry_minutes
        await bus.drain()
        assert requests == [{"guild_id": GUILD_ID, "body": "council", "case_id": case.id}]

        out = await office.council.record_elder_vote(GUILD_ID, case.id, "no", "Противоречит ст. 3")
        assert "учтён" in out
        t = await council_svc.tally(case.id)
        assert sorted((v.member_index, v.voter_kind) for v in t.votes) == [(1, "member"), (2, "elder"), (3, "elder")]
        assert (await council_svc.get_case(case.id)).status == council_svc.REJECTED
        assert any("Старейшина по делу совета" in m.content for m in bots["elder"].ch("council_deliberations").sent)
    run_db(body)


def test_elder_breaks_tie_with_one_seat():
    async def body():
        office, _ = make_office()
        case = await open_case(office)
        await office.council.record_member_vote(GUILD_ID, case.id, 1, "yes", "за")
        await office.council.record_member_vote(GUILD_ID, case.id, 2, "no", "против")
        await expire(case)
        await office.council.record_elder_vote(GUILD_ID, case.id, "yes", "Законно, ст. 5")
        t = await council_svc.tally(case.id)
        assert [v.voter_kind for v in t.votes].count("elder") == 1
        assert (await council_svc.get_case(case.id)).status == council_svc.APPROVED
    run_db(body)


def test_execution_claimed_once_and_finish_updates_elder_case():
    async def body():
        office, bots = make_office()
        elder_case = await case_svc.create_case(GUILD_ID, 3, 101, None, "Законопроект", "bill", decision="referendum_approved",
                                                reasoning="ст. 19")
        await case_svc.transition(elder_case.id, case_svc.IN_COURT, event="sent_to_court", sent_to_court_at=utcnow())
        await case_svc.transition(elder_case.id, case_svc.COURT_APPROVED, event="court_decision")
        assert await office.council.accept_from_elder(await case_svc.get_case_by_id(elder_case.id), basis="решение суда")
        case = await council_svc.case_for_elder_case(elder_case.id)
        for seat in (1, 2, 3):
            await office.council.record_member_vote(GUILD_ID, case.id, seat, "yes", "за")
        assert await council_svc.claim_execution(case.id, "council_3")
        assert not await council_svc.claim_execution(case.id, "council_1")
        await office.council.finish_execution(case.id, True, {"summary": "ok", "actions": []}, "выполнено 0", "**Исполнение**")
        assert (await council_svc.get_case(case.id)).status == council_svc.EXECUTED
        fresh = await case_svc.get_case_by_id(elder_case.id)
        assert fresh.stage == case_svc.EXECUTED and fresh.status == "closed"
        assert bots["elder"].ch("council_execution_blog").sent[-1].content == "**Исполнение**"
    run_db(body)


def test_stale_execution_marked_failed():
    async def body():
        office, bots = make_office()
        case = await open_case(office)
        for seat in (1, 2, 3):
            await office.council.record_member_vote(GUILD_ID, case.id, seat, "yes", "за")
        assert await council_svc.claim_execution(case.id, "council_3")
        await council_svc.update_case(case.id, execution_requested_at=utcnow() - timedelta(minutes=45))
        await office.council.retry_execution()
        assert (await council_svc.get_case(case.id)).status == council_svc.EXECUTION_FAILED
        assert "прервано" in bots["elder"].ch("council_execution_blog").sent[-1].content
    run_db(body)
