"""Tests for the monitor web page's API: the local-only guards, and sending tasks to real agent processes."""
import asyncio, contextlib, json, re, time
from pathlib import Path
import pytest
from starlette.testclient import TestClient
import skills
from bootagents import monitor
from bootagents.context import Context
from bootagents.dummy import Dummy
from bootagents.worker import Worker
from functions import context, sql
from functions.core.agent import wait_for_card
from functions.core.runnable import free_port
from functions.runs import Runs

LOCAL = "http://127.0.0.1:9000"
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """A private registry the agents (child processes) write to and the monitor reads from."""
    monkeypatch.delenv("LLM_CORE_API_KEY", raising=False)
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    monkeypatch.setattr(monitor, "REG", tmp_path / "registry")
    monkeypatch.setattr("functions.registry.REG", tmp_path / "registry")
    monkeypatch.setattr(monitor, "RUNS", Runs())
    monkeypatch.setattr(monitor, "MISSING", {})
    (tmp_path / "registry").mkdir()
    return tmp_path / "registry"


@pytest.fixture
def client(registry):
    with TestClient(monitor.app, base_url=LOCAL) as c:
        yield c


def register(registry, port, role="dummy", parent_port=None, kind="plain"):
    """A registry entry for an agent that is not actually running (enough for the checks that never contact it)."""
    (registry / f"{port}.json").write_text(json.dumps(
        dict(name=role, port=port, role=role, kind=kind, depth=1 if parent_port else 0, parent_port=parent_port)))


@contextlib.contextmanager
def agent(runnable, role, registry):
    port = free_port()
    proc = runnable.popen(role, port)
    try:
        asyncio.run(wait_for_card(port, proc))
        yield port
    finally:
        proc.terminate(); proc.wait(timeout=10)


def wait_for(client, run_id, state, timeout=60):
    """Poll the page's API until the run is in `state`; returns the run."""
    deadline, run = time.time() + timeout, None
    while time.time() < deadline:
        run = next(r for r in client.get("/api/tasks").json() if r["id"] == run_id)
        if run["state"] == state: return run
        time.sleep(0.2)
    pytest.fail(f"run never reached {state!r}: {run}")


# ---------------------------------------------------------------- the page and the local-only guards

def test_the_page_has_the_task_form(client):
    r = client.get("/")
    assert r.status_code == 200 and "Send a task" in r.text and 'id="sendform"' in r.text
    assert r.headers["content-type"].startswith("text/html") and "api/tasks" in client.get("/static/api.js").text


def test_every_file_of_the_page_is_served_with_the_right_type(client):
    types = {".js": "text/javascript", ".css": "text/css"}
    for name in monitor.STATIC:
        r = client.get(f"/static/{name}")
        assert r.status_code == 200 and r.headers["content-type"].startswith(types[Path(name).suffix]), name
        assert r.headers["cache-control"] == "no-cache" and r.headers["x-content-type-options"] == "nosniff"


def test_the_list_of_served_files_is_the_whole_webui_folder():
    on_disk = {f.name for f in monitor.WEBUI.iterdir() if f.suffix in (".js", ".css")}
    assert on_disk == set(monitor.STATIC)                      # a new file in webui/ needs its name in monitor.STATIC
    assert {f.name for f in monitor.WEBUI.glob("*.html")} == set(monitor.PAGES.values())      # ... or its page in monitor.PAGES


def test_every_page_has_the_menu_and_the_menu_links_to_every_page(client):
    for path in monitor.PAGES:
        r = client.get(path)
        assert r.status_code == 200 and '<nav id="menu"></nav>' in r.text and "static/app.js" in r.text, path
    links = re.findall(r"href: '([^']*)'", client.get("/static/menu.js").text)             # PAGES in menu.js, relative to /
    assert sorted("/" + l.removeprefix("./") for l in links) == sorted(monitor.PAGES)


def test_the_page_runs_only_its_own_scripts(client):
    for path in monitor.PAGES:
        r = client.get(path)
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert not re.search(r"<script(?![^>]*\bsrc=)", r.text) and not re.search(r"\son\w+=", r.text)   # no inline script or handler


