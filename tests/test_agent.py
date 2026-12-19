import asyncio
import json
from types import SimpleNamespace

from src.core.agent import Agent
from src.core.tools import Tool, build_parameters


def tool_call(name, args, cid="c1"):
    return SimpleNamespace(id=cid, function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)))


def response(content=None, calls=None):
    msg = SimpleNamespace(content=content, tool_calls=calls or None)
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=10, prompt_tokens_details=SimpleNamespace(cached_tokens=64))
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


def make_tool(log):
    async def cast_vote(vote, reasoning=""):
        log.append((vote, reasoning))
        return "записано"
    return Tool("cast_vote", "vote", build_parameters({"vote": ("string", "yes/no", ["yes", "no"]),
                                                      "reasoning": ("string", "why")}), cast_vote)


def test_force_tool_stops_after_call_and_orders_context():
    log = []
    client = FakeClient([response(calls=[tool_call("cast_vote", {"vote": "yes", "reasoning=": "ст. 1"})])])
    agent = Agent("SYSTEM", [make_tool(log)], client=client, model="m", context_blocks=["LAW", "", "BRIEF"], cache_key="k")
    result = asyncio.run(agent.run([{"role": "user", "content": "дело"}], force_tool="cast_vote"))

    assert log == [("yes", "ст. 1")]  # ключ "reasoning=" нормализован
    assert result.called("cast_vote") and len(client.requests) == 1
    req = client.requests[0]
    assert req["tool_choice"] == {"type": "function", "function": {"name": "cast_vote"}}
    assert [m["content"] for m in req["messages"][:3]] == ["SYSTEM", "LAW", "BRIEF"]  # стабильный префикс для кэша
    assert req["prompt_cache_key"] == "k"
    assert result.prompt_tokens == 100


def test_loop_until_text_and_tool_errors_are_reported():
    client = FakeClient([
        response(calls=[tool_call("unknown_tool", {}), tool_call("cast_vote", {"bad": 1}, cid="c2")]),
        response(content="Готово"),
    ])
    agent = Agent("S", [make_tool([])], client=client, model="m")
    result = asyncio.run(agent.run([{"role": "user", "content": "x"}]))
    assert result.reply == "Готово" and result.ok
    outputs = [c.result for c in result.calls]
    assert outputs[0].startswith("Неизвестный инструмент")
    assert outputs[1].startswith("Ошибка: неверные аргументы")
    assert client.requests[1]["tool_choice"] == "auto"


def test_tool_priority_and_stop_after():
    order = []

    def t(name):
        async def run(**_):
            order.append(name)
            return "ok"
        return Tool(name, "", {}, run)

    client = FakeClient([response(calls=[tool_call("add_role_to_member", {}, "a"), tool_call("remove_role_from_member", {}, "b"),
                                         tool_call("post_to_execution_blog", {}, "c")])])
    agent = Agent("S", [t("add_role_to_member"), t("remove_role_from_member"), t("post_to_execution_blog")], client=client,
                  model="m", tool_priority=("remove_role_from_member", "add_role_to_member"),
                  stop_after_tools={"post_to_execution_blog"})
    result = asyncio.run(agent.run([{"role": "user", "content": "x"}]))
    assert order == ["remove_role_from_member", "add_role_to_member", "post_to_execution_blog"]
    assert result.reply == "Исполнение завершено." and len(client.requests) == 1


def test_no_api_key():
    result = asyncio.run(Agent("S", [], api_key=None).run([{"role": "user", "content": "x"}]))
    assert not result.ok
