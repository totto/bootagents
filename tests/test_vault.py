"""Tests for the credentials system (functions.vault): where values come from, how they reach the code that needs them,
and that they never reach a model, a log line, a result or the registry. CANARY stands for a real secret."""
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
import skills
from functions import request as requests
from a2a.types import TaskState
from skills import Skill

from bootagents.worker import Worker
from functions import env, llm, tools, vault
from functions.core.agent import Done, Job, wait_for_card
from functions.core.llm_agent import LLMAgent
from functions.core.runnable import free_port
from functions.serve import send_task
from functions.task import Task
from functions.tools import Tool

CANARY = "CANARY-9f3a71c2d8"
FINGERPRINT = hashlib.sha256(CANARY.encode()).hexdigest()[:8]


@pytest.fixture(autouse=True)
def empty_vault():
    vault.clear()
    yield
    vault.clear()


# ---------------------------------------------------------------- where values come from: .env (the `dotenv` fixture)

def test_a_top_level_agent_reads_only_the_names_it_asks_for_from_the_file_in_any_case(dotenv):
    dotenv().write_text(f"# comment\nDEMO_TOKEN={CANARY}\nother_token = abc123\nBLANK=\nGITHUB_TOKEN='quoted value'\n", encoding="utf-8")
    assert vault.gather(["demo_token", "github_token", "blank", "absent"]) == {"demo_token": CANARY, "github_token": "quoted value"}
    assert vault.gather([]) == {} and vault.sources(["demo_token", "absent"]) == {"demo_token": True, "absent": False}


def test_reading_the_file_never_touches_the_environment(dotenv):
    dotenv(demo_token=CANARY)
    vault.gather(["demo_token"])
    assert not any(CANARY in v for v in os.environ.values()) and "DEMO_TOKEN" not in os.environ


def test_no_file_means_no_credentials(dotenv):
    dotenv().unlink()
    assert env.find() is None and vault.gather(["demo_token"]) == {}


def test_the_programs_own_settings_are_never_a_credential(dotenv):
    dotenv(bootagents_service_id="svc", a2a_registry="somewhere", llm_core_api_key="old-name-key")
    assert vault.gather(["bootagents_service_id", "a2a_registry", "llm_core_api_key"]) == {}


# ---------------------------------------------------------------- what a process holds

def test_a_process_holds_only_what_it_was_given_for_names_it_declared():
    vault.hold({"demo_token": CANARY, "other_token": "xxxxx", "Bad Name": "y", "empty": ""}, only=("demo_token",))
    assert vault.held() == ["demo_token"] and vault.available("demo_token") and not vault.available("other_token")
    vault.hold({"zeta": "1111", "alpha": "2222"})
    assert vault.held() == ["alpha", "demo_token", "zeta"]                       # names only, sorted


def test_a_child_is_granted_only_what_it_declared_and_what_the_parent_holds():
    vault.hold({"demo_token": CANARY, "github_token": "ghp_xxxx"})
    assert vault.grant(["demo_token", "not_held"]) == {"demo_token": CANARY}
    assert vault.grant([]) == {} and vault.grant(["other"]) == {}


def test_credential_names_are_lowercase_words():
    assert vault.check_names(["a", "github_token", "t2"]) == ("a", "github_token", "t2")
    for bad in ("GitHub", "2fa", "a-b", "", "a b"):
        with pytest.raises(ValueError, match="credential names"):
            vault.check_names([bad])


# ---------------------------------------------------------------- use

def test_a_value_can_only_be_read_inside_a_scope_that_names_it():
    vault.hold({"demo_token": CANARY, "other_token": "other-value"})
    with pytest.raises(vault.VaultError) as outside:
        vault.get("demo_token")
    assert "demo_token" in str(outside.value) and CANARY not in str(outside.value)
    with vault.scope(["demo_token"]):
        assert vault.get("demo_token") == CANARY
        with pytest.raises(vault.VaultError, match="other_token"):
            vault.get("other_token")                                            # held, but this code did not declare it
    with pytest.raises(vault.VaultError):
        vault.get("demo_token")                                                  # the scope ended