@pytest.mark.parametrize("path", ["/static/nope.js", "/static/__init__.py", "/static/index.html", "/static/agents.html", "/static/../bootagents/monitor.py",
                                  "/static/%2e%2e/bootagents/monitor.py", "/static/..%5Cbootagents%5Cmonitor.py", "/static/"])
def test_only_the_listed_files_are_served(client, path):
    assert client.get(path).status_code == 404


def test_another_host_name_cannot_fetch_the_page_files(registry):
    with TestClient(monitor.app, base_url="http://evil.example:9000") as c:
        assert all(c.get(f"/static/{name}").status_code == 403 for name in monitor.STATIC)
        assert all(c.get(path).status_code == 403 for path in monitor.PAGES)


def test_the_skills_api_lists_every_role_with_its_definition(client):
    r = client.get("/api/skills")
    assert r.status_code == 200
    roles = {s["name"]: s for s in r.json()}
    assert list(roles) == skills.names()                                           # the whole catalog, in catalog order
    for s in roles.values():
        assert s["description"] and s["input"] and s["output"] and s["instructions"] and s["kind"] in skills.KINDS
        assert isinstance(s["credentials"], list) and all(isinstance(c, str) for c in s["credentials"])
    assert roles["lead"]["spawnable"] is False and roles["critic"]["spawnable"] is True
    assert roles["word_counter"]["handler"] and "`" in roles["word_counter"]["input"]            # a plain role: handler and its format
    assert roles["sql"]["sql_tools"] == list(sql.TOOL_NAMES) and roles["sql"]["database"]   # a sql role: its tools
    assert roles["web_reader"]["sites"] and roles["web_reader"]["max_requests"] > 0              # a web role: its limits
    repeat = next(s for s in roles.values() if s["kind"] == "repeat")
    assert repeat["worker"] in roles and repeat["check"] in roles and repeat["max_rounds"] > 0


def test_the_skills_api_is_local_only(registry):
    with TestClient(monitor.app, base_url="http://evil.example:9000") as c:
        assert c.get("/api/skills").status_code == 403


def test_the_service_id_is_served_for_the_menu(client, monkeypatch):
    assert client.get("/api/settings").json()["service_id"] is None
    monkeypatch.setenv("BOOTAGENTS_SERVICE_ID", "shop-7")
    client.post("/api/session/new", json={})                    # a new session re-reads the setting
    assert client.get("/api/settings").json()["service_id"] == "shop-7"
    assert "api/settings" in client.get("/static/api.js").text and "service id" in client.get("/static/menu.js").text


def test_the_workers_api_lists_each_implementation_with_its_text(client):
    r = client.get("/api/workers")
    workers = {w["kind"]: w for w in r.json()}
    assert r.status_code == 200 and list(workers) == list(skills.KINDS)
    assert all(w["about"] and w["cls"] and w["roles"] for w in workers.values())
    assert workers["web"]["runnable"] == "bootagents.web_worker:WebWorker" and workers["web"]["build"] == "bootagents-web"
    assert workers["loop"]["base"] == "LLMAgent" and "lead" in workers["loop"]["roles"]


def test_the_interfaces_page_numbers_come_from_the_code(client):
    from functions import task
    data = client.get("/api/interfaces").json()
    assert data["limits"] == {"max_depth": task.MAX_DEPTH, "max_children": task.MAX_CHILDREN, "max_agents": task.MAX_AGENTS,
                              "max_rounds": task.MAX_ROUNDS, "default_rounds": task.DEFAULT_ROUNDS}
    assert data["metadata"]["service_id"] == task.SERVICE_KEY and data["service_var"] == task.SERVICE_VAR
    assert data["parent_check_s"] == 2.0 and data["parent_misses"] == 3
    page = client.get("/interfaces").text
    paths = re.findall(r'data-fill="([^"]+)"', page)
    assert paths                                                     # every value the page quotes exists in the API answer
    for path in paths:
        value = data
        for key in path.split("."): value = value[key]
        assert value is not None, path


