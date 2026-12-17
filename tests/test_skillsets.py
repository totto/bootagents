"""Skillsets: the file format and the data form, the rules (allow, refuse, limits), the stored files, the session's snapshot,
the message metadata, the enforcement at each place an agent decides something, and the monitor's routes."""
import asyncio, json
from types import SimpleNamespace
import pytest
from a2a.helpers import new_text_message
from a2a.types import TaskState
from starlette.testclient import TestClient
import skills
from bootagents import monitor
from functions import guards, llm, skillset as ss
from functions.core.agent import Agent
from functions.core.llm_agent import LLMAgent
from functions.core.loop_agent import LoopAgent
from functions.runs import Runs
from functions.session import Session
from functions.task import SKILLSET_KEY, Task, skillset_of, with_skillset

LOCAL = "http://127.0.0.1:9000"
READONLY = ss.Skillset(name="ro", description="read only", roles=frozenset({"researcher", "critic"}),
                       deny_tools=frozenset({"note_add"}), credentials=frozenset(), max_depth=1, max_children=1, max_tokens=5000,
                       text="Cite a source for every claim.")


@pytest.fixture(autouse=True)
def work_area(tmp_path, monkeypatch):
    """Every test has its own work area (and no stack-wide skillset)."""
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    skills.refresh()


# ---------------------------------------------------------------- the model

def test_the_default_skillset_allows_everything_and_is_open():
    d = ss.builtin()[ss.DEFAULT]
    assert d.is_open and d.allows_role("anything") and d.allows_tool("x") and d.allows_credential("y")
    assert d.limit("max_depth", 2) == 2


def test_a_skillset_allows_and_refuses_by_name():
    assert READONLY.allows_role("critic") and READONLY.allows_role("critic_2")        # the copies of one spawn call
    assert not READONLY.allows_role("analyst") and not READONLY.allows_role("analyst_2")
    assert not READONLY.allows_tool("note_add") and READONLY.allows_tool("word_stats")
    assert not READONLY.allows_credential("brave_api_key")                             # an empty list allows none
    both = ss.Skillset(name="b", roles=frozenset({"a", "b"}), deny_roles=frozenset({"b"}))
    assert both.allows_role("a") and not both.allows_role("b")                         # a refusal wins over an allowance
    assert not READONLY.is_open and ss.Skillset(name="t", text="rule").is_open is False


def test_limits_take_the_smaller_of_the_skillsets_and_the_standard():
    assert READONLY.limit("max_depth", 2) == 1 and READONLY.limit("max_children", 5) == 1
    assert ss.Skillset(name="x", max_depth=9).limit("max_depth", 2) == 2
    assert ss.Skillset(name="x").limit("max_depth", 2) == 2


def test_combining_two_skillsets_keeps_what_both_allow():
    other = ss.Skillset(name="floor", roles=frozenset({"critic", "writer"}), deny_roles=frozenset({"x"}), max_depth=0, max_tokens=9000,
                        text="Be brief.")
    c = ss.combine(READONLY, other)
    assert c.roles == frozenset({"critic"}) and c.deny_roles == frozenset({"x"}) and c.max_depth == 0 and c.max_tokens == 5000
    assert c.credentials == frozenset() and c.name == "ro + floor"
    assert "Cite a source" in c.text and "Be brief." in c.text
    assert ss.combine(None, None) is None and ss.combine(READONLY, None) is READONLY and ss.combine(None, READONLY) is READONLY
    assert ss.combine(READONLY, READONLY).text == READONLY.text                            # the same text is not said twice


# ---------------------------------------------------------------- the file form and the data form

def test_a_skillset_file_round_trips():
    text = ss.dump(READONLY)
    assert text.startswith("---\nname: ro\n") and "credentials: none" in text and text.rstrip().endswith("Cite a source for every claim.")
    assert ss.parse(text) == READONLY
    open_one = ss.Skillset(name="plain")
    assert ss.parse(ss.dump(open_one)) == open_one and "roles:" not in ss.dump(open_one)       # absent: everything


def test_star_and_all_mean_everything_and_none_means_nothing():
    sk = ss.parse("---\nname: x\nroles: *\ntools: none\ncredentials: all\n---\n")
    assert sk.roles is None and sk.tools == frozenset() and sk.credentials is None