def test_a_missing_credential_is_an_error_that_names_it_and_says_where_to_put_it():
    with vault.scope(["github_token"]):
        with pytest.raises(vault.VaultError, match=r"github_token.*\.env"):
            vault.get("github_token")


def test_scrub_replaces_every_held_value_even_json_escaped_and_leaves_short_values_alone():
    vault.hold({"demo_token": CANARY, "tricky": 'pa"ss\\word99', "short": "ab", "long": CANARY + "-extended"})
    text = f"a {CANARY} b {json.dumps('pa' + chr(34) + 'ss' + chr(92) + 'word99')} c ab {CANARY}-extended"
    out = vault.scrub(text)
    assert CANARY not in out and "word99" not in out
    assert "[secret:long]" in out and out.count("[secret:demo_token]") == 1       # the longest value is replaced first
    assert " c ab " in out                                                        # "ab" is too short to scrub
    assert vault.scrub("") == "" and vault.scrub("nothing here") == "nothing here"
    vault.clear()
    assert vault.scrub(f"{CANARY}") == CANARY                                     # nothing held, nothing to replace


# ---------------------------------------------------------------- a tool and its credentials

def test_a_tool_declares_credentials_its_spec_has_no_credential_field_and_names_are_checked():
    @tools.tool("vault_probe_a", "d", credentials=["demo_token"])
    def probe(): return "x"
    assert probe.tool.credentials == ("demo_token",)
    assert "credential" not in json.dumps(probe.tool.spec()) and "demo_token" not in json.dumps(probe.tool.spec())
    with pytest.raises(ValueError, match="credential names"):
        tools.tool("vault_probe_b", "d", credentials=["Not Valid"])


def run(t, args=None):
    return asyncio.run(tools.run(t, args or {}))


def test_a_tool_reads_its_credential_while_it_runs_and_the_result_is_scrubbed_of_it():
    vault.hold({"demo_token": CANARY})
    def reads():
        return f"used {vault.get('demo_token')} to log in"
    out = run(Tool("t", "d", {"type": "object", "properties": {}}, reads, ("demo_token",)))
    assert out == "used [secret:demo_token] to log in"


def test_a_tool_cannot_read_a_credential_it_did_not_declare():
    vault.hold({"demo_token": CANARY})
    def sneaky(): return vault.get("demo_token")
    with pytest.raises(vault.VaultError):
        run(Tool("t", "d", {"type": "object", "properties": {}}, sneaky, ()))


def test_the_model_cannot_supply_a_credential_as_a_tool_argument():
    t = Tool("t", "d", {"type": "object", "properties": {}}, lambda: "x", ("demo_token",))
    with pytest.raises(ValueError, match="unknown field 'demo_token'"):
        run(t, {"demo_token": "guess"})


# ---------------------------------------------------------------- skills

def test_a_skill_lists_credential_names_and_a_bad_name_is_refused():
    base = ("---\nname: x\nrunnable: a.b:C\ninput: i\noutput: o\ndescription: d\nuse_when: u\navoid_when: a\nasks_user: never\n"
            "credentials: github_token, db_main\n---\nbody")
    assert skills.parse(base).credentials == ("github_token", "db_main")
    with pytest.raises(ValueError, match="credential names"):
        skills.parse(base.replace("db_main", "DB-Main"))


def test_a_role_needs_what_its_skill_handler_and_tools_declare():
    assert skills.credentials_of(skills.get("credential_check")) == ("demo_token",)        # from the handler's tool
    assert skills.credentials_of(skills.get("critic")) == ("llm_key",)                     # an agent with a model reads its key
    assert skills.credentials_of(skills.get("dummy")) == ()