def test_the_interfaces_page_mentions_every_metadata_key(client):
    page = client.get("/interfaces").text
    assert all(f'data-fill="metadata.{k}"' in page for k in client.get("/api/interfaces").json()["metadata"])


def test_the_new_api_routes_are_local_only(registry):
    with TestClient(monitor.app, base_url="http://evil.example:9000") as c:
        assert all(c.get(p).status_code == 403 for p in ("/api/workers", "/api/interfaces", "/api/settings"))


def test_a_running_agent_explains_itself_in_its_registry_entry(client, registry):
    from functions.core.llm_agent import LLMAgent
    with agent(Worker, "critic", registry) as port:
        entry = next(e for e in client.get("/api/agents").json() if e["port"] == port)
    assert entry["about"] == LLMAgent.about and entry["about"]


def test_the_agent_list_is_at_api_agents_and_at_the_old_name(client, registry):
    register(registry, 9501, role="word_counter")
    assert client.get("/api/agents").json() == client.get("/api").json() and client.get("/api/agents").json()[0]["port"] == 9501


def test_the_page_is_served_for_localhost_too(registry):
    with TestClient(monitor.app, base_url="http://localhost:9000") as c:
        assert c.get("/").status_code == 200


def test_another_host_name_is_refused_so_dns_rebinding_cannot_reach_it(registry):
    with TestClient(monitor.app, base_url="http://evil.example:9000") as c:
        assert c.get("/").status_code == 403 and c.get("/api/tasks").status_code == 403
        assert c.post("/api/tasks", json={"port": 1, "text": "x"}).status_code == 403