@pytest.mark.parametrize("text, match", [
    ("name: x\n", "frontmatter"),
    ("---\nroles: a\n---\n", "needs a name"),
    ("---\nname: x\nbogus: 1\n---\n", "unknown skillset field 'bogus'"),
    ("---\nname: x\nname: y\n---\n", "twice"),
    ("---\nname: x\nmax_depth: many\n---\n", "whole number"),
    ("---\nname: x\nroles: a b\n---\n", "list of names"),
    ("---\nname: x\nroles: ../etc\n---\n", "list of names"),
])
def test_a_skillset_file_that_is_wrong_is_refused_with_the_reason(text, match):
    with pytest.raises(ValueError, match=match):
        ss.parse(text)


def test_the_wire_form_is_strict():
    assert ss.from_wire(READONLY.to_wire()) == READONLY
    for bad in ("{", "[]", '{"nope": 1}', '{"roles": "critic"}', '{"max_depth": "2"}', '{"max_depth": true}', '{"max_depth": -1}',
                '{"roles": [1]}', '{"text": %s}' % json.dumps("x" * 5000), json.dumps({"roles": ["a"] * 501}), None, 5):
        with pytest.raises(ValueError):
            ss.from_wire(bad)
    with pytest.raises(ValueError, match="too large"):
        ss.from_wire("x" * (ss.MAX_WIRE + 1))


def test_validate_checks_names_against_the_catalog_and_the_limits():
    ss.validate(READONLY)
    for bad, match in [(ss.Skillset(name="x", roles=frozenset({"ghost"})), "no such role"),
                       (ss.Skillset(name="x", roles=frozenset({"lead"})), "no such role"),                   # not spawnable
                       (ss.Skillset(name="x", deny_tools=frozenset({"ghost_tool"})), "no such tool"),
                       (ss.Skillset(name="default"), "built in"),
                       (ss.Skillset(name="x", max_depth=99), "max_depth"),
                       (ss.Skillset(name="x", max_agents=99), "max_agents"),
                       (ss.Skillset(name="x", max_tokens=5), "max_tokens"),
                       (ss.Skillset(name="x", credentials=frozenset({"not a name!"})), "")]:
        with pytest.raises(ValueError, match=match):
            ss.validate(bad)


def test_the_tools_a_skillset_can_name_include_the_web_and_registered_ones():
    names = ss.known_tools()
    assert {"web_fetch", "web_tables", "web_search", "word_stats"} <= set(names)


# ---------------------------------------------------------------- the files in the work area

def test_skillsets_are_saved_listed_read_and_deleted(tmp_path):
    ss.save(READONLY)
    assert (tmp_path / "works" / "skillsets" / "ro.json").is_file()
    assert ss.get("ro") == READONLY and ss.get("default").is_open
    assert [x["name"] for x in ss.listing()] == ["default", "ro"] and ss.listing()[1]["error"] == ""
    ss.save(ss.Skillset(name="ro", description="changed"))                              # replaces
    assert ss.get("ro").description == "changed" and not list((tmp_path / "works" / "skillsets").glob("*.tmp"))
    ss.delete("ro")
    with pytest.raises(LookupError):
        ss.get("ro")
    with pytest.raises(LookupError):
        ss.delete("ro")
    with pytest.raises(ValueError, match="built in"):
        ss.delete("default")


def test_a_name_can_never_reach_outside_the_skillsets_folder(tmp_path):
    for bad in ("../x", "..\\x", "a/b", "C:\\x", "", "  "):
        with pytest.raises((LookupError, ValueError)):
            ss.get(bad)
        with pytest.raises(ValueError):
            ss.save(ss.Skillset(name=bad))
    assert not (tmp_path / "x.md").exists()


def test_a_broken_file_is_listed_with_its_error_and_cannot_be_used(tmp_path):
    folder = tmp_path / "works" / "skillsets"; folder.mkdir(parents=True)
    (folder / "bad.md").write_text("no frontmatter")
    (folder / "moved.md").write_text("---\nname: other\n---\n")
    listed = {x["name"]: x for x in ss.listing()}
    assert "frontmatter" in listed["bad"]["error"] and "must match the file name" in listed["moved"]["error"]
    with pytest.raises(ValueError):
        ss.get("bad")