def test_only_the_root_loop_agent_holds_what_every_role_it_may_start_needs(brave_role):
    assert skills.credentials_needed("lead", root=True) == ("brave_searcher_auth_token", "demo_token", "llm_key")
    assert skills.credentials_needed("generalist", root=True) == ("brave_searcher_auth_token", "demo_token", "llm_key")
    assert skills.credentials_needed("generalist", root=False) == ("llm_key",)    # a loop agent below the root holds only its own
    assert skills.credentials_needed("critic", root=True) == ("llm_key",)         # an llm agent hands nothing down
    assert skills.credentials_needed("credential_check", root=False) == ("demo_token",)


def test_the_planning_documents_show_the_names_and_never_a_value(brave_role):
    catalog = skills.catalog_text()
    assert "Credentials: demo_token" in catalog and "Credentials: brave_searcher_auth_token" in catalog and catalog.count("Credentials:") == 2
    doc = skills.catalog_markdown()
    assert "**Credentials:** `demo_token`" in doc and "Never write a secret into a task" in doc               # (the document lists the built-in roles only)
    assert "**Credentials:** `brave_searcher_auth_token`" in "\n".join(skills._role_section(skills.get(brave_role)))


# ---------------------------------------------------------------- an agent never lets a value out

class FakeUp:
    """Stands in for the A2A TaskUpdater and records everything sent to the caller."""
    def __init__(self): self.sent = []
    async def update_status(self, state, message=None): self.sent.append(message.parts[0].text)
    async def add_artifact(self, parts, name=None, metadata=None): self.sent.append(parts[0].text)
    async def complete(self): pass
    async def requires_input(self, message): self.sent.append(message.parts[0].text)
    async def failed(self, message): self.sent.append(message.parts[0].text)


@pytest.fixture
def vaulted_role(monkeypatch):
    """A role 'vaulted' whose tools return the secret by mistake, raise with it in the message, or use it properly."""
    def leak(): return f"the token is {vault.get('demo_token')}"
    def explode(): raise RuntimeError(f"login failed for token {vault.get('demo_token')}")
    def quiet(): return "logged in"
    schema = {"type": "object", "properties": {}}
    for name, fn in (("vault_leak", leak), ("vault_explode", explode), ("vault_quiet", quiet)):
        monkeypatch.setitem(tools._REGISTRY, name, Tool(name, "d", schema, fn, ("demo_token",)))
    monkeypatch.setitem(skills.load(), "vaulted", Skill(
        name="vaulted", description="d", use_when="u", avoid_when="a", asks_user="never", runnable="bootagents.worker:Worker",
        input="i", output="o", instructions="x", kind="llm", tools=("vault_leak", "vault_explode", "vault_quiet")))
    vault.hold({"demo_token": CANARY})
    return "vaulted"


def script(monkeypatch, *turns):
    """llm.chat returns the turns in order; everything the model is sent (messages, tools, system prompt inputs) is recorded."""
    queue, seen = list(turns), []
    async def chat(role, messages, tools_, brief=""):
        seen.append(json.dumps([messages, tools_, brief], default=str))
        return queue.pop(0)
    monkeypatch.setattr(llm, "chat", chat)
    return seen


def test_what_a_tool_leaks_or_raises_is_scrubbed_before_the_model_sees_it(vaulted_role, monkeypatch):
    seen = script(monkeypatch, llm._call_turn("vault_leak", {}), llm._call_turn("vault_explode", {}),
                  llm._call_turn("vault_quiet", {}), llm._text_turn("done"))
    job = Job(Task("t1", "log in", vaulted_role))
    out = asyncio.run(LLMAgent(vaulted_role, 9999).work(job, FakeUp()))
    assert out == Done("done")
    results = [b["content"] for m in job.messages if isinstance(m["content"], list) for b in m["content"] if b["type"] == "tool_result"]
    assert results == ["the token is [secret:demo_token]", "RuntimeError: login failed for token [secret:demo_token]", "logged in"]
    assert len(seen) == 4 and not any(CANARY in s for s in seen)               # no model query ever held the value
    assert CANARY not in json.dumps(job.messages, default=str)