def test_a_cross_site_origin_is_refused(client, registry):
    register(registry, 9400)
    r = client.post("/api/tasks", json={"port": 9400, "text": "x"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403 and monitor.RUNS.list() == []


def test_the_pages_own_origin_is_accepted(client, registry):
    register(registry, 9400)
    r = client.post("/api/tasks", json={"port": 9400, "text": "x"}, headers={"Origin": LOCAL})
    assert r.status_code == 201


def test_writes_must_be_json(client, registry):
    register(registry, 9400)
    r = client.post("/api/tasks", content='{"port": 9400, "text": "x"}', headers={"Content-Type": "text/plain"})
    assert r.status_code == 415 and monitor.RUNS.list() == []


@pytest.mark.parametrize("body", [None, [], {}, {"port": "x", "text": "t"}, {"port": 9400}, {"port": 9400, "text": "  "},
                                  {"port": 9400, "text": "x" * 20_001}])
def test_a_malformed_task_is_a_400(client, registry, body):
    register(registry, 9400)
    r = client.post("/api/tasks", content=json.dumps(body), headers=JSON)
    assert r.status_code == 400 and "error" in r.json()


def test_a_task_goes_only_to_a_registered_top_level_agent(client, registry):
    register(registry, 9500, role="critic", parent_port=9300, kind="llm")          # a sub-agent
    for port in (9500, 8080):                                                       # a sub-agent, and an unknown port
        r = client.post("/api/tasks", json={"port": port, "text": "x"})
        assert r.status_code == 404
    assert monitor.RUNS.list() == []


def test_the_agent_list_carries_each_roles_input_and_output(client, registry):
    register(registry, 9501, role="word_counter")
    entry = next(e for e in client.get("/api").json() if e["port"] == 9501)
    assert "the text to analyse" in entry["input"] and "longest_word" in entry["output"]


def test_answering_an_unknown_or_idle_run_is_refused(client, registry):
    assert client.post("/api/tasks/nope/answer", json={"text": "x"}).status_code == 404
    assert client.post("/api/tasks/nope/answer", json={"text": 5}).status_code == 400
    assert client.post("/api/tasks/nope/answer", content="x", headers={"Content-Type": "text/plain"}).status_code == 415


# ---------------------------------------------------------------- real agents behind the page

def test_an_agent_that_does_not_answer_is_shown_as_down_but_its_entry_is_kept(client, registry):
    """One missed answer (a busy agent) must not remove a healthy agent: it never registers itself again."""
    register(registry, free_port())                                                  # registered, but nothing listens
    port = int(next(registry.glob("*.json")).stem)
    for _ in range(2):
        assert [(i["port"], i["up"]) for i in client.get("/api").json()] == [(port, False)]
    assert (registry / f"{port}.json").exists() and port in monitor.MISSING


def test_a_silent_agent_is_removed_only_after_the_grace_period(client, registry):
    register(registry, free_port())
    port = int(next(registry.glob("*.json")).stem)
    client.get("/api")
    monitor.MISSING[port] -= monitor.GRACE + 1                                       # silent for longer than the grace period
    assert client.get("/api").json()[0]["up"] is False                               # still reported down this time
    assert not (registry / f"{port}.json").exists() and port not in monitor.MISSING  # but the stale entry is gone
    assert client.get("/api").json() == []


def test_an_agent_that_answers_again_is_forgiven(client, registry):
    with agent(Dummy, "dummy", registry) as port:
        monitor.MISSING[port] = time.time() - monitor.GRACE - 5                      # it had been silent for a long time
        item = client.get("/api").json()[0]
        assert item["up"] is True and port not in monitor.MISSING and (registry / f"{port}.json").exists()


def wait_until(check, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value: return value
        time.sleep(0.2)
    pytest.fail("the condition never became true")


def test_the_context_agent_writes_a_summary_after_each_step_of_a_task(client, registry, monkeypatch):
    monkeypatch.setattr(monitor, "RUNS", Runs(summarizer=monitor.summarize))
    with agent(Dummy, "dummy", registry) as port, agent(Context, "context", registry):
        run_id = client.post("/api/tasks", json={"port": port, "text": "hello context"}).json()["id"]
        wait_for(client, run_id, "completed")
        contexts = wait_until(lambda: (lambda c: c if len(c) == 2 else None)(
            [s for s in client.get("/api/session").json()["steps"] if s["type"] == "context"]))
    assert [(c["task_id"], c["role"], c["after"]) for c in contexts] == [(run_id, "context", "input"), (run_id, "context", "result")]
    assert contexts[0]["text"] == "Goal: hello context. Latest: the task was sent to the dummy agent"
    assert contexts[1]["text"].startswith("Goal: hello context. Latest: the run completed with this result: {")
    assert "### Context after input" in client.get("/api/session.md").text


def test_without_a_context_agent_there_are_no_summaries_and_nothing_breaks(client, registry, monkeypatch):
    monkeypatch.setattr(monitor, "RUNS", Runs(summarizer=monitor.summarize))
    assert asyncio.run(monitor.summarize("Goal: x")) is None and monitor.context_agent() is None
    with agent(Dummy, "dummy", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "hello"}).json()["id"]
        wait_for(client, run_id, "completed")
        time.sleep(0.5)
    assert [s["type"] for s in client.get("/api/session").json()["steps"]] == ["input", "log", "result"]


def test_only_a_running_top_level_context_agent_is_used(registry):
    register(registry, 9501, role="context", parent_port=9300, kind="llm")                  # a sub-agent with that role
    assert monitor.context_agent() is None
    register(registry, 9502, role="context", kind="llm")
    assert monitor.context_agent()["port"] == 9502


def test_the_page_shows_context_blocks_and_whether_the_context_agent_runs(client):
    page, agents, session = (client.get(u).text for u in ("/", "/static/agents.js", "/static/session.js"))
    assert 'id="dctx"' in page and "contextBlock" in session
    assert "context summaries: on" in agents and "context summaries: off" in agents


def test_the_page_has_the_mode_banner(client):
    page, agents = client.get("/").text, client.get("/static/agents.js").text
    assert '<div id="mode"></div>' in page and "OFFLINE stand-in" in agents and "LIVE Claude" in agents


def test_an_agent_without_an_api_key_reports_that_it_is_offline(client, registry):
    with agent(Worker, "critic", registry) as port:
        entry = next(e for e in client.get("/api").json() if e["port"] == port)
    assert entry["live"] is False and entry["model"] is None and entry["up"] is True


def test_an_agent_with_an_api_key_reports_that_it_is_live_and_which_model(client, registry, dotenv):
    dotenv(llm_key="placeholder-not-a-real-key", llm_model="claude-test-model")       # nothing calls Claude until a task arrives
    with agent(Worker, "critic", registry) as port:
        entry = next(e for e in client.get("/api").json() if e["port"] == port)
    assert entry["live"] is True and entry["model"] == "claude-test-model"


def test_the_page_has_the_session_section(client):
    page, api = client.get("/").text, client.get("/static/api.js").text
    assert "<h1>Session</h1>" in page and 'id="dview"' in page and "api/session.${kind}" in client.get("/static/api.js").text and "api/sessions/" in client.get("/static/api.js").text
    assert 'id="dname"' in page and 'id="dnew"' in page and "api/session/name" in api and "api/session/new" in api


def test_the_session_starts_empty_and_unsaved(client):
    doc = client.get("/api/session").json()
    assert doc["steps"] == [] and doc["name"].startswith("session-20") and doc["file"] is None and doc["error"] is None
    md = client.get("/api/session.md")
    assert md.status_code == 200 and md.text == f"# {doc['name']}\n" and md.headers["content-type"].startswith("text/markdown")
    js = client.get("/api/session.json")
    assert js.status_code == 200 and js.headers["content-type"].startswith("application/json")
    saved = js.json()
    assert list(saved) == ["name", "settings", "steps"] and saved["name"] == doc["name"] and saved["steps"] == []
    assert saved["settings"]["service_id"] is None and saved["settings"]["skillset"]["name"] == "default"
    assert f"filename*=UTF-8''{doc['name']}.json" in js.headers["content-disposition"]


def test_the_session_endpoints_are_local_only_and_changes_must_be_json(registry):
    with TestClient(monitor.app, base_url="http://evil.example:9000") as c:
        assert c.get("/api/session").status_code == 403 and c.get("/api/session.md").status_code == 403
        assert c.get("/api/session.json").status_code == 403
        assert c.post("/api/session/new", json={}).status_code == 403
        assert c.post("/api/session/name", json={"name": "x"}).status_code == 403
    with TestClient(monitor.app, base_url=LOCAL) as c:
        monitor.RUNS.session.start("keep", "lead", "keep me")
        before = c.get("/api/session").json()["name"]
        for path, body in (("/api/session/new", {}), ("/api/session/name", {"name": "changed"})):
            assert c.post(path, content=json.dumps(body), headers={"Content-Type": "text/plain"}).status_code == 415
            assert c.post(path, json=body, headers={"Origin": "http://evil.example"}).status_code == 403
        doc = c.get("/api/session").json()
        assert doc["name"] == before and len(doc["steps"]) == 2                  # none of the refused requests changed it


def test_a_new_session_can_be_started_with_or_without_a_name(client, tmp_path):
    monitor.RUNS.session.store = tmp_path / "area"                              # a saved name is never given out twice
    monitor.RUNS.session.start("t", "lead", "q")
    first = client.get("/api/session").json()["name"]
    r = client.post("/api/session/new", json={})
    assert r.status_code == 200 and r.json()["name"] != first
    assert client.get("/api/session").json()["steps"] == []
    assert client.post("/api/session/new", json={"name": "Weekly review"}).json() == {"name": "Weekly review"}
    assert client.post("/api/session/new", json={"name": "   "}).json()["name"].startswith("session-20")   # blank: automatic
    assert client.post("/api/session/new", content="not json", headers=JSON).status_code == 200         # no body is fine


def test_the_session_can_be_renamed_and_bad_or_used_names_are_refused(client, tmp_path):
    monitor.RUNS.session.store = tmp_path / "area"
    monitor.RUNS.session.start("t", "lead", "q")
    old = client.get("/api/session").json()
    assert old["file"] is not None
    assert client.post("/api/session/name", json={"name": "Final plan"}).json() == {"name": "Final plan"}
    doc = client.get("/api/session").json()
    assert doc["name"] == "Final plan" and doc["file"].endswith("Final plan.json")
    assert [p.name for p in (tmp_path / "area").iterdir()] == ["Final plan.json"]
    for bad in ("../escape", "a/b", "", "con", "x" * 81):
        r = client.post("/api/session/name", json={"name": bad})
        assert r.status_code == 400 and "error" in r.json()
    assert client.post("/api/session/name", json={"nope": 1}).status_code == 400
    assert client.post("/api/session/name", json={"name": 5}).status_code == 400
    (tmp_path / "area" / "other.json").write_text("{}")
    r = client.post("/api/session/name", json={"name": "other"})
    assert r.status_code == 409 and "already exists" in r.json()["error"]
    assert r.json() and client.get("/api/session").json()["name"] == "Final plan"
    assert client.post("/api/session/new", json={"name": "other"}).status_code == 409


def test_the_download_names_follow_the_session_name_even_outside_ascii(client):
    client.post("/api/session/new", json={"name": "møte 日本"})
    r = client.get("/api/session.md")
    assert "filename*=UTF-8''m%C3%B8te%20%E6%97%A5%E6%9C%AC.md" in r.headers["content-disposition"]


def test_a_task_sent_from_the_page_runs_on_a_real_agent(client, registry):
    with agent(Dummy, "dummy", registry) as port:
        r = client.post("/api/tasks", json={"port": port, "text": "hello page"})
        assert r.status_code == 201
        run = wait_for(client, r.json()["id"], "completed")
    assert json.loads(run["result"]) == {"echo": "hello page", "length": 10}
    assert run["role"] == "dummy" and run["text"] == "hello page"
    assert any("[dummy] running handlers.dummy:dummy_echo" in line for line in run["logs"])


def test_a_task_becomes_input_log_and_result_steps_with_its_id_and_is_saved(client, registry, tmp_path):
    monitor.RUNS.session.store = tmp_path / "area"
    with agent(Dummy, "dummy", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "hello session"}).json()["id"]
        wait_for(client, run_id, "completed")
    doc = client.get("/api/session").json()
    assert [(s["type"], s["task_id"], s["role"]) for s in doc["steps"]] == [
        ("input", run_id, "dummy"), ("log", run_id, "dummy"), ("result", run_id, "dummy")]
    input_, log, result = doc["steps"]
    assert input_["text"] == "hello session"
    assert any(l["kind"] == "log" and "[dummy] running handlers.dummy:dummy_echo" in l["text"] for l in log["lines"])
    assert result["ok"] is True and json.loads(result["text"]) == {"echo": "hello session", "length": 13}
    assert result["agent_task_id"] and result["agent_task_id"] != run_id           # the agent's own id is kept beside ours
    saved = json.loads(open(doc["file"], encoding="utf-8").read())                  # the same session is on disk, by name
    assert doc["file"] == str(tmp_path / "area" / f"{doc['name']}.json") and saved == {"name": doc["name"], "settings": doc["settings"], "steps": doc["steps"]}
    md = client.get("/api/session.md").text
    assert f"## Task {run_id} → dummy\n\n### Input\n\n> hello session\n\n### Log" in md and "### Result" in md
    assert md.index("### Input") < md.index("### Log") < md.index("### Result")


def test_a_failed_task_is_a_result_that_is_not_ok_and_a_second_task_is_a_new_group(client, registry):
    with agent(Worker, "note_editor", registry) as bad, agent(Dummy, "dummy", registry) as good:
        first = client.post("/api/tasks", json={"port": bad, "text": "just words"}).json()["id"]
        wait_for(client, first, "failed")
        second = client.post("/api/tasks", json={"port": good, "text": "second"}).json()["id"]
        wait_for(client, second, "completed")
    steps = client.get("/api/session").json()["steps"]
    assert [(s["type"], s["task_id"]) for s in steps] == [("input", first), ("log", first), ("result", first),
                                                          ("input", second), ("log", second), ("result", second)]
    assert steps[2]["ok"] is False and "JSON object with the fields: id, text" in steps[2]["text"] and steps[5]["ok"] is True


def test_a_question_and_the_human_answer_are_in_the_sessions_log(client, registry):
    with agent(Worker, "critic", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "suggest which database to pick"}).json()["id"]
        wait_for(client, run_id, "asking")
        log = next(s for s in client.get("/api/session").json()["steps"] if s["type"] == "log")
        assert log["lines"][-1]["kind"] == "question" and "constraints" in log["lines"][-1]["text"]
        client.post(f"/api/tasks/{run_id}/answer", json={"text": "it must be free"})
        wait_for(client, run_id, "completed")
    steps = client.get("/api/session").json()["steps"]
    lines = next(s for s in steps if s["type"] == "log")["lines"]
    question = next(l["text"] for l in lines if l["kind"] == "question")
    assert [l["text"] for l in lines].count(question) == 1                          # shown once, not as a log line and again as the question
    feedback = [(l["kind"], l["text"]) for l in lines if l["kind"] != "log"]
    assert [k for k, _ in feedback] == ["question", "answer"] and feedback[1][1] == "it must be free"
    assert lines.index(next(l for l in lines if l["kind"] == "answer")) > lines.index(next(l for l in lines if l["kind"] == "question"))
    assert "it must be free" in steps[-1]["text"]