def test_the_stack_wide_skillset_is_the_floor_and_a_bad_one_fails_closed(monkeypatch):
    assert ss.floor() is None
    ss.save(READONLY)
    monkeypatch.setenv("BOOTAGENTS_SKILLSET", "ro")
    assert ss.floor() == READONLY
    monkeypatch.setenv("BOOTAGENTS_SKILLSET", "default")
    assert ss.floor() is None
    monkeypatch.setenv("BOOTAGENTS_SKILLSET", "missing")
    with pytest.raises(LookupError):
        ss.floor()


# ---------------------------------------------------------------- the session

def test_a_session_keeps_a_snapshot_of_its_skillset_and_can_change_it_only_while_empty(tmp_path):
    ss.save(READONLY)
    doc = Session(tmp_path / "sessions", "s")
    assert doc.settings["skillset"]["name"] == "default" and doc.rules().is_open
    doc.set_skillset("ro")
    assert doc.settings["skillset"]["name"] == "ro" and doc.rules() == READONLY and doc.to_json()["settings"]["skillset"]["policy"]["roles"] == ["critic", "researcher"]
    doc.start("t1", "lead", "x")
    with pytest.raises(PermissionError, match="new session"):
        doc.set_skillset("default")
    ss.save(ss.Skillset(name="ro", description="edited later"))                         # the file changes, the session does not
    assert doc.rules() == READONLY
    doc.new("next", "ro")
    assert doc.rules().description == "edited later" and doc.steps == []
    with pytest.raises(LookupError):
        doc.new("third", "missing")
    assert doc.name == "next"                                                          # a failed new() leaves the session as it was
    assert "Skillset: ro" in doc.markdown()


def test_a_session_starts_under_the_stack_skillset_when_there_is_one(monkeypatch):
    ss.save(READONLY)
    monkeypatch.setenv("BOOTAGENTS_SKILLSET", "ro")
    assert Session().settings["skillset"]["name"] == "ro"
    monkeypatch.setenv("BOOTAGENTS_SKILLSET", "missing")
    with pytest.raises(LookupError):
        Session()                                                                      # never silently the open default


def test_the_snapshot_hashes_the_user_skills_it_allows():
    skills.save_user(dict(name="haiku_poet", description="d", use_when="u", avoid_when="a", asks_user="never", runnable="bootagents.worker:Worker",
                          input="i", output="o", kind="llm"), "Write a haiku.")
    snap = ss.snapshot(ss.Skillset(name="s"))
    assert list(snap["user_skills"]) == ["haiku_poet"] and len(snap["user_skills"]["haiku_poet"]) == 12
    assert ss.snapshot(READONLY)["user_skills"] == {}                                  # not allowed there


def test_runs_send_each_task_under_the_sessions_skillset(monkeypatch):
    seen = []
    async def send(url, text, on_status=None, ask=None, brief="", service=None, skillset=None):
        seen.append(skillset)
        return dict(state=TaskState.TASK_STATE_COMPLETED, text="ok", artifacts=["ok"], task_id="t", context_id="c")
    monkeypatch.setattr("functions.runs.send_task", send)
    ss.save(READONLY)
    runs = Runs()
    runs.session.set_skillset("ro")
    async def go():
        await runs.start("http://127.0.0.1:1", "researcher", "look").task          # start() already runs it in the background
    asyncio.run(go())
    assert seen == [READONLY]


# ---------------------------------------------------------------- the message

def test_a_task_carries_its_skillset_in_the_message_metadata():
    msg = with_skillset(new_text_message("x", role=1), READONLY)
    assert skillset_of(msg) == READONLY and SKILLSET_KEY in dict(msg.metadata)
    assert skillset_of(new_text_message("x", role=1)) is None
    assert SKILLSET_KEY not in dict(with_skillset(new_text_message("x", role=1), ss.builtin()["default"]).metadata)      # open: not stamped
    assert SKILLSET_KEY not in dict(with_skillset(new_text_message("x", role=1), None).metadata)


def test_a_skillset_in_a_message_that_does_not_parse_is_an_error_not_an_open_task():
    msg = new_text_message("x", role=1)
    msg.metadata.update({SKILLSET_KEY: "{not json"})
    with pytest.raises(ValueError):
        skillset_of(msg)


# ---------------------------------------------------------------- the planner's view