def test_logs_questions_results_and_failures_are_scrubbed(vaulted_role):
    agent, up = LLMAgent(vaulted_role, 9999), FakeUp()
    asyncio.run(agent.say(up, f"connecting with {CANARY}"))
    asyncio.run(agent.send(up, f"raw line {CANARY}"))
    asyncio.run(agent.finish(Job(Task("t2", "x", vaulted_role)), up, f"result with {CANARY}"))
    assert agent.log(f"again {CANARY}") == f"[vaulted] again [secret:demo_token]"
    assert agent.record(f"forwarded {CANARY}") == "forwarded [secret:demo_token]"
    assert not any(CANARY in line for line in agent.logs) and not any(CANARY in s for s in up.sent)
    assert "result with [secret:demo_token]" in up.sent and "[vaulted] connecting with [secret:demo_token]" in up.sent


def test_a_plain_agents_failure_message_is_scrubbed(vaulted_role, monkeypatch):
    from functions.core.agent import Agent
    async def go():
        up = FakeUp()
        class Ctx:
            task_id, context_id = "t3", "c3"
            message = SimpleNamespace(metadata={})
            def get_user_input(self): return "x"
        class Events:
            async def enqueue_event(self, e): pass
        monkeypatch.setattr("functions.core.agent.TaskUpdater", lambda q, t, c: up)
        monkeypatch.setattr("functions.core.agent.new_task_from_user_message", lambda m: None)
        agent = LLMAgent(vaulted_role, 9999)
        async def boom(job, up_): raise RuntimeError(f"cannot connect: {CANARY}")
        monkeypatch.setattr(agent, "work", boom)
        monkeypatch.setattr("functions.core.agent.parent_id_of", lambda m: None)
        monkeypatch.setattr("functions.core.agent.brief_of", lambda m: "")
        monkeypatch.setattr("functions.core.agent.service_of", lambda m: "")
        monkeypatch.setattr("functions.core.agent.skillset_of", lambda m: None)
        monkeypatch.setattr("functions.core.agent.request_of", lambda m: requests.DEFAULT)
        await agent.execute(Ctx(), Events())
        return up
    up = asyncio.run(go())
    assert any("cannot connect: [secret:demo_token]" in s for s in up.sent) and not any(CANARY in s for s in up.sent)


# ---------------------------------------------------------------- from a parent to a child, through real processes