def test_a_new_session_while_a_task_runs_leaves_the_result_in_the_old_one(client, registry, tmp_path):
    monitor.RUNS.session.store = tmp_path / "area"
    with agent(Worker, "critic", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "suggest which database to pick"}).json()["id"]
        wait_for(client, run_id, "asking")
        old_name = client.get("/api/session").json()["name"]
        assert client.post("/api/session/new", json={"name": "next"}).status_code == 200
        client.post(f"/api/tasks/{run_id}/answer", json={"text": "free"})
        wait_for(client, run_id, "completed")
    assert client.get("/api/session").json()["steps"] == []                        # the finished task is not in the new session
    saved = json.loads((tmp_path / "area" / f"{old_name}.json").read_text(encoding="utf-8"))
    assert [s["type"] for s in saved["steps"]] == ["input", "log"]                  # and the old file is as it was when we left it


def test_a_question_from_the_agent_is_answered_on_the_page(client, registry):
    with agent(Worker, "critic", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "suggest which database to pick"}).json()["id"]
        asking = wait_for(client, run_id, "asking")
        assert "constraints" in asking["question"]
        assert client.post(f"/api/tasks/{run_id}/answer", json={"text": "it must be free"}).status_code == 200
        done = wait_for(client, run_id, "completed")
    assert "it must be free" in done["result"] and done["question"] is None