def test_the_spawn_tool_and_the_prompt_list_only_the_allowed_roles():
    enum = llm.spawn_tool(skills.spawnable_names(READONLY.roles))["input_schema"]["properties"]["subagents"]["items"]["properties"]["role"]["enum"]
    assert enum == ["critic", "researcher"]
    prompt = llm.system_prompt("lead", True, True, "", READONLY)
    assert "Cite a source for every claim." in prompt and "researcher [" in prompt and "analyst [" not in prompt
    assert "Cite a source" not in llm.system_prompt("lead", True, True, "")


def test_the_offline_lead_plans_only_with_the_roles_it_is_offered():
    offered = skills.spawnable_names(READONLY.roles)
    turn = asyncio.run(llm.chat("lead", [{"role": "user", "content": "check the claim, and summarize it"}], [llm.spawn_tool(offered)]))
    roles = [s["role"] for s in turn.calls[0].input["subagents"]]
    assert roles and set(roles) <= {"critic", "researcher"}
    turn = asyncio.run(llm.chat("lead", [{"role": "user", "content": "do one thing"}], [llm.spawn_tool(offered)]))
    assert {s["role"] for s in turn.calls[0].input["subagents"]} == {"researcher", "critic"}
    open_turn = asyncio.run(llm.chat("lead", [{"role": "user", "content": "do one thing"}], [llm.spawn_tool()]))
    assert {s["role"] for s in open_turn.calls[0].input["subagents"]} == {"researcher", "analyst", "critic"}      # unchanged without a skillset


# ---------------------------------------------------------------- the enforcement

def job_under(rules, left=5):
    return SimpleNamespace(task=Task("t", "x", "lead", 0, 10, "", "", "", rules), left=left, guards=guards.NONE, asked_by_sub=False,
                           ledger=SimpleNamespace(total=SimpleNamespace(total=0)))


def loop_agent(depth=0):
    a = LoopAgent.__new__(LoopAgent)
    a.depth, a.role = depth, "lead"
    return a


def test_a_loop_agent_refuses_roles_the_skillset_does_not_allow():
    a, job = loop_agent(), job_under(READONLY)
    assert a.refusal(job, [{"role": "critic_2", "task": "t"}]) == ""
    why = a.refusal(job, [{"role": "analyst", "task": "t"}])
    assert "does not allow" in why and "analyst" in why and "critic, researcher" in why
    assert a.refusal(job, [{"role": "worker1", "task": "t"}])                           # an unknown name would fall back to generalist: not a way round
    assert loop_agent().refusal(job_under(None), [{"role": "anything", "task": "t"}]) == ""


def test_the_spawn_tool_is_offered_only_within_the_skillsets_depth_and_roles():
    job = job_under(READONLY)
    assert [t["name"] for t in loop_agent(0).extra_tools(job)] == ["spawn_subagents"]
    assert loop_agent(1).extra_tools(job) == []                                        # max_depth 1
    assert loop_agent(0).extra_tools(job_under(ss.Skillset(name="n", roles=frozenset()))) == []     # no role to start
    assert loop_agent(0).extra_tools(job_under(None))
    assert loop_agent(0).max_depth(job) == 1 and loop_agent(0).max_depth(job_under(None)) > 1


def test_a_tool_the_skillset_does_not_allow_is_not_offered_and_not_run():
    llm_agent = LLMAgent.__new__(LLMAgent)
    llm_agent.role = "archivist"
    call = SimpleNamespace(name="note_add")
    refused = llm_agent.refuse_tool(job_under(READONLY), call)
    assert refused.error and "not allowed" in refused.text
    assert llm_agent.refuse_tool(job_under(READONLY), SimpleNamespace(name="word_stats")) is None
    assert llm_agent.refuse_tool(job_under(READONLY), SimpleNamespace(name=llm.SPAWN)) is None      # delegating is governed by the roles
    assert llm_agent.refuse_tool(job_under(None), call) is None


def test_an_agent_stops_when_its_token_limit_is_used_up():
    agent = LLMAgent.__new__(LLMAgent); agent.role = "generalist"
    job = job_under(READONLY)
    agent.check_tokens(job)
    job.ledger.total.total = 5001
    with pytest.raises(RuntimeError, match="allows 5000 tokens"):
        agent.check_tokens(job)
    job.task = Task("t", "x", "lead", 0, 10)
    agent.check_tokens(job)                                                            # no skillset, no limit


