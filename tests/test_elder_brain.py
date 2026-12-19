"""Старейшина как «мозг сервера»: статьи закона в коде, выдача ВНЖ по закону, сводка происходящего, разбор разговора."""
import json
from types import SimpleNamespace

from src.core.agent import Agent
from src.core.agent_ctx import AgentContext
from src.core.db import get_db
from src.core.law_index import find_articles, latest_articles, parse_articles
from src.office.situation import situation_block
from src.roles.elder.inbox import (
    action_mismatch,
    build_hints,
    handle_inbox_message,
    limit_info_tools,
    strip_boilerplate_closers,
)
from src.roles.elder.logic import asks_about_roles, resolve_choice, same_question, same_reply
from src.roles.elder.tools import make_elder_tools
from src.services import cases as case_svc
from tests.fakes import CH, GUILD_ID, ROLE, FakeMessage, make_config, make_office, run_db

LAW = """[ ЗАКОН И ПРЕЦЕДЕНТЫ СЕРВЕРА ]
=== База — #закон (id: 108) ===
(опубликовано 19.02.2026)
**👤 СТАТЬЯ 7. ГРАЖДАНСТВО И СТАТУСЫ**
    **3) ВНЖ предоставляется после фильтрации.**
    **5) ПМЖ даёт право обратиться в суд, к старейшинам, в прокуратуру.**

🛂 СТАТЬЯ 14. КОНТРОЛЬНО-ПРОПУСКНОЙ ПУНКТ (КПП)
    6) По итогам проверки КПП принимает решение: предоставить ВНЖ.

=== Судебные прецеденты — #прецеденты (id: 109) ===
Статья 19. "принятие старейшинами гражданских инициатив"
19.1 Старейшины имеют право получать от граждан с ПМЖ вопросы о передаче в суд
**Статья №23. Дело №1: ВНЖ через старейшин**

1) Предмет: при отсутствии инспектора КПП гражданин с ПМЖ может просить старейшин выдать ВНЖ.
2) Решение суда: одобрено.
**Статья №24. Дело №5: ВНЖ старейшинами без КПП**

1) Предмет: старейшины выдают ВНЖ всем желающим.
2) Решение суда: отклонено.

[ КАРТА ЗАКОНА ]
- Статья 99. Выдуманная статья из карты про ВНЖ и старейшин
"""


# ---------- статьи закона ----------

def test_parse_articles_reads_headings_and_skips_law_map():
    arts = parse_articles(LAW)
    assert [a.number for a in arts] == [7, 14, 19, 23, 24]  # «19.1» — пункт, не статья; карта закона не в счёт
    assert arts[0].title == "ГРАЖДАНСТВО И СТАТУСЫ"
    assert arts[3].mentions("ВНЖ", "старейшин") and not arts[3].rejected
    assert arts[4].rejected
    assert find_articles(LAW, "№23")[0].number == 23 and find_articles(LAW, "99") == []
    assert [a.number for a in latest_articles(LAW, 2)] == [23, 24]


# ---------- разговор: выбор варианта, вопросы о ролях, подсказки ----------

OPTIONS = ('Вот варианты:\n\n1. "Предлагаю убрать бота музыки из состава КГБ."\n\n'
           '2. "Считаю необходимым исключить бота."\n\nВыбирай')


def test_resolve_choice_understands_number_and_ordinal():
    assert resolve_choice("1", OPTIONS) == (1, "Предлагаю убрать бота музыки из состава КГБ.")
    assert resolve_choice("первый выбрал ебло ты говяжье", OPTIONS)[0] == 1
    assert resolve_choice("давай второй", OPTIONS)[0] == 2
    assert resolve_choice("3", OPTIONS) is None  # такого варианта нет
    assert resolve_choice("1", "Без вариантов.") is None
    assert resolve_choice("по статье 19.1", OPTIONS) is None


def test_roles_questions_and_hints():
    assert all(asks_about_roles(t) for t in ("кто еще есть тут ?", "какие еще роли есть ?", "а судьи кто ?", "кто сейчас прокурор"))
    assert not asks_about_roles("что значит недобросовестным ?")
    hints = build_hints("1", [{"role": "assistant", "content": OPTIONS}])
    assert any("вариант 1" in h and "убрать бота музыки" in h for h in hints)
    assert any("grant_vnj" in h for h in build_hints("выдай ВНЖ Васе", []))