def test_a_task_that_fails_shows_why(client, registry):
    with agent(Worker, "note_editor", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "just words"}).json()["id"]
        run = wait_for(client, run_id, "failed")
    assert "JSON object with the fields: id, text" in run["result"]


def test_an_agent_that_is_no_longer_running_gives_a_failed_run(client, registry):
    register(registry, free_port())                                                  # registered, but nothing listens
    port = int(next(registry.glob("*.json")).stem)
    run_id = client.post("/api/tasks", json={"port": port, "text": "anyone there?"}).json()["id"]
    assert wait_for(client, run_id, "failed")["result"]


def test_a_tasks_tokens_reach_the_run_and_the_sessions_result_step(client, registry, tmp_path):
    monitor.RUNS.session.store = tmp_path / "area"
    with agent(Worker, "critic", registry) as port:                                  # an llm agent: it calls a (stand-in) model
        run_id = client.post("/api/tasks", json={"port": port, "text": "Check the tone of: thanks a lot"}).json()["id"]
        run = wait_for(client, run_id, "completed")
    assert run["tokens"]["calls"] == 1 and run["tokens"]["estimated"] is True and list(run["tokens"]["by_role"]) == ["critic"]
    result = client.get("/api/session").json()["steps"][-1]
    assert result["type"] == "result" and result["tokens"] == run["tokens"]
    assert "### Tokens" in client.get("/api/session.md").text
    saved = json.loads(open(tmp_path / "area" / f"{monitor.RUNS.session.name}.json", encoding="utf-8").read())
    assert saved["steps"][-1]["tokens"] == run["tokens"]                            # and it is on disk, by name