def test_an_agent_refuses_a_task_whose_skillset_does_not_allow_its_role_but_not_an_entry_point():
    a = LoopAgent.__new__(LoopAgent); a.role = "analyst"
    with pytest.raises(PermissionError, match="does not allow the role 'analyst'"):
        a.admit(READONLY)
    a.admit(None)
    a.role = "critic_3"
    a.admit(READONLY)                                                                  # a copy of an allowed role
    a.role = "lead"
    a.admit(READONLY)                                                                  # entry points are chosen by the human


# ---------------------------------------------------------------- the monitor

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "RUNS", Runs())
    with TestClient(monitor.app, base_url=LOCAL) as c:
        yield c


def test_the_skillset_routes_create_read_list_and_delete(client):
    assert [s["name"] for s in client.get("/api/skillsets").json()] == ["default"]
    body = {**READONLY.to_dict(), "credentials": []}
    assert client.post("/api/skillsets", json=body).json()["name"] == "ro"
    got = client.get("/api/skillsets/ro").json()
    assert got["roles"] == ["critic", "researcher"] and got["builtin"] is False and "credentials: none" in got["file"]
    assert client.get("/api/skillsets/default").json()["builtin"] is True
    assert client.get("/api/skillsets/missing").status_code == 404
    assert client.post("/api/skillsets/ro/delete", json={}).status_code == 200
    assert client.post("/api/skillsets/ro/delete", json={}).status_code == 404
    assert client.post("/api/skillsets/default/delete", json={}).status_code == 400


def test_the_skillset_routes_refuse_what_validation_refuses(client, tmp_path):
    assert client.post("/api/skillsets", json={"name": "x", "roles": ["ghost"]}).status_code == 400
    assert client.post("/api/skillsets", json={"name": "../x"}).status_code == 400
    assert client.post("/api/skillsets", json={"name": "x", "wat": 1}).status_code == 400
    assert client.post("/api/skillsets", json=["x"]).status_code == 400
    assert client.post("/api/skillsets", content="not json", headers={"Content-Type": "text/plain"}).status_code == 415
    assert not (tmp_path / "works" / "skillsets").exists() or not list((tmp_path / "works" / "skillsets").glob("*.md"))


def test_the_skillset_options_come_from_the_catalog_and_the_limits(client):
    o = client.get("/api/skillset-options").json()
    names = [r["name"] for r in o["roles"]]
    assert "researcher" in names and "lead" not in names and "web_fetch" in o["tools"]
    assert o["limits"]["max_depth"] >= 1 and o["limits"]["max_tokens"][0] == 1000


def test_a_session_can_be_started_under_a_skillset_and_changed_while_empty(client):
    ss.save(READONLY)
    assert client.post("/api/session/skillset", json={"name": "ro"}).json()["skillset"]["name"] == "ro"
    assert client.get("/api/settings").json()["skillset"]["name"] == "ro"
    assert client.post("/api/session/skillset", json={"name": "missing"}).status_code == 404
    assert client.post("/api/session/skillset", json={}).status_code == 400
    assert client.post("/api/session/new", json={"name": "n1", "skillset": "default"}).status_code == 200
    assert client.get("/api/session").json()["settings"]["skillset"]["name"] == "default"
    assert client.post("/api/session/new", json={"name": "n2", "skillset": "missing"}).status_code == 404
    monitor.RUNS.session.start("t", "lead", "x")
    assert client.post("/api/session/skillset", json={"name": "ro"}).status_code == 409


def test_a_task_for_a_role_the_sessions_skillset_does_not_allow_is_refused(client, tmp_path, monkeypatch):
    ss.save(READONLY)
    client.post("/api/session/skillset", json={"name": "ro"})
    monkeypatch.setattr(monitor, "agents", lambda: {9911: {"port": 9911, "role": "analyst", "name": "analyst"},
                                                    9912: {"port": 9912, "role": "lead", "name": "lead"}})
    refused = client.post("/api/tasks", json={"port": 9911, "text": "do it"})
    assert refused.status_code == 403 and "does not allow" in refused.json()["error"]


def test_the_page_and_its_script_are_served_and_in_the_menu(client):
    assert client.get("/skillsets").status_code == 200 and 'id="skillsets"' in client.get("/skillsets").text
    assert client.get("/static/skillsets.js").status_code == 200
    assert "skillsets" in client.get("/static/menu.js").text
    assert "metadata.skillset" in client.get("/interfaces").text and client.get("/api/interfaces").json()["metadata"]["skillset"] == SKILLSET_KEY
