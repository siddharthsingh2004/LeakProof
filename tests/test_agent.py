import asyncio
from types import SimpleNamespace as NS

from leakroom import agent
from leakroom.session import Session


def fake_response(content=None, tool=False):
    call = NS(id="c1", function=NS(name="budget_summary", arguments="{}")) if tool else None
    msg = NS(content=content, tool_calls=[call] if call else None,
             model_dump=lambda: {"role": "assistant", "content": content, "tool_calls": None})
    return NS(choices=[NS(message=msg)], usage=NS(prompt_tokens=10, completion_tokens=5))


def test_round_cap_still_produces_an_answer(monkeypatch):
    s = Session(); s.load_sample()
    calls = []

    async def fake(messages, tools=None):
        calls.append(tools is not None)
        return fake_response("Here is what I found.") if tools is None else fake_response(tool=True)

    monkeypatch.setattr(agent, "call_model", fake)
    text, log, usage = asyncio.run(agent.chat_turn(s, [{"role": "user", "content": "hi"}]))
    assert text == "Here is what I found."
    assert len(log) == agent.MAX_ROUNDS and calls[-1] is False       # last call had no tools
    assert usage["model_calls"] == agent.MAX_ROUNDS + 1


def test_system_prompt_gives_python_computed_totals():
    s = Session(); s.load_sample()
    p = agent.system_prompt(s)
    assert "SAMPLE data" in p and "$244.00" in p                       # Riley 64 + Sam 180, summed by Python
    assert "No data uploaded yet" in agent.system_prompt(Session())
