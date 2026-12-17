"""Keeping the tokens down: the prompt cache marks, shrinking old tool results, capping sub-agent results, the cache counts."""
import asyncio
import json
from types import SimpleNamespace

from functions import history, llm
from functions.tokens import Ledger, Tokens


def result(call_id, text, error=False):
    block = {"type": "tool_result", "tool_use_id": call_id, "content": text}
    if error: block["is_error"] = True
    return {"role": "user", "content": [block]}


def call(call_id, name):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": name, "input": {}}]}


def conversation(*pairs):
    """task, then (tool name, result text) pairs as the model and the agent would have built them."""
    messages = [{"role": "user", "content": "the task"}]
    for i, (name, text) in enumerate(pairs):
        messages += [call(f"c{i}", name), result(f"c{i}", text)]
    return messages


def results_of(messages):
    return [m["content"][0]["content"] for m in messages if m["role"] == "user" and isinstance(m["content"], list)]


# ---------------------------------------------------------------- step 3: old tool results become stubs

def test_old_long_results_become_stubs_and_the_newest_stay_whole():
    page = "x" * 5000
    messages = conversation(("web_fetch", page), ("web_fetch", page), ("web_fetch", page), ("web_fetch", page))
    dropped = history.shrink(messages, min_gain=0)
    texts = results_of(messages)
    assert [len(x) > 4000 for x in texts] == [False, True, True, True]                     # the last three are whole
    assert texts[0].startswith("x" * history.HEAD) and "4,500 more characters" in texts[0] and "call the tool again" in texts[0]
    assert dropped == 5000 - len(texts[0])
    assert history.shrink(messages, min_gain=0) == 0                                                   # a stub is not shrunk again


def test_short_results_errors_answers_and_the_sub_agents_reports_are_never_shrunk():
    long = "y" * 5000
    messages = conversation(("spawn_subagents", long), ("ask_user", long), ("web_fetch", "short"), ("web_fetch", long),
                            ("web_fetch", long), ("web_fetch", long))
    messages[8]["content"][0]["is_error"] = True                                          # the fourth call's result is an error
    history.shrink(messages, min_gain=0)
    texts = results_of(messages)
    assert texts[0] == long and texts[1] == long and texts[2] == "short" and texts[3] == long      # spawn, ask, short, error: whole
    assert all(len(x) > 4000 for x in texts[4:])                                                   # (the newest are whole)


def test_shrinking_only_changes_the_older_end_so_the_cached_start_stays_the_same():
    messages = conversation(*[("web_fetch", f"{i}" * 3000) for i in range(6)])
    history.shrink(messages, min_gain=0)
    start = json.dumps(messages[:5])
    messages += [call("c9", "web_fetch"), result("c9", "z" * 3000)]
    history.shrink(messages, min_gain=0)
    assert json.dumps(messages[:5]) == start                                               # what was shrunk before is not touched again
    assert len(messages[-1]["content"][0]["content"]) == 3000                              # the newest is whole