def test_action_mismatch_catches_words_without_deeds():
    assert "reject_petition" in action_mismatch("Отклонено.", {})
    assert action_mismatch("Отклонено: дубликат по ст. 19.", {"petition_done": "отклонено"}) is None
    assert "accept_petition" in action_mismatch("Передал в суд, ждём.", {})
    assert "grant_vnj" in action_mismatch("ВНЖ выдан, поздравь его.", {}, "выдай ВНЖ Васе")
    assert action_mismatch("Ранее я выдал ВНЖ Васе.", {}, "что нового?") is None  # рассказ о прошлом
    assert action_mismatch("Как я уже говорил, заявку на это отклонено не было.", {}) is None
    assert action_mismatch("ВНЖ не выдан: в законе нет такой статьи.", {}, "выдай ВНЖ Васе") is None
    assert action_mismatch("Прокурор подчиняется суду (ст. 6).", {}) is None


def test_strip_closers_with_infinitive():
    assert strip_boilerplate_closers("Судьи: Камаро, Анна.\n\nЕсли есть вопросы к ним, можешь спрашивать!") == "Судьи: Камаро, Анна."
    assert strip_boilerplate_closers("Дело №1 в суде. Если есть идеи по формулировкам, можем обсудить!") == "Дело №1 в суде."


# ---------- выдача ВНЖ ----------

def vnj_tools(law=LAW, has_pmj=True):
    config = make_config(role_ids={**ROLE, "vnj": 301, "temporary": 302, "kpp": 304},
                         roles={"elder": {"vnj_blocked_roles": ["Z"], "decisions_channel_key": "elder_decisions"}})
    _, bots = make_office(config)
    bot = bots["elder"]

    async def law_text(gid):
        return law
    bot.law_text = law_text
    g = bot.guild
    g.add_role(301, "внж")
    g.add_role(302, "временный пропуск")
    g.add_role(303, "Z")
    g.add_role(304, "работник кпп")  # инспектора нет
    g.add_member(50, "Новичок", (302,))
    g.add_member(51, "Чужак", (302, 303))
    g.add_member(52, "Житель", (301,))
    ctx = AgentContext(guild_id=GUILD_ID, channel_ids={}, bot=bot, db_session_factory=get_db, extra={
        "mode": "inbox", "author_id": 3, "author_name": "Гражданин", "channel_id": CH["elder_inbox"], "thread_id": None,
        "message_id": 9, "message_content": "выдай ВНЖ Новичку", "author_has_pmj": has_pmj,
    })
    return bot, {t.name: t for t in make_elder_tools(ctx, mode="inbox")}


def test_grant_vnj_only_by_article_that_gives_elders_the_power():
    async def body():
        bot, tools = vnj_tools()
        member = bot.guild.get_member(50)
        # в ст. 7 есть и «ВНЖ», и «старейшинам», но в разных пунктах — права выдавать ВНЖ она не даёт
        assert "не даёт старейшинам" in await tools["grant_vnj"].execute(member="Новичок", article="7.3", reason="прошёл")
        assert "не даёт старейшинам" in await tools["grant_vnj"].execute(member="Новичок", article="24", reason="—")  # отклонено судом
        assert "нет" in await tools["grant_vnj"].execute(member="Новичок", article="99", reason="—")  # только в карте
        assert {r.id for r in member.roles} == {302}

        result = await tools["grant_vnj"].execute(member="<@50>", article="23", reason="КПП пуст, прошёл фильтрацию")
        assert "получил ВНЖ" in result
        assert {r.id for r in member.roles} == {301}  # ВНЖ выдан, временный пропуск снят
        post = bot.ch("elder_decisions").sent[-1].content
        assert "ВНЖ выдан" in post and "<@50>" in post and "<@3>" in post and "статья 23" in post
        assert "уже обработан" in await tools["grant_vnj"].execute(member="Новичок", article="23", reason="ещё раз")
    run_db(body)


def test_grant_vnj_refuses_without_pmj_or_for_blocked_and_existing_status():
    async def body():
        _, tools = vnj_tools(has_pmj=False)
        assert "только гражданин с ПМЖ" in await tools["grant_vnj"].execute(member="Новичок", article="23", reason="—")

        bot, tools = vnj_tools()
        assert "уже есть ВНЖ или ПМЖ" in await tools["grant_vnj"].execute(member="Житель", article="23", reason="—")
        assert "«Z»" in await tools["grant_vnj"].execute(member="Чужак", article="23", reason="—")
        assert 301 not in {r.id for r in bot.guild.get_member(51).roles}
    run_db(body)


