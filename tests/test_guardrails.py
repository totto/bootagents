"""Guardrails (functions.guards): the values only get tighter, every agent class enforces its own or says why it cannot be
concerned, a role cannot be written against its own, and sub-agents are held by what holds their parent."""
import asyncio, json, time
import pytest

import skills
from functions import guards, llm, properties as P, request as requests, skillset as ss, sql, task as task_module, tokens, tools
from functions.core.agent import Done, Job
from functions.core.llm_agent import LLMAgent
from functions.core.loop_agent import LoopAgent
from functions.core.plain_agent import PlainAgent
from functions.core.sql_agent import SQLAgent
from functions.core.web_agent import WebAgent
from functions.task import Task, with_request

from test_agent import FakeLoop, FakeUp, call, text, tool_results, work

KINDS = ("plain", "llm", "loop", "repeat", "sql", "web", "api", "files")
ROLE = {"description": "A role of a test.", "use_when": "tested", "avoid_when": "never", "asks_user": "never",
        "runnable": "bootagents.worker:Worker", "input": "a question", "output": "text"}


@pytest.fixture(autouse=True)
def area(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.setenv("BOOTAGENTS_DB", str(tmp_path / "notes.db"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    tools.ensure_loaded()
    skills.refresh()
    yield
    skills.refresh()


def job(role, text="do it", parent=None, budget=12, **held):
    """A job under the guardrails given, as Agent.execute sets it up."""
    request = requests.Request(guardrails=guards.from_dict(held))
    made = Job(Task("tid-1", text, role, budget=budget, parent_id=parent, request=request))
    made.role_guards = guards.of_role(skills.get(role))
    made.guards = guards.combine(made.role_guards, made.task_guards)
    made.left = made.guards.low("max_agents", made.left)
    return made


def names(agent, made):
    return [s["name"] for s in agent.tool_specs(made)]


def model(monkeypatch, *turns):
    """llm.chat answers with these turns; returns what it was called with: (messages, tool names, skillset)."""
    queue, seen = list(turns), []

    async def chat(role, messages, specs, brief="", skillset=None):
        seen.append(([dict(m) for m in messages], [s["name"] for s in specs], skillset))
        return queue.pop(0)

    monkeypatch.setattr(llm, "chat", chat)
    return seen


# ---------------------------------------------------------------- the values

def test_values_are_checked_by_their_form():
    held = guards.from_dict({"read_only": True, "max_tokens": 500, "deny_tools": ["note_add"], "sites": ["example.com"]})
    assert held.get("read_only") is True and held.get("max_tokens") == 500
    assert held.get("deny_tools") == frozenset({"note_add"}) and held.get("sites") == (("example.com",),)
    assert guards.from_dict(held.to_dict()) == held                                  # what it writes, it reads back
    assert guards.from_dict({"read_only": False, "deny_tools": []}) == guards.NONE   # says nothing
    for bad in ({"no_such": 1}, {"read_only": "yes"}, {"max_tokens": 0}, {"max_tokens": "5"}, {"max_tokens": True},
                {"deny_tools": "note_add"}, {"deny_tools": ["a b"]}, {"table": []}, {"sites": []}, ["read_only"]):
        with pytest.raises(ValueError):
            guards.from_dict(bad)


def test_two_sets_together_are_never_looser_than_either():
    a = guards.from_dict({"read_only": True, "max_tokens": 500, "deny_tools": ["a"], "table": ["x", "y"], "sites": ["one.org"]})
    b = guards.from_dict({"max_tokens": 900, "deny_tools": ["b"], "table": ["y", "z"], "sites": ["two.org"], "max_agents": 0})
    both = guards.combine(a, b)
    assert both.get("read_only") is True and both.get("max_tokens") == 500 and both.get("max_agents") == 0
    assert both.get("deny_tools") == {"a", "b"} and both.get("table") == {"y"}
    assert both.get("sites") == (("one.org",), ("two.org",))                          # a host has to pass every list
    assert guards.combine(both, guards.NONE) == both == guards.combine(guards.NONE, both)
    assert guards.combine(b, a) .to_dict()["max_tokens"] == 500


def test_the_lower_of_a_limit_and_the_standard():
    held = guards.from_dict({"max_agents": 0, "max_tokens": 50})
    assert held.low("max_agents", 12) == 0 and held.low("max_tokens", 10) == 10 and held.low("max_tokens", None) == 50
    assert guards.NONE.low("max_agents", 12) == 12


def test_a_request_travels_and_refuses_what_it_does_not_know():
    asked = requests.Request(True, guards.from_dict({"read_only": True}), 123.0)
    assert requests.from_wire(asked.to_wire()) == asked
    assert requests.Request().is_default and requests.Request().to_wire() == "{}"
    for bad in ('{"debug": 1}', '{"extra": true}', '[]', 'nonsense', '{"guardrails": {"no_such": true}}', '{"deadline": "soon"}'):
        with pytest.raises(ValueError):
            requests.from_wire(bad)


def test_max_seconds_counts_from_when_the_task_is_sent():
    asked = requests.Request(guardrails=guards.from_dict({"max_seconds": 60}))
    assert requests.started(asked, now=1000.0).deadline == 1060.0
    assert requests.started(requests.Request(), now=1000.0).deadline is None


def test_the_request_goes_in_the_message_metadata_and_back():
    from a2a.helpers import new_text_message
    plain = new_text_message("x", role=1)
    assert task_module.request_of(with_request(plain, requests.Request())) == requests.DEFAULT and not plain.metadata.fields
    sent = with_request(new_text_message("x", role=1), requests.Request(True))
    assert task_module.request_of(sent).debug is True
    sent.metadata.update({task_module.REQUEST_KEY: "{broken"})
    with pytest.raises(ValueError):
        task_module.request_of(sent)


# ---------------------------------------------------------------- built into the classes

@pytest.mark.parametrize("kind", KINDS)
def test_every_guardrail_is_enforced_by_the_class_or_has_a_reason_it_cannot_apply(kind):
    have, why = P.guards_of(P.DECLARATIONS[kind])
    enforced = {g.name for g in have}
    assert enforced | set(why) == set(P.ALL_GUARDS) and not enforced & set(why)
    assert all(why.values()) and {"max_seconds", "deny_roles"} <= enforced
    assert P.fixed_of(P.DECLARATIONS[kind])


def test_the_properties_document_lists_the_guardrails():
    doc = P.markdown()
    assert "## Guardrails" in doc and all(f"`{name}`" in doc for name in P.ALL_GUARDS)


def test_tools_say_whether_they_change_data_or_use_the_network():
    assert tools.get("note_add").writes and tools.get("note_update").writes
    assert not tools.get("note_search").writes and not tools.get("note_list").writes and not tools.get("note_add").network
    made = sql.make_tools(sql.SQLite("unused.db"))
    assert {n for n, t in made.items() if t.writes} == set(sql.WRITE_TOOLS)


# ---------------------------------------------------------------- the role's own

def test_a_role_states_its_own_guardrails():
    skills.save_user({**ROLE, "name": "careful", "read_only": "yes", "max_tokens": "5000", "max_steps": 3}, "Be careful.")
    held = guards.of_role(skills.get("careful"))
    assert held.to_dict() == {"max_steps": 3, "max_tokens": 5000, "read_only": True}


@pytest.mark.parametrize("fields, problem", [
    ({"read_only": "yes", "tools": "note_add"}, "note_add"),
    ({"read_only": "yes", "kind": "plain", "handler": "handlers.notes:note_add"}, "note_add"),
    ({"no_network": "yes", "kind": "web", "sites": "example.com", "runnable": "bootagents.web_worker:WebWorker"}, "network"),
    ({"read_only": "maybe"}, "read_only"),
    ({"max_tokens": "none"}, "max_tokens"),
    ({"kind": "plain", "handler": "handlers.notes:note_list", "max_tokens": 10}, "max_tokens"),
])
def test_a_role_cannot_be_written_against_its_guardrails(fields, problem):
    with pytest.raises(ValueError, match=problem):
        skills.save_user({**ROLE, "name": "wrong", **fields}, "x")


def test_a_skillset_role_may_only_tighten_a_guardrail():
    skills.save_user({**ROLE, "name": "careful", "read_only": "yes", "max_tokens": 5000}, "Be careful.")

    def narrowed(**changes):
        role = {"name": "stricter", "role": "careful", "description": "Stricter.", **changes}
        sk = ss.from_dict({"name": "work", "overlays": [role]}, files=True)
        with skills.view(sk.embedded):
            return guards.of_role(skills.get("stricter")).to_dict()

    assert narrowed(max_tokens=100, no_network="yes") == {"max_tokens": 100, "no_network": True, "read_only": True}
    for loosened in ({"max_tokens": 9000}, {"read_only": "no"}):
        with pytest.raises(ValueError):
            narrowed(**loosened)


def test_a_role_that_never_asks_is_not_given_ask_user():
    assert "ask_user" not in names(LLMAgent("note_editor", 0), job("note_editor"))
    assert "ask_user" in names(LLMAgent("critic", 0), job("critic")) or skills.get("critic").asks_user == "never"
    assert "ask_user" in names(LoopAgent("lead", 0), job("lead"))


# ---------------------------------------------------------------- the model agent

def test_read_only_hides_the_tool_and_refuses_it_when_the_model_names_it_anyway(monkeypatch):
    seen = model(monkeypatch, call("note_add", text="x"), text("done"))
    made = job("archivist", read_only=True)
    assert work(LLMAgent("archivist", 0), made) == Done("done")
    assert "note_add" not in seen[0][1]
    assert tool_results(made)[0]["is_error"] is True and "read_only (set by the task)" in tool_results(made)[0]["content"]


def test_a_denied_tool_is_not_run(monkeypatch):
    model(monkeypatch, call("note_add", text="x"), text("done"))
    made = job("archivist", deny_tools=["note_add"])
    work(LLMAgent("archivist", 0), made)
    assert "deny_tools" in tool_results(made)[0]["content"]


def test_no_questions_takes_the_ask_tool_away():
    agent = LoopAgent("lead", 0)
    assert "ask_user" not in names(agent, job("lead", no_questions=True))
    assert not agent.may_approve(job("lead", no_questions=True)) and agent.may_approve(job("lead"))


def test_no_questions_refuses_what_needs_an_approval(monkeypatch):
    agent = LLMAgent("critic", 0)
    made = job("critic", no_questions=True)
    write = tools.Tool("server__write", "writes", {"type": "object"}, lambda **kw: 1, approval=True, writes=True)
    out = asyncio.run(agent.run_remote(made, FakeUp(), write, llm._call_turn("server__write", {}).calls[0]))
    assert out.error and "no_questions" in out.text


def test_max_steps_and_max_tokens_stop_the_task(monkeypatch):
    model(monkeypatch, call("note_list"), call("note_list"), text("done"))
    with pytest.raises(RuntimeError, match="all 1 steps"):
        work(LLMAgent("archivist", 0), job("archivist", max_steps=1))
    model(monkeypatch, call("note_list"), text("done"))
    made = job("archivist", max_tokens=1)
    made.ledger.add("archivist", tokens.Tokens(input=10, output=10, calls=1))
    with pytest.raises(RuntimeError, match="max_tokens"):
        work(LLMAgent("archivist", 0), made)


def test_the_deadline_stops_the_task(monkeypatch):
    model(monkeypatch, text("done"))
    made = job("critic")
    made.deadline = time.time() - 1
    with pytest.raises(RuntimeError, match="max_seconds"):
        work(LLMAgent("critic", 0), made)


def test_a_denied_role_refuses_the_task_and_a_narrowed_copy_of_it_too():
    with pytest.raises(PermissionError, match="deny_roles"):
        LLMAgent("critic", 0).check_guards(job("critic", deny_roles=["critic"]))
    sk = ss.from_dict({"name": "work", "overlays": [{"name": "harsh", "role": "critic", "description": "Harsh."}]}, files=True)
    with skills.view(sk.embedded):
        assert guards.from_dict({"deny_roles": ["critic"]}).refuses_role(skills.get("harsh")) == "deny_roles"


# ---------------------------------------------------------------- delegation

def test_guardrails_limit_who_is_started_and_how_many(monkeypatch):
    agent = FakeLoop("lead", 0)
    assert "spawn_subagents" not in names(agent, job("lead", max_agents=0))
    assert "spawn_subagents" not in names(agent, job("lead", max_depth=0))
    assert "spawn_subagents" not in names(agent, job("lead", max_children=0))
    made = job("lead", deny_roles=["critic"])
    spec = next(s for s in agent.tool_specs(made) if s["name"] == "spawn_subagents")
    offered = spec["input_schema"]["properties"]["subagents"]["items"]["properties"]["role"]["enum"]
    assert "critic" not in offered and "analyst" in offered
    assert "deny_roles" in agent.refusal(made, [{"role": "critic", "task": "t"}])
    assert not agent.prompt_rules(made).allows_role("critic") and agent.prompt_rules(job("lead")) is None


def test_a_refused_role_goes_back_to_the_model_as_an_error(monkeypatch):
    seen = model(monkeypatch, call("spawn_subagents", subagents=[{"role": "critic", "task": "a"}]), text("done"))
    made = job("lead", deny_roles=["critic"])
    assert work(FakeLoop("lead", 0), made) == Done("done")
    assert tool_results(made)[0]["is_error"] and "deny_roles" in tool_results(made)[0]["content"]
    assert "critic [" not in llm.prompt_for("lead", [llm.spawn_tool()], "", seen[0][2])


def test_a_sub_agent_is_held_by_what_holds_its_parent(monkeypatch):
    skills.save_user({**ROLE, "name": "boss", "kind": "loop", "read_only": "yes", "max_tokens": 700}, "Delegate.")
    sent = []

    class Client:
        def send_message(self, request):
            sent.append(request.message)
            return None
        async def close(self): pass

    async def done(*a, **kw): return None
    async def connect(url): return Client()
    async def consume(stream, on_status=None, on_debug=None):
        return dict(state=llm_state.TASK_STATE_COMPLETED, artifacts=["ok"], text="", attachments=[], tokens=None, ask=None)

    from a2a.types import TaskState as llm_state
    monkeypatch.setattr("functions.core.loop_agent.wait_for_card", done)
    monkeypatch.setattr("functions.core.loop_agent.connect", connect)
    monkeypatch.setattr("functions.core.loop_agent.consume", consume)
    agent = LoopAgent("boss", 0)
    made = job("boss", deny_tools=["note_add"])
    made.deadline = time.time() + 100

    async def go():
        agent.child_port = lambda proc: asyncio.sleep(0, result=1)
        await agent.run_child(made, {"role": "critic", "task": "look"}, None)

    asyncio.run(go())
    got = task_module.request_of(sent[0])
    assert got.guardrails.to_dict() == {"deny_tools": ["note_add"], "max_tokens": 700, "read_only": True}
    assert got.deadline == pytest.approx(made.deadline)


# ---------------------------------------------------------------- the other classes

def test_a_plain_agent_refuses_a_function_that_writes_when_read_only():
    with pytest.raises(PermissionError, match="read_only"):
        PlainAgent("note_keeper", 0).check_guards(job("note_keeper", read_only=True))
    PlainAgent("note_finder", 0).check_guards(job("note_finder", read_only=True))
    PlainAgent("word_counter", 0).check_guards(job("word_counter", no_network=True))


def test_a_sql_agent_keeps_to_the_tables_and_writes_nothing_when_read_only():
    agent = SQLAgent("sql", 0)
    assert {n for n in names(agent, job("sql", read_only=True)) if n.startswith("sql_")} == {
        n for n in names(agent, job("sql")) if n.startswith("sql_")} - set(sql.WRITE_TOOLS)
    made = job("sql", table=["people"])
    assert agent.tables(made, skills.get("sql")) == ["people"] and agent.tables(job("sql"), skills.get("sql")) is None
    select = agent.tool_of(made, "sql_select")
    refused = asyncio.run(agent.run_tool(FakeUp(), select, llm._call_turn("sql_select", {"table": "other"}).calls[0]))
    assert refused.error and "other" in refused.text
    nothing = job("sql")                                         # two lists with no table in common leave none at all
    nothing.guards = guards.combine(guards.from_dict({"table": ["a"]}), guards.from_dict({"table": ["b"]}))
    with pytest.raises(PermissionError, match="table"):
        agent.check_guards(nothing)


def test_a_web_agent_reads_only_what_every_list_of_sites_allows():
    skills.save_user(dict(ROLE, name="reader", kind="web", sites="*", runnable="bootagents.web_worker:WebWorker"), "Read.")
    agent = WebAgent("reader", 0)
    made = job("reader", sites=["example.com"], no_network=False, max_requests=1)
    fetch = agent.tools_for(made)["web_fetch"]
    with pytest.raises(Exception, match="guardrails"):
        asyncio.run(tools.run(fetch, {"url": "https://other.org/"}))
    assert agent.tool_of(made, "web_fetch").network
    with pytest.raises(PermissionError, match="no_network"):
        agent.check_guards(job("reader", no_network=True))


def test_a_connector_is_left_with_fewer_operations_and_a_smaller_limit():
    from functions.core.file_agent import FileStoreAgent
    skills.save_user(dict({k: v for k, v in ROLE.items()}, name="shelf", kind="files", endpoint="@shelf_folder"), "Read files.")
    agent = FileStoreAgent("shelf", 0)
    made = job("shelf", operations=["list"], max_bytes=10, files=["*.md"])
    narrowed = agent.guarded(made, skills.get("shelf"))
    assert [o[0] if isinstance(o, tuple) else o for o in narrowed.operations] == ["list"]
    assert narrowed.max_bytes == 10 and narrowed.within[-1] == ("*.md",)
    with pytest.raises(PermissionError, match="operations"):
        agent.check_guards(job("shelf", operations=["delete"]))


# ---------------------------------------------------------------- real processes

def send(role, task_text, held, tmp_path, monkeypatch, runnable):
    """Start a real offline agent and send it a task with guardrails: the result."""
    from functions.core.agent import wait_for_card
    from functions.core.runnable import free_port
    from functions.serve import send_task
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    port = free_port()
    proc = runnable.popen(role, port)

    async def go():
        await wait_for_card(port, proc)
        return await send_task(f"http://127.0.0.1:{port}", task_text, request=requests.Request(guardrails=guards.from_dict(held)))

    try:
        return asyncio.run(asyncio.wait_for(go(), 90))
    finally:
        proc.terminate(); proc.wait(timeout=10)


def test_a_real_agent_refuses_a_task_its_guardrails_forbid(tmp_path, monkeypatch):
    from a2a.types import TaskState
    from bootagents.worker import Worker
    from handlers import notes
    out = send("note_keeper", "buy milk", {"read_only": True}, tmp_path, monkeypatch, Worker)
    assert out["state"] == TaskState.TASK_STATE_FAILED and "read_only" in out["text"]
    assert notes.note_list() == []