def test_a_plain_agents_task_has_no_tokens_section(client, registry):
    with agent(Dummy, "dummy", registry) as port:
        run_id = client.post("/api/tasks", json={"port": port, "text": "hi"}).json()["id"]
        wait_for(client, run_id, "completed")
    assert "### Tokens" not in client.get("/api/session.md").text


def test_the_sessions_settings_hold_the_service_id_and_are_saved(client, tmp_path, monkeypatch):
    monkeypatch.setenv("BOOTAGENTS_SERVICE_ID", "shop-7")
    monitor.RUNS.session.store = tmp_path / "area"
    assert client.post("/api/session/new", json={"name": "with-service"}).status_code == 200
    doc = client.get("/api/session").json()
    assert doc["settings"]["service_id"] == "shop-7" and client.get("/api/session.json").json()["settings"] == doc["settings"]
    assert "Service id: shop-7" in client.get("/api/session.md").text
    assert "settings" in client.get("/static/session.js").text                       # the page shows it beside the file name


def test_the_agent_card_on_the_interfaces_page_is_exactly_what_an_agent_serves(client):
    from a2a.server.routes import create_agent_card_routes
    from starlette.applications import Starlette
    from functions.serve import build_card
    shown = client.get("/api/interfaces").json()["agent_card"]
    role = skills.get("word_counter")
    served = TestClient(Starlette(routes=create_agent_card_routes(build_card(role.name, role.description, 51234, "work", role.description))))
    assert shown == served.get("/.well-known/agent-card.json").json()                       # same code, same field names
    assert shown["name"] == "word_counter" and shown["supportedInterfaces"][0]["url"] == "http://127.0.0.1:51234/"
    assert shown["capabilities"]["streaming"] is True and shown["skills"][0]["id"] == "work"
    page = client.get("/interfaces").text
    assert 'data-json="agent_card"' in page and "How a parent gets a sub-agent" in page