# ---------- что происходит на сервере ----------

def test_situation_block_lists_cases_votes_and_new_articles():
    async def body():
        office, bots = make_office()
        bot = bots["elder"]
        case = await case_svc.create_case(GUILD_ID, 3, CH["elder_inbox"], None, "Убрать бота музыки из КГБ",
                                          "civil_initiative", decision="referendum_approved", reasoning="ст. 19")
        await office.court.send_to_court(case, actor_id=4242)
        text = await situation_block(bot, GUILD_ID, LAW)
        assert "[ ЧТО ПРОИСХОДИТ НА СЕРВЕРЕ ]" in text
        assert f"№{case_svc.case_number(case)}" in text and "в суде" in text and "Гражданин" in text
        assert "Убрать бота музыки" in text and "ст. 24" in text
    run_db(body)


# ---------- обращение целиком: структурированный ответ и проверки ----------

def _call(name, args, cid="c"):
    return SimpleNamespace(id=cid, function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)))


def _resp(*calls):
    msg = SimpleNamespace(content=None, tool_calls=list(calls) or None)
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


class _Client:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


def _inbox_bot(client):
    _, bots = make_office()
    bot = bots["elder"]

    async def law_text(gid):
        return LAW
    bot.law_text = law_text
    bot.load_system_prompt = lambda: "SYSTEM"
    bot.agent_context = lambda gid, extra: AgentContext(guild_id=gid, channel_ids={}, bot=bot, db_session_factory=get_db, extra=extra)
    bot.make_agent = lambda system, tools, **kw: Agent(
        system, tools, client=client, model="m", context_blocks=kw.get("context_blocks"), max_tool_rounds=kw.get("max_tool_rounds", 6),
        require_tool=kw.get("require_tool", False), parallel_tool_calls=kw.get("parallel_tool_calls"),
        force_finish=kw.get("force_finish"), name="elder")
    return bot


def _answer(reply, kind="reply", understood="понял"):
    return _resp(_call("answer", {"understood": understood, "basis": "ст. 6", "kind": kind, "reply": reply}))


def test_inbox_question_with_swearing_is_answered_not_emoji():
    async def body():
        client = _Client([_answer("Не марионетка: подчиняется суду, но дела возбуждает сам.", kind="insult_only")])
        bot = _inbox_bot(client)
        msg = FakeMessage("марионетка суда что ли ?", bot.guild.get_member(3), bot.ch("elder_inbox"))
        await handle_inbox_message(bot, msg)
        assert bot.ch("elder_inbox").sent[-1].content.startswith("Не марионетка")
        req = client.requests[0]
        assert req["tool_choice"] == "required" and req["parallel_tool_calls"] is False
        assert any("[ ЧТО ПРОИСХОДИТ НА СЕРВЕРЕ ]" in m["content"] for m in req["messages"] if m["role"] == "system")
    run_db(body)


def test_inbox_word_without_deed_is_sent_back_for_fix():
    async def body():
        client = _Client([_answer("Отклонено."), _answer("Не отклонено: суть ясна, оформляю заново — скажи «да».")])
        bot = _inbox_bot(client)
        msg = FakeMessage("первый выбрал", bot.guild.get_member(3), bot.ch("elder_inbox"))
        await handle_inbox_message(bot, msg)
        assert len(client.requests) == 2
        assert any("[СИСТЕМА]" in (m.get("content") or "") and "reject_petition" in m["content"]
                   for m in client.requests[1]["messages"] if m["role"] == "user")
        assert bot.ch("elder_inbox").sent[-1].content.startswith("Не отклонено")
        assert not bot.ch("elder_decisions").sent  # ничего не опубликовано
    run_db(body)


def test_roles_digest_answers_named_role_or_all():
    from src.core.discord_guild import roles_digest
    _, bots = make_office()
    g, config = bots["elder"].guild, make_config()
    judges = roles_digest(g, config, "а судьи кто ?")
    assert "Судья Анна" in judges and "Старейшина" not in judges
    everyone = roles_digest(g, config, "кто еще есть тут ?")
    assert everyone.startswith("Все роли сервера") and "«Совет» — 0: никого" in everyone
    hints = build_hints("кто еще есть тут ?", [], everyone)
    assert any("Судья Анна" in h for h in hints)