def test_an_llm_agent_shrinks_the_history_it_keeps(monkeypatch):
    from functions import tools
    from functions.core.agent import Done, Job
    from functions.core.llm_agent import LLMAgent
    from functions.task import Task
    import skills
    turns = iter([llm._call_turn("web_fetch", {"url": f"https://e.com/{i}"}) for i in range(4)] + [llm._text_turn("done")])
    seen = []
    async def chat(role, messages, tools_, brief="", **kw):
        seen.append(json.dumps(messages))
        return next(turns)
    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setitem(tools._REGISTRY, "web_fetch", tools.Tool("web_fetch", "d", {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
                                                                 lambda **a: "p" * 4000, ()))
    monkeypatch.setattr(skills, "get", lambda name: SimpleNamespace(tools=("web_fetch",), mcp=(), instructions="x", output="o", returns="text", max_result_tokens=0, kind="llm", name=name, keep_tools=None,
                                                                   asks_user="never"))
    agent = LLMAgent("critic", 9400)
    agent.max_steps = 10
    job = Job(Task("t1", "read them", "critic", 0, 5, None, "", "", None))
    class Up:
        async def update_status(self, *a, **k): pass
        async def add_artifact(self, *a, **k): pass
    assert isinstance(asyncio.run(agent.work(job, Up())), Done)
    assert seen[-1].count("p" * 4000) == 4 and "more characters of this result were dropped" not in seen[-1]       # short history: nothing shrunk, the cache pays


def test_a_history_is_shrunk_only_when_a_lot_would_go_so_the_cache_is_not_broken_at_every_step():
    messages = conversation(*[("web_fetch", "w" * 6000) for _ in range(6)])               # 3 old results: 17,000 characters would go
    before = json.dumps(messages)
    assert history.shrink(messages) == 0 and json.dumps(messages) == before                # under MIN_GAIN: not touched
    big = conversation(*[("web_fetch", "w" * 6000) for _ in range(16)])                    # 13 old results: about 71,000 would go
    assert history.shrink(big) > history.MIN_GAIN and sum("more characters of this result" in x for x in results_of(big)) == 13


# ---------------------------------------------------------------- step 4: what sub-agents return to the lead

def test_a_sub_agent_result_is_never_shortened_when_the_history_is_shrunk():
    long = "a" * 100_000 + "TAIL"                                    # (test_results covers the way up to the lead)
    messages = conversation(("spawn_subagents", long), *[("web_fetch", "w" * 6000) for _ in range(16)])
    assert history.shrink(messages) and results_of(messages)[0] == long


# ---------------------------------------------------------------- step 2: the prompt cache

def test_the_history_is_sent_with_a_cache_mark_on_its_last_block_and_the_agents_own_is_not_changed():
    first = [{"role": "user", "content": "task"}]
    view = llm.cached_view(first)
    assert view[-1]["content"] == [{"type": "text", "text": "task", "cache_control": {"type": "ephemeral"}}] and first[-1]["content"] == "task"
    longer = conversation(("web_fetch", "r1"), ("web_fetch", "r2"))
    view = llm.cached_view(longer)
    assert view[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"} and "cache_control" not in json.dumps(longer)
    assert all("cache_control" not in json.dumps(m) for m in view[:-1])                      # only one mark in the history
    assert llm.cached_view([]) == []


def live(monkeypatch, usage):
    sent = {}
    async def create(**kw):
        sent.update(kw)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="hi")], usage=usage)
    async def client(key=""): return SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(llm, "LIVE", True); monkeypatch.setattr(llm, "_client", client)
    return sent


def test_a_live_call_marks_the_system_prompt_and_history_and_counts_what_the_cache_gave(monkeypatch):
    usage = SimpleNamespace(input_tokens=20, output_tokens=5, cache_creation_input_tokens=300, cache_read_input_tokens=3000)
    sent = live(monkeypatch, usage)
    monkeypatch.setattr(llm, "CACHE", True)
    turn = asyncio.run(llm.chat("critic", [{"role": "user", "content": "hello"}], []))
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"} and "critic" in sent["system"][0]["text"].lower()
    assert sent["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert turn.usage == Tokens(3320, 5, 1, cache_read=3000, cache_write=300)
    assert set(turn.parts) == {"system", "tools", "history", "tool results"}


def test_the_cache_can_be_switched_off(monkeypatch):
    sent = live(monkeypatch, SimpleNamespace(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0))
    monkeypatch.setattr(llm, "CACHE", False)
    asyncio.run(llm.chat("critic", [{"role": "user", "content": "hello"}], []))
    assert isinstance(sent["system"], str) and sent["messages"] == [{"role": "user", "content": "hello"}]


def test_cache_counts_add_up_travel_and_show():
    a, b = Tokens(100, 10, 1, cache_read=60), Tokens(50, 5, 1, cache_write=20)
    assert (a + b) == Tokens(150, 15, 2, cache_read=60, cache_write=20)
    ledger = Ledger(); ledger.add("lead", a); ledger.add("lead", b)
    d = ledger.to_dict()
    assert d["cache_read"] == 60 and d["cache_write"] == 20 and d["by_role"]["lead"]["cache_read"] == 60
    other = Ledger(); other.merge(d)
    assert other.total == a + b
    assert "cache_read" not in Tokens(5, 5, 1).to_dict()                                     # nothing cached: the form is unchanged
    from functions import tokens
    assert "60 of the input read from the cache" in tokens.describe(d)


# ---------------------------------------------------------------- step 1: where the input went

def test_the_input_is_split_by_where_it_came_from():
    messages = conversation(("web_fetch", "p" * 4000))
    parts = llm.input_parts("s" * 400, [{"name": "t"}], messages)
    assert parts["system"] == 100 and parts["tool results"] == 1000 and parts["tools"] > 0 and parts["history"] > 0


def test_a_live_call_gets_a_log_line_that_says_where_the_tokens_went():
    from functions.core.llm_agent import LLMAgent
    turn = llm.Turn("", [], [], Tokens(4210, 120, 1, cache_read=3800), {"system": 3800, "tools": 900, "history": 100, "tool results": 1500})
    line = LLMAgent.token_line(turn)
    assert "in 4,210, 3,800 cached, out 120" in line and "system 3,800" in line and "tool results 1,500" in line
