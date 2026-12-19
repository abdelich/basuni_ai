"""Старейшина по запросу канцелярии: голос вместо отсутствующих, апелляция (агент подменён — модель не вызывается)."""
from datetime import timedelta
from pathlib import Path

from src.core.db import utcnow
from src.roles.elder.decisions import ElderDecisions
from src.services import appeals as appeals_svc
from src.services import cases as case_svc
from src.services import council as council_svc
from src.services import court as court_svc
from tests.fakes import CH, GUILD_ID, make_office, run_db

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"


class ScriptedAgent:
    """Вместо модели: вызывает обязательный инструмент с заранее заданными аргументами."""

    def __init__(self, tools, answers, seen):
        self.tools = {t.name: t for t in tools}
        self.answers = answers
        self.seen = seen

    async def run(self, messages, *, force_tool=None, finish_tool=None):
        name = force_tool or finish_tool
        self.seen.append((name, list(self.tools), messages[-1]["content"]))
        await self.tools[name].execute(**self.answers[name])


def elder_with_script(answers):
    office, bots = make_office()
    bot = bots["elder"]
    seen: list = []
    bot.load_prompt = lambda name: (PROMPTS / name).read_text(encoding="utf-8")
    bot.load_system_prompt = lambda: "SYSTEM"
    bot.make_agent = lambda system, tools, **kw: ScriptedAgent(tools, answers, seen)

    async def law_text(guild_id):
        return "ЗАКОН"

    async def wait_until_ready():
        return None
    bot.law_text = law_text
    bot.wait_until_ready = wait_until_ready
    return office, bot, ElderDecisions(bot), seen


async def case_in_court(office, text="Законопроект о роли Наблюдатель"):
    case = await case_svc.create_case(GUILD_ID, 3, 101, None, text, "bill", decision="referendum_approved", reasoning="ст. 19")
    assert await office.court.send_to_court(case)
    return await case_svc.get_case_by_id(case.id)


def test_elder_court_vote_only_after_deadline():
    async def body():
        office, bot, decisions, seen = elder_with_script({"cast_vote": {"vote": "yes", "reasoning": "Не противоречит ст. 19"}})
        case = await case_in_court(office)
        await court_svc.record_vote(GUILD_ID, case.id, 1, "yes")
        await decisions.on_vote_requested(GUILD_ID, "court", case.id)
        assert seen == []  # срок не истёк — модель не спрашиваем

        await case_svc.update_case(case.id, sent_to_court_at=utcnow() - timedelta(hours=17))
        await decisions.on_vote_requested(GUILD_ID, "court", case.id)
        assert seen and seen[0][0] == "cast_vote" and "СРОК ИСТЁК" in seen[0][2]
        fresh = await case_svc.get_case_by_id(case.id)
        assert fresh.court_result == court_svc.APPROVED
        assert "вместо отсутствующего судьи" in bot.ch("court_inbox").sent[-1].content
    run_db(body)


def test_elder_council_vote_fills_seats():
    async def body():
        office, bot, decisions, seen = elder_with_script({"cast_vote": {"vote": "no", "reasoning": "Нарушает ст. 3"}})
        case = await office.council.open_case(GUILD_ID, "elder_human", CH["council_inbox"], 77, "Забанить всех")
        await office.council.record_member_vote(GUILD_ID, case.id, 1, "yes", "за")
        await council_svc.update_case(case.id, deadline_at=utcnow() - timedelta(minutes=1))
        await decisions.on_vote_requested(GUILD_ID, "council", case.id)
        assert "СОВЕТ" in seen[0][2]
        assert (await council_svc.get_case(case.id)).status == council_svc.REJECTED
    run_db(body)


def test_elder_decides_appeal_with_facts():
    async def body():
        office, bot, decisions, seen = elder_with_script(
            {"decide_appeal": {"decision": "confirm_process", "reasoning": "Срок и кворум соблюдены"}})
        case = await case_in_court(office)
        for judge in (1, 2):
            await court_svc.record_vote(GUILD_ID, case.id, judge, "no")
        await office.court.evaluate(GUILD_ID, case.id)
        await office.appeals.file(GUILD_ID, "1", 3, "Суд рассмотрел дело с нарушением срока")
        appeal = await appeals_svc.appeal_for_case(case.id)
        await decisions.on_appeal(GUILD_ID, appeal.id)
        name, tools, prompt = seen[0]
        assert name == "decide_appeal" and tools == ["decide_appeal"]
        assert '"decided_in_time": true' in prompt and "send_to_council" not in prompt.split("Допустимые решения сейчас:")[1]
        decided = await appeals_svc.get_appeal(appeal.id)
        assert decided.decision == "confirm_process"
        assert "по апелляции" in bot.ch("elder_decisions").sent[-1].content
    run_db(body)


def test_judge_drafts_law_precedent():
    import asyncio
    from types import SimpleNamespace

    from src.office.precedents import Draft
    from src.roles.judge.bot import JudgeBot

    seen = []

    def make_agent(system, tools, **kw):
        assert "Секретарь суда" in system and [t.name for t in tools] == ["draft_law"]
        return ScriptedAgent(tools, {"draft_law": {"title": "Закон о наблюдателях", "provisions": ["Роль выдаёт суд.", ""]}}, seen)

    async def law_text(guild_id):
        return "ЗАКОН"
    fake = SimpleNamespace(role_key="judge", make_agent=make_agent, law_text=law_text,
                           load_prompt=lambda name: (PROMPTS / name).read_text(encoding="utf-8"))
    case = SimpleNamespace(guild_case_number=4, id=4, guild_id=GUILD_ID, case_type="bill",
                           initial_content="Законопроект о наблюдателях: 1) роль выдаёт суд")
    vote = SimpleNamespace(vote="yes", reasoning="ст. 2")
    draft = asyncio.run(JudgeBot.draft_precedent(fake, "law", case, "approved", [vote], Draft("t", ["x"], "_подпись_")))
    assert draft == Draft("Закон о наблюдателях", ["Роль выдаёт суд."], "_подпись_")
    assert "Дело №4" in seen[0][2]
