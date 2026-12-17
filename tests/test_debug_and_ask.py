"""Debug records (what every agent was given, did and answered) and a sub-agent asking the agent that started it: the records
in the trace, over the wire, in the session, on the monitor and the console; the question, the answer and the limits."""
import asyncio, json
import pytest
from starlette.testclient import TestClient
from a2a.types import TaskState

import skills
from bootagents import monitor
from bootagents.lead import Lead
from bootagents.send import Send
from functions import guards, llm, session as session_module, task as task_module, tools, trace, vault
from functions.core.agent import Done, Job, Pause
from functions.core.llm_agent import LLMAgent
from functions.core.loop_agent import LoopAgent
from functions.core.repeat_agent import RepeatAgent
from functions.core.web_agent import WebAgent
from functions.request import Request
from functions.runs import Runs
from functions.serve import TaskStore, send_task
from functions.session import Session
from functions.task import Task

from test_agent import FakeLoop, FakeUp, call, text, tool_results, work


@pytest.fixture(autouse=True)
def area(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    monkeypatch.delenv("BOOTAGENTS_TRACE", raising=False)
    tools.ensure_loaded()
    skills.refresh()
    yield
    skills.refresh()


def job(role, task_text="do it", parent=None):
    return Job(Task("tid-1", task_text, role, parent_id=parent))


def model(monkeypatch, *turns):
    queue, seen = list(turns), []

    async def chat(role, messages, specs, brief="", skillset=None):
        seen.append(([dict(m) for m in messages], [s["name"] for s in specs]))
        return queue.pop(0)

    monkeypatch.setattr(llm, "chat", chat)
    return seen


# ---------------------------------------------------------------- the records

def test_records_are_collected_for_the_task_that_asked_and_hold_no_credential():
    held = vault.use_task_secrets({"some_key": "CANARY-7f3a9c2b"})
    records = []
    token = trace.use(records)
    try:
        assert trace.on()
        trace.write("r", "t", "tool", input={"v": "CANARY-7f3a9c2b"}, output="got CANARY-7f3a9c2b")
    finally:
        trace.reset(token)
        vault.reset_task_secrets(held)
    record = json.loads(records[0])
    assert (record["role"], record["task"], record["event"]) == ("r", "t", "tool")
    assert "CANARY" not in records[0] and "[secret:some_key]" in records[0]
    assert not trace.on()
    trace.write("r", "t", "tool")                       # nothing collects, nothing is written
    assert len(records) == 1


def test_a_debugged_task_records_what_went_to_the_model_once(monkeypatch):
    model(monkeypatch, call("note_list"), text("done"))
    monkeypatch.setenv("BOOTAGENTS_DB", "")
    made, up = job("archivist", "list them"), FakeUp()
    token = trace.use(made.records)
    try:
        assert asyncio.run(LLMAgent("archivist", 0).work(made, up)) == Done("done")
    finally:
        trace.reset(token)
    records = [json.loads(m.parts[0].text) for m in up.sent if task_module.DEBUG_KEY in m.metadata.fields]
    assert [r["event"] for r in records] == ["model_input", "model", "tool", "model_input", "model"]
    first, second = [r for r in records if r["event"] == "model_input"]
    assert first["messages"] == [{"role": "user", "content": "list them"}] and first["system"] and first["tools"]
    assert "system" not in second and "tools" not in second and len(second["messages"]) == 2     # only what is new


def test_the_task_store_keeps_no_debug_records():
    from a2a.helpers import new_text_message
    from a2a.types import Task as WireTask
    from a2a.server.context import ServerCallContext
    log, record = new_text_message("a log line"), new_text_message("{}")
    record.metadata.update({task_module.DEBUG_KEY: True})
    wire = WireTask(id="a", context_id="c", history=[log, record])
    asyncio.run(TaskStore().save(wire, ServerCallContext()))
    assert [m.parts[0].text for m in wire.history] == ["a log line"]


# ---------------------------------------------------------------- the session

def record(**more):
    return {"time": 1.0, "role": "lead", "task": "a", "event": "tool", "name": "note_list", "output": "[]", **more}


def test_the_session_keeps_the_records_and_the_page_only_counts_them(tmp_path):
    session = Session(tmp_path, "s")
    session.start("r1", "lead", "go", debug=True, guardrails={"read_only": True})
    session.debug("r1", record())
    session.debug("r1", record(event="result", text="# not a heading\n```"))
    session.finish("r1", "done")
    saved = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
    assert [r["event"] for r in next(s for s in saved["steps"] if s["type"] == "debug")["records"]] == ["tool", "result"]
    counted = next(s for s in session.snapshot()["steps"] if s["type"] == "debug")
    assert counted["count"] == 2 and "records" not in counted
    doc = session.markdown()
    assert "### Guardrails" in doc and "### Debug" in doc and "> \"name\"" not in doc and "note_list" in doc
    assert "\n# not a heading" not in doc
    again = Session(tmp_path, "other")
    again.open("s")
    assert again.find("r1", "debug")["records"][0]["name"] == "note_list"
    assert again.earlier() == ([("go", "done")], None)           # records are no part of what a later task is told


def test_records_are_only_kept_for_a_task_that_asked(tmp_path):
    session = Session(tmp_path, "s")
    session.start("r1", "lead", "go")
    session.debug("r1", record())
    assert [s["type"] for s in session.steps] == ["input", "log"]


def test_a_full_session_file_stops_taking_records_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(session_module, "DEBUG_ROOM", 4000)
    session = Session(tmp_path, "s")
    session.start("r1", "lead", "go", debug=True)
    for i in range(10):
        session.debug("r1", record(output="x" * 1000))
    step = session.find("r1", "debug")
    assert 0 < len(step["records"]) < 10 and step["full"]
    lines = [l["text"] for l in session.find("r1", "log")["lines"]]
    assert len(lines) == 1 and "not all stored" in lines[0]
    assert (tmp_path / "s.json").stat().st_size < 4000 + 2000


def test_a_run_sends_the_request_and_stores_the_records(monkeypatch):
    seen = {}

    async def fake(url, task_text, on_status=None, ask=None, brief="", service=None, skillset=None, request=None, on_debug=None):
        seen["request"] = request
        on_debug(record())
        return dict(state=TaskState.TASK_STATE_COMPLETED, artifacts=["ok"], text="", task_id="t")

    monkeypatch.setattr("functions.runs.send_task", fake)
    runs = Runs()

    async def go():
        run = runs.start("http://x", "lead", "go", debug=True, guardrails=guards.from_dict({"max_agents": 2}))
        await run.task
        return run

    run = asyncio.run(go())
    assert seen["request"].debug and seen["request"].guardrails.get("max_agents") == 2
    assert run.snapshot()["debug"] is True and run.snapshot()["guardrails"] == {"max_agents": 2}
    assert len(runs.session.find(run.id, "debug")["records"]) == 1


# ---------------------------------------------------------------- the monitor

def test_the_monitor_checks_the_request_and_serves_the_records(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "RUNS", Runs())
    monkeypatch.setattr(monitor, "agents", lambda: {5: {"role": "lead", "port": 5}})
    started = []
    monkeypatch.setattr(monitor.RUNS, "start", lambda *a: started.append(a) or type("R", (), {"id": "r1"})())
    with TestClient(monitor.app, base_url="http://127.0.0.1:9000") as client:
        send = lambda **more: client.post("/api/tasks", json={"port": 5, "text": "go", **more})
        assert send(debug="yes").status_code == 400
        assert send(guardrails={"no_such": True}).status_code == 400
        assert send(guardrails=["read_only"]).status_code == 400
        assert send(debug=True, guardrails={"read_only": True}).status_code == 201
        assert started[-1][5] is True and started[-1][6].get("read_only") is True
        assert client.get("/api/session/debug/latest").status_code == 404
        monitor.RUNS.session.start("r1", "lead", "go", debug=True)
        for i in range(3):
            monitor.RUNS.session.debug("r1", record(name=f"n{i}"))
        got = client.get("/api/session/debug/latest?from=1").json()
        assert got["id"] == "r1" and got["total"] == 3 and [r["name"] for r in got["records"]] == ["n1", "n2"]
        assert client.get("/api/session/debug/r1?from=x").status_code == 400
        assert client.get("/api/session/debug/nope").status_code == 404
        assert "debugview" in client.get("/debug").text
        counted = [s for s in client.get("/api/session").json()["steps"] if s["type"] == "debug"]
        assert counted[0]["count"] == 3


def test_the_console_takes_debug_and_guardrails(tmp_path):
    send = Send.from_argv(["http://127.0.0.1:1", "go", "--debug-file", str(tmp_path / "d.jsonl"), "--read-only",
                           "--max-agents", "0", "--deny-tool", "a", "--deny-tool", "b", "--deny-role", "critic"])
    assert send.request.debug and send.debug_file.endswith("d.jsonl")
    assert send.request.guardrails.to_dict() == {"deny_roles": ["critic"], "deny_tools": ["a", "b"], "max_agents": 0, "read_only": True}
    assert Send.from_argv(["http://127.0.0.1:1", "go"]).request.is_default
    assert Send.from_argv(["http://127.0.0.1:1", "go", "--debug"]).debug_file.startswith("debug-")
    with pytest.raises(SystemExit):
        Send.from_argv(["http://127.0.0.1:1", "go", "--max-tokens", "0"])


# ---------------------------------------------------------------- asking the caller

def names(agent, made):
    return [s["name"] for s in agent.tool_specs(made)]


def test_only_a_sub_agent_with_a_model_may_ask_its_caller():
    agent = LLMAgent("critic", 0)
    assert "ask_caller" in names(agent, job("critic", parent="p"))
    assert "ask_caller" not in names(agent, job("critic"))                 # its caller is the human: that is ask_user
    spent = job("critic", parent="p")
    spent.caller_asks = 3
    assert "ask_caller" not in names(agent, spent)


def test_a_web_role_that_reads_any_site_may_not_ask_its_caller():
    base = dict(description="d", use_when="u", avoid_when="a", asks_user="never", runnable="bootagents.web_worker:WebWorker",
                kind="web", input="i", output="o")
    skills.save_user(dict(base, name="anywhere", sites="*"), "Read.")
    skills.save_user(dict(base, name="here", sites="example.com"), "Read.")
    assert "ask_caller" not in names(WebAgent("anywhere", 0), job("anywhere", parent="p"))
    assert "ask_caller" in names(WebAgent("here", 0), job("here", parent="p"))


def test_the_question_pauses_the_task_and_the_answer_comes_back_as_the_result(monkeypatch):
    model(monkeypatch, call("ask_caller", question="which year?"), text("done"))
    agent, made = LLMAgent("critic", 0), job("critic", parent="p")
    assert work(agent, made) == Pause("which year?", ("caller", None))
    made.asking = ("caller", None)
    agent.deliver_answer(made, "2026")
    assert work(agent, made) == Done("done")
    assert tool_results(made)[0]["content"] == "2026" and made.caller_asks == 1


class Asking(FakeLoop):
    """Sub-agents that ask their caller before they finish."""
    async def start_round(self, job, up, call_id, subtasks):
        job.spawn_id, job.subtasks, job.results = call_id, subtasks, {}
        self.answers = []
        for s in subtasks:
            job.answers[s["role"]] = answer = asyncio.get_running_loop().create_future()
            job.events.put_nowait(("ask_caller", s["role"], f"{s['role']} wants to know"))
            answer.add_done_callback(lambda f, role=s["role"]: (self.answers.append((role, f.result())),
                                                                job.events.put_nowait(("done", role, f"result of {role}"))))


SPAWN = dict(subagents=[{"role": "critic", "task": "a"}, {"role": "analyst", "task": "b"}])


def test_a_parent_model_gets_each_question_and_answers_it(monkeypatch):
    seen = model(monkeypatch, call("spawn_subagents", **SPAWN), call("answer_subagent", role="critic", answer="blue"),
                 call("answer_subagent", role="analyst"), text("all done"))
    agent, made = Asking("lead", 0), job("lead")
    assert work(agent, made) == Done("all done")
    assert agent.answers == [("critic", "blue"), ("analyst", llm.NOTHING)]
    first, second, last = [r["content"] for r in tool_results(made)]
    assert first.startswith("[critic] asks you: critic wants to know") and second.startswith("[analyst] asks you:")
    assert "## critic\nresult of critic" in last and "## analyst" in last
    assert "answer_subagent" not in seen[0][1] and "answer_subagent" in seen[1][1]


def test_answering_questions_does_not_use_up_the_parent_steps(monkeypatch):
    model(monkeypatch, call("spawn_subagents", **SPAWN), call("answer_subagent", role="critic"),
          call("answer_subagent", role="analyst"), text("all done"))
    agent, made = Asking("lead", 0), job("lead")
    agent.max_steps = 2                                                        # one to spawn, one to answer the results
    assert work(agent, made) == Done("all done")


def test_an_answer_for_someone_who_did_not_ask_is_refused(monkeypatch):
    model(monkeypatch, call("spawn_subagents", **SPAWN), call("answer_subagent", role="analyst", answer="x"),
          call("answer_subagent", role="critic", answer="y"), call("answer_subagent", role="analyst", answer="z"), text("done"))
    agent, made = Asking("lead", 0), job("lead")
    work(agent, made)
    assert tool_results(made)[1]["is_error"] and agent.answers == [("critic", "y"), ("analyst", "z")]


def test_a_model_that_will_not_answer_is_reminded_once_and_then_the_round_is_collected(monkeypatch):
    seen = model(monkeypatch, call("spawn_subagents", **SPAWN), text("I am done"), text("I am done"), text("with everything"))
    agent, made = Asking("lead", 0), job("lead")
    assert work(agent, made) == Done("with everything")
    assert agent.answers == [("critic", llm.NOTHING), ("analyst", llm.NOTHING)]
    assert "still waiting" in seen[2][0][-1]["content"]
    assert "Your sub-agents have answered" in seen[3][0][-1]["content"] and "result of analyst" in seen[3][0][-1]["content"]


def test_no_new_sub_agents_while_a_question_is_open(monkeypatch):
    model(monkeypatch, call("spawn_subagents", **SPAWN), call("spawn_subagents", **SPAWN),
          call("answer_subagent", role="critic"), call("answer_subagent", role="analyst"), text("done"))
    agent, made = Asking("lead", 0), job("lead")
    work(agent, made)
    assert tool_results(made)[1]["is_error"] and "still working" in tool_results(made)[1]["content"]


def test_a_repeat_agent_passes_a_question_up_and_answers_nothing_at_the_top():
    role = next(n for n, s in skills.load().items() if s.kind == "repeat")
    agent = RepeatAgent(role, 0)

    async def go(parent):
        made = job(role, parent=parent)
        made.answers["critic"] = asyncio.get_running_loop().create_future()
        out = await agent.caller_question(made, FakeUp(), "critic", "why?")
        return out, made

    out, _ = asyncio.run(go("p"))
    assert out == Pause("[critic] asks: why?", ("child_caller", "critic"))
    out, made = asyncio.run(go(None))
    assert out is None


def test_the_answers_are_never_shrunk_out_of_the_history():
    from functions import history
    assert {"ask_caller", "answer_subagent", "ask_user", "spawn_subagents"} <= set(history.EXEMPT)


# ---------------------------------------------------------------- real processes, offline stand-in

def test_a_real_tree_sends_records_and_answers_its_sub_agents(tmp_path, monkeypatch):
    from functions.core.agent import wait_for_card
    from functions.core.runnable import free_port
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    port = free_port()
    proc = Lead.popen("lead", port)
    lines, records, asked = [], [], []
    task_text = "Review it and then polish it [delegate: check {ask-caller: how strict?} | tone] {answer-caller: very}"

    async def go():
        await wait_for_card(port, proc)

        async def ask(question):
            asked.append(question)
            return "yes"

        return await send_task(f"http://127.0.0.1:{port}", task_text, on_status=lambda s, t: lines.append(t), ask=ask,
                               request=Request(debug=True), on_debug=records.append)

    try:
        out = asyncio.run(asyncio.wait_for(go(), 150))
    finally:
        proc.terminate(); proc.wait(timeout=10)
    assert out["state"] == TaskState.TASK_STATE_COMPLETED, out["text"]
    assert not asked                                                        # no question reached the human
    assert any("asks its caller: how strict?" in l for l in lines) and any("answered" in l for l in lines)
    assert any("caller said: 'very'" in a for a in out["artifacts"])
    roles = {r["role"] for r in records}
    assert "lead" in roles and len(roles) > 1
    assert {"task", "model_input", "model", "question", "answer", "result"} <= {r["event"] for r in records}
    assert not any('"event"' in l for l in lines)                          # records are never log lines