def test_a_task_can_say_whether_it_goes_with_context_and_how_much_history(client, registry, monkeypatch):
    seen = []
    monkeypatch.setattr(monitor.RUNS, "start", lambda url, role, text, with_context=True, history=5, debug=False, guardrails=None:
                        seen.append((with_context, history)) or type("R", (), {"id": "x"})())
    register(registry, 9400)
    post = lambda **extra: client.post("/api/tasks", json={"port": 9400, "text": "hi", **extra})
    assert post().status_code == 201 and post(context=False).status_code == 201 and post(history=0).status_code == 201
    assert post(context=True, history=20).status_code == 201
    assert seen == [(True, 5), (False, 5), (True, 0), (True, 20)]                         # the defaults are the old behaviour
    for bad in ({"context": "yes"}, {"context": 1}, {"history": -1}, {"history": 21}, {"history": 2.5}, {"history": "3"}, {"history": True}):
        r = post(**bad)
        assert r.status_code == 400 and "history" in r.json()["error"], bad
    assert len(seen) == 4                                                                  # nothing bad was sent


def test_the_send_form_has_the_context_options_with_the_limits_of_the_server(client):
    page = client.get("/").text
    assert 'id="withctx" checked' in page and 'id="history"' in page
    assert f'min="0" max="{context.MAX_HISTORY}" value="{context.EXCHANGES}"' in page         # the page and the server agree
    assert "sendOptions" in client.get("/static/app.js").text and "history" in client.get("/static/api.js").text


def test_roles_skills_and_workers_are_three_pages_that_link_to_each_other(client):
    roles, mine, workers = (client.get(p).text for p in ("/roles", "/skills", "/workers"))
    assert 'id="skills"' in roles and 'id="skfilter"' in roles and 'id="workers"' not in roles       # the catalog: cards and a filter
    assert 'id="skform"' in mine and 'id="skmine"' in mine and 'id="skfilter"' not in mine          # the editor of the user's own roles
    assert 'id="workers"' in workers and 'id="skform"' not in workers
    assert 'href="roles"' in mine and 'href="roles"' in workers                                      # each points at where the rest is
    assert "roles?kind=" in client.get("/static/workers.js").text and "skills?edit=" in client.get("/static/roles.js").text
