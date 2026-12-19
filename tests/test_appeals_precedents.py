"""Апелляции, прецеденты и машина состояний дела."""
from datetime import timedelta

from src.core.db import utcnow
from src.core.runtime import APPEAL_FILED, bus
from src.office.precedents import Draft, format_article, split_provisions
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
        "**Статья №22. Законопроект о введении Гос. Службы**\n1) см. ст. 40",
        'Статья 19. "принятие старейшинами гражданских инициатив"',
        "Обсуждение: по ст. 120 и статье 99 в тексте",
    ]
    assert precedent_svc.max_header_number(texts, precedent_svc.ARTICLE_HEADER_RE) == 22
    assert precedent_svc.max_header_number(["Текст: ст. 120"], precedent_svc.ARTICLE_HEADER_RE) == 0


def test_split_provisions():
    assert split_provisions("Закон о роли X:\n1) первое\n2) второе\nпродолжение") == ("Закон о роли X", ["первое", "второе продолжение"])
    assert split_provisions("Законопроект о роли Z: 1) раз; 2) два.") == ("Законопроект о роли Z", ["раз", "два"])
    assert split_provisions("просто текст без пунктов") == ("просто текст без пунктов", [])
    # номера списка потерялись при копировании: заголовок с двоеточием, дальше по строке на положение
    bill = "Законопроект о порядке дел:\n\nСуд решает единогласно.\nСовет голосует.\nАпелляция — 72 часа."
    assert split_provisions(bill) == ("Законопроект о порядке дел", ["Суд решает единогласно.", "Совет голосует.", "Апелляция — 72 часа."])
    assert split_provisions("Закон о роли X\n- раз\n- два\n  продолжение") == ("Закон о роли X", ["раз", "два продолжение"])
    # заголовок без двоеточия и пояснение — не положения (решение по конкретному делу)
    assert split_provisions("Законопроект о лишении роли у X\nпотому что он нарушил ст. 16\nи вообще")[1] == []


def test_bill_without_numbers_is_published_as_law_article():
    async def body():
        office, bots = make_office()
        channel = bots["elder"].ch("law_judicial_precedents")
        case = await decided_case(text="Законопроект о порядке дел:\nСуд решает единогласно.\nСовет голосует.")
        assert await office.precedents.publish(case, court_svc.APPROVED, await court_svc.get_votes(case.id))
        text = channel.sent[-1].content
        assert "1) Суд решает единогласно." in text and "2) Совет голосует." in text
        assert (await precedent_svc.for_case(GUILD_ID, case.id)).kind == precedent_svc.LAW
    run_db(body)


def test_decision_precedent_format_and_numbering():
    async def body():
        office, bots = make_office()
        channel = bots["elder"].ch("law_judicial_precedents")
        await channel.send("**Статья №22. Законопроект о введении Гос. Службы**\n\n1) …")
        case = await case_svc.create_case(GUILD_ID, 3, 101, None, "Прошение о лишении роли «кгб» гражданина Minerea",
                                          "civil_initiative", decision="referendum_approved", reasoning="ст. 19")
        await case_svc.transition(case.id, case_svc.IN_COURT, event="sent_to_court", sent_to_court_at=utcnow())
        await court_svc.record_vote(GUILD_ID, case.id, 1, "yes", reasoning="Не противоречит ст. 16")
        await court_svc.record_vote(GUILD_ID, case.id, 2, "yes")
        await court_svc.finalize(case.id, court_svc.APPROVED)
        votes = await court_svc.get_votes(case.id)
        assert await office.precedents.publish(case, court_svc.APPROVED, votes) == 23
        assert await office.precedents.publish(case, court_svc.APPROVED, votes) is None  # не дублируется
        text = channel.sent[-1].content
        assert text.startswith("**Статья №23. Дело №1: Прошение о лишении роли «кгб» гражданина Minerea**")
        assert "1) Предмет:" in text and "2) Решение суда: одобрено." in text and "Не противоречит ст. 16" in text
        assert (await precedent_svc.for_case(GUILD_ID, case.id)).kind == precedent_svc.DECISION

        rejected_bill = await decided_case(court_svc.REJECTED, (("1", "no"), ("2", "no")), text="Законопроект: 1) отменить суд")
        assert await office.precedents.publish(rejected_bill, court_svc.REJECTED, await court_svc.get_votes(rejected_bill.id)) == 24
        assert "Решение суда: отклонено" in channel.sent[-1].content  # отклонённый законопроект — запись решения, не закон

        # «законопроект» о лишении роли без положений — запись решения, а не статья закона (как на реальном сервере)
        no_points = await decided_case(text="Законопроект — лишение роли «кгб» гражданина Minerea")
        assert await office.precedents.publish(no_points, court_svc.APPROVED, await court_svc.get_votes(no_points.id)) == 25
        assert channel.sent[-1].content.startswith("**Статья №25. Дело №")
        assert (await precedent_svc.for_case(GUILD_ID, no_points.id)).kind == precedent_svc.DECISION
    run_db(body)


def test_drafter_output_used_and_failures_fall_back():
    async def body():
        office, bots = make_office()
        channel = bots["elder"].ch("law_judicial_precedents")

        async def drafter(kind, case, outcome, votes, template):
            assert kind == precedent_svc.LAW and template.points == ["раз", "два"]
            return Draft("Закон о наблюдателях", ["Роль выдаёт суд.", "Прав модерации нет."])
        office.precedents.set_drafter(drafter)
        case = await decided_case(text="Законопроект о роли Наблюдатель: 1) раз; 2) два")
        assert await office.precedents.publish(case, court_svc.APPROVED, await court_svc.get_votes(case.id)) == 1
        assert channel.sent[-1].content.startswith("**Статья №1. Закон о наблюдателях**\n\n1) Роль выдаёт суд.\n2) Прав модерации нет.")
        assert "по делу №1" in channel.sent[-1].content  # подпись из шаблона сохраняется

        async def broken(*args):
            raise RuntimeError("модель недоступна")
        office.precedents.set_drafter(broken)
        other = await decided_case(text="Законопроект о роли DJ: 1) для музыкантов")
        assert await office.precedents.publish(other, court_svc.APPROVED, await court_svc.get_votes(other.id)) == 2
        assert channel.sent[-1].content.startswith("**Статья №2. Законопроект о роли DJ**")
    run_db(body)


def test_precedents_disabled_for_rejected():
    async def body():
        from tests.fakes import make_config
        office, bots = make_office(make_config(precedents={"include_rejected": False}))
        case = await decided_case(court_svc.REJECTED, (("1", "no"), ("2", "no")))
        assert await office.precedents.publish(case, court_svc.REJECTED, []) is None
        assert bots["elder"].ch("law_judicial_precedents").sent == []
    run_db(body)


def test_format_article():
    assert format_article(5, Draft("Название", ["а", "б"], "_подпись_")) == "**Статья №5. Название**\n\n1) а\n2) б\n\n_подпись_"