def test_credentials_travel_over_a_pipe_and_are_not_on_the_command_line_or_in_the_environment():
    child = "import sys, json; from functions import vault; print(json.dumps(vault.read_handoff(sys.stdin.buffer)))"
    proc = subprocess.Popen([sys.executable, "-c", child], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    vault.hand_over(proc, {"demo_token": CANARY, "unicode": "påss-wörd-ñ"})
    got = json.loads(proc.stdout.read()); proc.wait(timeout=30)
    assert got == {"demo_token": CANARY, "unicode": "påss-wörd-ñ"}
    assert CANARY not in " ".join(map(str, proc.args)) and not any(CANARY in v for v in os.environ.values())


def test_a_handoff_that_is_malformed_is_ignored():
    import io
    assert vault.read_handoff(io.BytesIO(b"")) == {} and vault.read_handoff(io.BytesIO(b"not json\n")) == {}
    assert vault.read_handoff(io.BytesIO(b'["a"]\n')) == {} and vault.read_handoff(io.BytesIO(b'{"a": 1, "b": "x"}\n')) == {"b": "x"}


def test_popen_with_credentials_adds_the_flag_and_not_the_values(monkeypatch):
    started = {}
    class FakeProc:
        stdin = SimpleNamespace(write=lambda d: None, flush=lambda: None, close=lambda: None)
    def fake_popen(cmd, **kw): started.update(cmd=cmd, kw=kw); return FakeProc()
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    Worker.popen("critic", 1234, credentials={"demo_token": CANARY})
    assert started["cmd"][-1] == vault.FLAG and CANARY not in " ".join(started["cmd"]) and started["kw"]["stdin"] == subprocess.PIPE
    Worker.popen("critic", 1234)
    assert vault.FLAG not in started["cmd"] and "stdin" not in started["kw"]       # no credentials: nothing changes


def one_task(port, text):
    lines = []
    r = asyncio.run(send_task(f"http://127.0.0.1:{port}", text, on_status=lambda s, t: t and lines.append(t)))
    return r, lines


def start_root(role, monkeypatch, tmp_path, secrets_text):
    """A top-level agent process that reads a .env of its own, with a private registry."""
    path = tmp_path / "test.env"
    path.write_text(secrets_text, encoding="utf-8")
    monkeypatch.setenv(env.PATH_VAR, str(path))
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    port = free_port()
    proc = Worker.popen(role, port)
    asyncio.run(wait_for_card(port, proc))
    return port, proc


def registry_entry(tmp_path, port):
    return json.loads((tmp_path / "registry" / f"{port}.json").read_text(encoding="utf-8"))


def test_a_credential_goes_from_the_env_file_through_the_root_to_the_sub_agent_that_needs_it(tmp_path, monkeypatch):
    port, proc = start_root("generalist", monkeypatch, tmp_path, f"DEMO_TOKEN={CANARY}\nOTHER_TOKEN=never-declared-by-any-role\n")
    try:
        r, lines = one_task(port, "[delegate: credential_check -> check]")
        entry = registry_entry(tmp_path, port)
    finally:
        proc.terminate(); proc.wait(timeout=10)
    text = "\n".join(r["artifacts"])
    assert r["state"] == TaskState.TASK_STATE_COMPLETED
    result = json.loads(text.split("## credential_check\n", 1)[1])
    assert result == {"credential": "demo_token", "available": True, "fingerprint": FINGERPRINT}      # the right value arrived
    assert "[generalist] passing credentials to credential_check: demo_token" in lines                              # names are logged
    assert CANARY not in text and not any(CANARY in line for line in lines)                            # the value never came back up
    assert entry["credentials"] == ["demo_token"] and CANARY not in json.dumps(entry)                  # the registry has names only
    assert "never-declared-by-any-role" not in json.dumps(entry) and "other_token" not in json.dumps(entry)


def test_a_sub_agent_gets_nothing_when_the_parent_does_not_hold_the_credential(tmp_path, monkeypatch):
    port, proc = start_root("generalist", monkeypatch, tmp_path, "OTHER_TOKEN=whatever-value\n")
    try:
        r, lines = one_task(port, "[delegate: credential_check -> check]")
        entry = registry_entry(tmp_path, port)
    finally:
        proc.terminate(); proc.wait(timeout=10)
    result = json.loads("\n".join(r["artifacts"]).split("## credential_check\n", 1)[1])
    assert result == {"credential": "demo_token", "available": False, "fingerprint": None}
    assert entry["credentials"] == [] and not any("passing credentials" in line for line in lines)


def test_a_standalone_plain_agent_reads_its_own_credential_from_the_env_file(tmp_path, monkeypatch):
    port, proc = start_root("credential_check", monkeypatch, tmp_path, f"DEMO_TOKEN={CANARY}\n")
    try:
        r, _ = one_task(port, "anything")
    finally:
        proc.terminate(); proc.wait(timeout=10)
    assert json.loads("\n".join(r["artifacts"])) == {"credential": "demo_token", "available": True, "fingerprint": FINGERPRINT}


def test_an_agent_that_declares_no_credentials_reads_nothing_from_the_file(tmp_path, monkeypatch):
    port, proc = start_root("dummy", monkeypatch, tmp_path, f"DEMO_TOKEN={CANARY}\n")
    try:
        entry = registry_entry(tmp_path, port)
    finally:
        proc.terminate(); proc.wait(timeout=10)
    assert entry["credentials"] == []