def test_repeats_and_info_cap():
    assert same_question("а кто судьи ?", "а судьи кто ?")
    assert not same_question("а судьи кто ?", "«А судьи кто?» — крылатое выражение из комедии Грибоедова «Горе от ума»")
    assert same_reply("Судьи на сервере: Камаро, Анна и судья робот 1.", "Судьи на сервере: Камаро, Анна и судья робот 1")
    assert not asks_about_roles("«А судьи кто?» — крылатое выражение")
    assert any("переспрашивает" in h for h in build_hints("а судьи кто ?", [{"role": "user", "content": "а кто судьи ?"}]))

    async def body():
        bot, tools = vnj_tools()
        state = {}
        capped = {t.name: t for t in limit_info_tools(list(tools.values()), state, limit=2)}
        assert "get_roles_and_members" not in capped and "get_current_time" not in capped and "accept_petition" in capped
        # имя с «украшением» находится и без него; бот тоже находится
        bot.guild.add_member(60, "fa͟budkl", (ROLE["pmj"],))
        assert "fa͟budkl" in await capped["get_member_roles"].execute(member_query="fabudkl")
        assert "Справок достаточно" in await capped["get_member_roles"].execute(member_query="Житель")  # второй раз за ход
        assert "Справок достаточно" in await capped["get_case"].execute(case_number="1")  # лимит на ход исчерпан
    run_db(body)


def test_short_demand_is_not_sent_to_prosecutor_and_refiling_is_questioned():
    async def body():
        bot, _ = vnj_tools()
        ctx = AgentContext(guild_id=GUILD_ID, channel_ids={}, bot=bot, db_session_factory=get_db, extra={
            "mode": "inbox", "author_id": 3, "channel_id": CH["elder_inbox"], "thread_id": None, "message_id": 9,
            "message_content": "нахуй с кгб его", "author_has_pmj": True})
        tools = {t.name: t for t in make_elder_tools(ctx, mode="inbox")}
        assert "мало сведений" in await tools["refer_to_prosecutor"].execute(summary="бот музыки в КГБ — нарушение")
        assert not bot.ch("prosecutor_inbox").sent

        first = await tools["accept_petition"].execute(case_type="civil_initiative", petition_text="Убрать бота музыки из КГБ",
                                                       reasoning="ст. 19")
        assert "дело №1" in first
        ctx.extra["state"].pop("petition_done")  # следующий ход того же гражданина
        warn = await tools["accept_petition"].execute(case_type="civil_initiative",
                                                      petition_text="Лишить бота Minerea роли в КГБ", reasoning="ст. 19")
        assert "Внимание" in warn and "дело №1" in warn
        again = await tools["accept_petition"].execute(case_type="civil_initiative",
                                                       petition_text="Лишить бота Minerea роли в КГБ", reasoning="ст. 19")
        assert "дело №2" in again  # подтвердил, что это другое требование
    run_db(body)


def test_vnj_article_condition_kpp_absent_is_checked_by_code():
    async def body():
        bot, tools = vnj_tools()
        bot.guild.add_member(70, "Инспектор", (304,))
        result = await tools["grant_vnj"].execute(member="Новичок", article="23", reason="прошёл")
        assert "Инспектор" in result and "не выдан" in result
        assert 301 not in {r.id for r in bot.guild.get_member(50).roles}
    run_db(body)


def test_process_question_gets_route_and_refusal_forces_answer():
    from src.roles.elder.logic import asks_about_process
    assert asks_about_process("как будет проходить процесс если я подам законопроект? совет что, просто исполняет?")
    hints = build_hints("совет что, просто исполняет?", [], route="[ ПУТЬ ДЕЛА ] совет голосует")
    assert any("совет голосует" in h for h in hints)

    async def body():
        # модель дважды лезет за одной справкой: после отказа следующий раунд — только answer
        client = _Client([_resp(_call("get_member_roles", {"member_query": "Анна"}, "a")),
                          _resp(_call("get_member_roles", {"member_query": "Борис"}, "b")),
                          _answer("Анна — судья.")])
        bot = _inbox_bot(client)
        await handle_inbox_message(bot, FakeMessage("а Анна вообще кто по жизни?", bot.guild.get_member(3), bot.ch("elder_inbox")))
        assert client.requests[1]["tool_choice"] == "required"
        assert client.requests[2]["tool_choice"] == {"type": "function", "function": {"name": "answer"}}
        assert bot.ch("elder_inbox").sent[-1].content == "Анна — судья."
    run_db(body)
