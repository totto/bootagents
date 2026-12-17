"""What an agent returns (functions.results): a text with its media type, plus attachments that follow the result to the end of
the task and are saved with the session. No result text is cut without saying so."""
import asyncio, csv, hashlib, io, json
from types import SimpleNamespace
import pytest
from a2a.types import TaskState
from starlette.testclient import TestClient
import skills
from bootagents import monitor
from bootagents.context import ContextAgent
from bootagents.send import Send
from functions import api, llm, params, properties, results, serve, sql, stores, tools, vault
from functions import runs as runs_module
from functions.connectors import ConnectorError
from functions.core.agent import Done, Job
from functions.core.llm_agent import LLMAgent
from functions.core.plain_agent import PlainAgent
from functions.core.repeat_agent import RepeatAgent
from functions.runs import Runs
from functions.session import Session
from functions.task import Task
from handlers import files
from test_agent import FakeLoop, FakeUp, call, job_for, run_agent, script, text, tool_results, work
from test_connectors import BASE, install, operation
from test_web import page

CANARY = "canary-value-5b1c9e"


@pytest.fixture(autouse=True)
def work_area(tmp_path, monkeypatch, dotenv):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    skills.refresh()
    vault.clear()
    yield
    vault.clear()
    skills.refresh()


def role(name, **fields):
    """A user role of the test's work area."""
    base = dict(name=name, runnable="bootagents.worker:Worker", description="d", use_when="u", avoid_when="a", asks_user="never",
                input="i", output="o")
    skills.save_user({**base, **fields}, "Do it.")
    return name


def attachment(name="a.txt", data=b"hello"):
    return results.make(name, data)


# ---------------------------------------------------------------- an attachment

def test_a_name_is_made_safe_and_its_type_follows_from_it():
    assert [results.clean_name(n) for n in ("../../etc/pass wd", "C:\\x\\a.csv", ".env", "con.txt", "", 'a<b>:"?.md')] == [
        "pass wd", "a.csv", "env", "_con.txt", "attachment", "a_b____.md"]
    assert len(results.clean_name("x" * 300 + ".csv")) == results.MAX_NAME and results.clean_name("x" * 300 + ".csv").endswith(".csv")
    assert results.make("r.csv", "a,b").media_type == "text/csv" and results.make("p.pdf", b"%PDF").media_type == "application/pdf"
    assert results.make("unknown.zzz", b"x").media_type == results.OCTETS
    assert results.make("x.bin", b"x", "not a type").media_type == results.OCTETS


def test_the_limits_refuse_rather_than_cut():
    results.make("a.bin", bytes(results.MAX_BYTES))
    with pytest.raises(ValueError, match="at most"):
        results.make("a.bin", bytes(results.MAX_BYTES + 1))
    held = [results.make(f"{i}.txt", str(i)) for i in range(results.MAX_COUNT)]
    with pytest.raises(ValueError, match="at most"):
        results.add(held, [results.make("one-more.txt", "x")])
    assert len(held) == results.MAX_COUNT
    big = [results.make(f"{i}.bin", bytes([i]) * 9_000_000) for i in range(2)]
    with pytest.raises(ValueError, match="together"):
        results.add(big, [results.make("third.bin", bytes([9]) * 9_000_000)])
    assert len(big) == 2


def test_a_credential_never_leaves_in_a_file():
    vault.hold({"demo_token": CANARY})
    assert CANARY.encode() not in results.make("a.txt", f"key={CANARY}").data
    for data in (b"\x00\x01" + CANARY.encode(), CANARY.encode("utf-16-le")):
        with pytest.raises(ValueError, match="demo_token") as e:
            results.make("a.bin", data)
        assert CANARY not in str(e.value)


def test_a_result_text_says_whether_it_is_json():
    assert results.type_of('{"a": 1}') == results.type_of("[1]") == results.JSON
    assert results.type_of("{not json") == results.type_of("12") == results.type_of("words") == results.TEXT
    assert results.as_json('```json\n{"a": 1}\n```') == '{"a": 1}' and results.as_json(' 12 ') == "12"
    assert results.as_json('here: {"a": 1}') is None


# ---------------------------------------------------------------- what makes them

def test_a_tool_that_succeeds_adds_its_files_and_one_that_fails_adds_none(monkeypatch):
    def ok():
        results.attach("a.txt", "A")
        return "done"

    def fails():
        results.attach("b.txt", "B")
        raise RuntimeError("no")
    box = []
    held = results.use(box)
    try:
        assert asyncio.run(tools.run(tools.Tool("ok", "", {"type": "object", "properties": {}}, ok), {})) == "done"
        with pytest.raises(RuntimeError):
            asyncio.run(tools.run(tools.Tool("no", "", {"type": "object", "properties": {}}, fails), {}))
    finally:
        results.reset(held)
    assert [a.name for a in box] == ["a.txt"]


def test_attach_file_writes_text_files_only():
    with results.collect() as made:
        files.attach_file("list.csv", "a,b\n")
        with pytest.raises(ValueError, match="text files"):
            files.attach_file("run.exe", "MZ")
    assert [(a.name, a.media_type, a.data) for a in made] == [("list.csv", "text/csv", b"a,b\n")]


def test_every_llm_agent_has_attach_file_and_the_context_agent_does_not(monkeypatch):
    seen = script(monkeypatch, llm._call_turn("attach_file", {"name": "c.csv", "content": "x,y"}), text("attached the file"))
    job = job_for("critic", "make a file")
    held = results.use(job.attachments)
    try:
        assert work(LLMAgent("critic", 9400), job) == Done("attached the file")
    finally:
        results.reset(held)
    assert "attach_file" in [t["name"] for t in seen[0][1]]
    assert [a.name for a in job.attachments] == ["c.csv"]
    assert "attached to your result: c.csv" in tool_results(job)[0]["content"]
    assert ContextAgent("context", 9400).tool_specs(job_for("context")) == []


def test_a_cut_answer_fails_the_task(monkeypatch):
    cut = text("half of the")
    cut.cut = True
    script(monkeypatch, cut)
    with pytest.raises(RuntimeError, match="cut off"):
        work(LLMAgent("critic", 9400), job_for("critic"))


def test_the_model_is_asked_for_a_long_answer_and_a_stop_at_the_limit_is_noticed(monkeypatch):
    asked = []

    async def create(**kw):
        asked.append(kw["max_tokens"])
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="part")], stop_reason="max_tokens", usage=None)

    async def client(key=""):
        return SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(llm, "live", lambda role: True)
    monkeypatch.setattr(llm, "_client", client)
    turn = asyncio.run(llm.chat("critic", [{"role": "user", "content": "go"}], []))
    assert asked == [16_000] and turn.cut and turn.text == "part"


# ---------------------------------------------------------------- returns: json

def test_a_role_that_returns_json_sends_only_json(monkeypatch):
    role("counted", kind="llm", returns="json")
    assert skills.get("counted").returns == "json" and "only valid JSON" in llm.system_prompt("counted", False)
    agent = LLMAgent("counted", 9400)
    assert agent.result_text('```json\n{"n": 2}\n```') == ('{"n": 2}', results.JSON)
    with pytest.raises(RuntimeError, match="not valid JSON"):
        agent.result_text("two")
    script(monkeypatch, text("two"), text('{"n": 2}'))                            # asked once more
    assert work(agent, job_for("counted")) == Done('{"n": 2}')
    script(monkeypatch, text("two"), text("still two"))                           # then the check at the end fails the task
    assert work(agent, job_for("counted")) == Done("still two")


def test_returns_is_checked_in_a_skill_and_the_stand_in_answers_json(monkeypatch):
    with pytest.raises(ValueError, match="returns must be one of"):
        role("bad", kind="llm", returns="yaml")
    role("offline_json", kind="llm", returns="json")
    turn = asyncio.run(llm.chat("offline_json", [{"role": "user", "content": "go"}], []))
    assert json.loads(turn.text)


# ---------------------------------------------------------------- max_result_tokens: compressed by the model, never cut

def test_a_role_with_a_result_limit_tells_its_model_to_compress(monkeypatch):
    role("brief", kind="llm", max_result_tokens="200")
    assert skills.get("brief").max_result_tokens == 200 and skills.describe(skills.get("brief"))["max_result_tokens"] == 200
    prompt = llm.system_prompt("brief", False)
    assert "at most about 200 tokens" in prompt and "under 120 words" not in prompt
    assert "under 120 words" in llm.system_prompt("lead", False)              # a role without a limit
    assert "compress them into one result" in llm.system_prompt("lead", True)
    for bad in ("0", "20000", "many"):
        with pytest.raises(ValueError, match="max_result_tokens"):
            role("bad", kind="llm", max_result_tokens=bad)
    with pytest.raises(ValueError, match="max_result_tokens"):
        role("bad", kind="plain", handler="handlers.files:sample_file", max_result_tokens="5")
    assert properties.MAX_RESULT_TOKENS == llm.ANSWER_TOKENS


def test_an_answer_over_the_limit_is_asked_for_again_once_and_never_cut(monkeypatch):
    role("brief", kind="llm", max_result_tokens="50")
    long, short = "a" * 1000, "short"
    agent, job, lines = LLMAgent("brief", 9400), job_for("brief"), FakeUp()
    seen = script(monkeypatch, text(long), text(short))
    assert work(agent, job) == Done(short)
    again = seen[1][0][-1]
    assert again["role"] == "user" and "at most 50" in again["content"]
    script(monkeypatch, text(long), text(long + "b"))
    assert work(agent, job_for("brief")) == Done(long + "b")                      # still too long: whole
    agent.max_steps = 1                                                           # no step left to ask with: the answer is kept
    script(monkeypatch, text(long))
    assert work(agent, job_for("brief")) == Done(long)


def test_the_stand_in_repeats_its_answer_when_asked_again_and_starts_nothing():
    asked = [{"role": "user", "content": "a and b"}, {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
             {"role": "user", "content": "shorter"}]
    turn = asyncio.run(llm.chat("lead", asked, [llm.spawn_tool()]))
    assert turn.text == "done" and not turn.calls


def test_a_skillset_can_set_the_limit_lower_or_higher():
    role("brief", kind="llm", max_result_tokens="200")
    mine = {"name": "mine", "role": "brief", "description": "d", "max_result_tokens": 900}
    for given in (100, 900):
        token = params.use_layer({"max_result_tokens": given})
        try: assert skills.get("brief").max_result_tokens == given
        finally: params.reset_layer(token)
    assert skills.embedded_skills([mine])["mine"].max_result_tokens == 900
    token = params.use_layer({"max_result_tokens": 100})                       # the skillset's own role beats its values
    try:
        with skills.view([mine]): assert skills.get("mine").max_result_tokens == 900
    finally: params.reset_layer(token)
    with pytest.raises(ValueError, match="from 1 to 16000"):
        skills.embedded_skills([{**mine, "max_result_tokens": 20_000}])


# ---------------------------------------------------------------- up through the parents

class Child(FakeLoop):
    """A loop agent whose sub-agents finish at once with a long text and a file each."""
    async def start_round(self, job, up, call_id, subtasks):
        job.spawn_id, job.subtasks, job.results = call_id, subtasks, {}
        job.child_files, job.round_attachments = {}, []
        for s in subtasks:
            job.child_files[s["role"]] = [results.make(f"{s['task']}.txt", s["task"])]
            job.events.put_nowait(("done", s["role"], s["task"] + ":" + "x" * 30_000 + "END"))


def spawn(task):
    return call("spawn_subagents", subagents=[{"role": "critic", "task": task}])


def test_a_sub_agents_text_is_never_cut_and_its_files_go_up(monkeypatch):
    seen = script(monkeypatch, spawn("one"), spawn("two"), text("first {{result:critic}} then {{result:critic#2}} {{result:none}}"))
    job = job_for("lead")
    out = work(Child("lead", 9300), job)
    first, second = ("one:" + "x" * 30_000 + "END"), ("two:" + "x" * 30_000 + "END")
    assert out.text == f"first {first} then {second} {{{{result:none}}}}"
    reports = [b["content"] for b in tool_results(job)]
    assert reports[0].startswith(f"## critic\n{first}\n[attached to your result: one.txt") and second in reports[1]
    assert [a.name for a in job.attachments] == ["one.txt", "two.txt"]


class Rounds(RepeatAgent):
    """A repeat agent whose worker returns a new file each round, and whose checker accepts the second."""
    def __init__(self):
        super().__init__("refine", 9400)
        self.verdicts, self.n = ['{"done": false, "feedback": "more"}', '{"done": true}'], 0

    async def start_round(self, job, up, call_id, subtasks, leaf=False):
        job.spawn_id, job.subtasks, job.results = call_id, subtasks, {}
        job.child_files, job.round_attachments = {}, []
        role_name = subtasks[0]["role"]
        if job.phase == "work":
            self.n += 1
            job.child_files[role_name] = [results.make(f"attempt{self.n}.txt", str(self.n))]
            job.events.put_nowait(("done", role_name, f"draft {self.n}"))
        else:
            job.events.put_nowait(("done", role_name, self.verdicts.pop(0)))


def test_a_repeat_agent_returns_only_the_files_of_the_attempt_it_returns():
    job = Job(Task("t", "write", "refine", budget=12))
    assert work(Rounds(), job) == Done("draft 2")
    assert [a.name for a in job.attachments] == ["attempt2.txt"]


# ---------------------------------------------------------------- on the wire, in memory, on disk

def test_text_and_files_cross_the_wire_as_parts():
    one = attachment("p.pdf", b"\x00\x01\xff")
    artifact = SimpleNamespace(parts=results.parts("done", results.TEXT, [one]))
    assert results.read(artifact) == (results.TEXT, [one])


def test_an_agent_keeps_only_the_last_tasks_with_files():
    from a2a.server.context import ServerCallContext
    from a2a.types import Artifact, Task as A2ATask
    store, context = serve.TaskStore(), ServerCallContext()

    async def go():
        for i in range(serve.KEPT_WITH_FILES + 2):
            parts = results.parts("t", results.TEXT, [attachment()])
            await store.save(A2ATask(id=f"t{i}", artifacts=[Artifact(artifact_id="a", parts=parts)]), context)
        return [i for i in range(serve.KEPT_WITH_FILES + 2) if await store.get(f"t{i}", context)]
    assert asyncio.run(go()) == [2, 3, 4]


def test_files_are_saved_with_the_session_and_follow_it(tmp_path):
    s = Session(tmp_path, "one")
    s.start("r1", "lead", "go")
    one = attachment("../../a.txt", b"hello")
    s.finish("r1", "done", media_type=results.TEXT, attachments=[one])
    entry = s.find("r1", "result")["attachments"][0]
    assert entry == {"name": "a.txt", "media_type": "text/plain", "size": 5, "sha256": hashlib.sha256(b"hello").hexdigest(),
                     "file": "r1-1-a.txt"}
    assert (tmp_path / "one.files" / "r1-1-a.txt").read_bytes() == b"hello"
    assert "hello" not in (tmp_path / "one.json").read_text(encoding="utf-8") and "### Attachments" in s.markdown()
    assert s.attachment("r1-1-a.txt")[1] == b"hello"
    for bad in ("nothing", "../one.json", "r1-1-a.txt/.."):
        with pytest.raises(LookupError):
            s.attachment(bad)
    s.rename("two")
    assert not (tmp_path / "one.files").exists() and s.attachment("r1-1-a.txt")[1] == b"hello"
    s.new()
    assert s.view("two").attachment("r1-1-a.txt")[1] == b"hello"
    memory = Session()
    memory.start("r1", "lead", "go")
    memory.finish("r1", "done", attachments=[one])
    assert memory.attachment("r1-1-a.txt")[1] == b"hello"


def test_the_page_only_ever_downloads_an_attachment(tmp_path, monkeypatch):
    page_of_script = attachment("x.html", b"<script>alert(1)</script>")

    async def send(url, task, **kw):
        return dict(state=TaskState.TASK_STATE_COMPLETED, artifacts=['{"a": 1}'], text="", task_id="t", context_id="c",
                    media_type=results.JSON, attachments=[page_of_script])
    monkeypatch.setattr(runs_module, "send_task", send)
    runs = Runs(Session(tmp_path, "shown"))
    monkeypatch.setattr(monitor, "RUNS", runs)

    async def go():
        run = runs.start("http://x", "dummy", "go")
        await run.task
        return run
    run = asyncio.run(go())
    step = runs.session.find(run.id, "result")
    assert step["media_type"] == results.JSON
    file = step["attachments"][0]["file"]
    with TestClient(monitor.app, base_url="http://127.0.0.1:9000") as client:
        for url in (f"/api/session/attachments/{file}", f"/api/sessions/shown/attachments/{file}"):
            r = client.get(url)
            assert r.status_code == 200 and r.content == page_of_script.data
            assert r.headers["content-type"] == "application/octet-stream" and r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["content-disposition"].startswith("attachment;") and "sandbox" in r.headers["content-security-policy"]
        assert client.get("/api/session/attachments/shown.json").status_code == 404
        assert client.get(f"/api/session/attachments/{file}", headers={"host": "evil.example"}).status_code == 403


def test_send_saves_the_files_without_overwriting(tmp_path, capsys):
    (tmp_path / "a.txt").write_text("mine")
    target = "http://127.0.0.1:9"        # an address, not the role "lead": a role is looked up among the running agents, and none need run here
    send = Send.from_argv([target, "go", "--out", str(tmp_path)])
    assert send.save([attachment()]) and (tmp_path / "a.txt").read_text() == "mine"
    assert (tmp_path / "a-2.txt").read_bytes() == b"hello"
    assert Send.from_argv([target, "go"]).save([attachment()]) and "-o <folder>" in capsys.readouterr().err


# ---------------------------------------------------------------- the connectors and sql

def test_an_api_answer_that_is_not_text_is_attached_whole(monkeypatch):
    install(monkeypatch, {BASE + "/report.pdf": page("%PDF-1.7 body", kind="application/pdf")})
    with results.collect() as made:
        out = api.call(BASE, operation("GET /report.pdf"), {})
    assert out["attached"] == {"name": "report.pdf", "media_type": "application/pdf", "size": 13} and "text" not in out
    assert made[0].data == b"%PDF-1.7 body"
    with results.collect() as made, pytest.raises(ConnectorError, match="part of a file"):
        api.call(BASE, operation("GET /report.pdf"), {}, max_bytes=4)
    install(monkeypatch, {BASE + "/x": page("\x00 key=" + CANARY, kind="application/zip")})
    with results.collect() as made, pytest.raises(ConnectorError, match="holds the API's key") as e:
        api.call(BASE, operation("GET /x"), {}, "bearer", token=CANARY)
    assert not made and CANARY not in str(e.value)


def test_a_folder_file_that_is_not_text_is_attached(tmp_path):
    (tmp_path / "share").mkdir()
    (tmp_path / "share" / "scan.pdf").write_bytes(b"%PDF only ascii")
    (tmp_path / "share" / "notes.txt").write_text("words", encoding="utf-8")
    store = stores.FolderStore(str(tmp_path / "share"), "*.pdf, *.txt")
    with results.collect() as made:
        out = store.read()
        with pytest.raises(ConnectorError, match="position"):
            store.read("scan.pdf", start=2)
    assert [f.get("text") or f["attached"]["name"] for f in out["files"]] == ["words", "scan.pdf"]
    assert made[0].data == b"%PDF only ascii"


def test_sql_export_attaches_every_matching_row():
    db = sql.SQLite(sql.database_path("x.db"))
    db.ensure_table("people", [{"name": "name", "type": "text"}, {"name": "age", "type": "integer"}])
    db.insert("people", [{"name": f"p{i:03}", "age": i} for i in range(100)])
    db.insert("people", [{"name": f"q{i:03}", "age": i} for i in range(50)])
    export = sql.make_tools(db)["sql_export"].fn
    with results.collect() as made:
        assert export(table="people")["rows"] == 150                               # more than sql_select gives
        out = export(table="people", format="json", where=[{"column": "age", "op": "<", "value": 2}], columns=["name"])
    assert out == {"table": "people", "rows": 4, "attached": {"name": "people.json", "media_type": "application/json",
                                                             "size": len(made[1].data)}}
    rows = list(csv.reader(io.StringIO(made[0].data.decode())))
    assert rows[0] == ["id", "name", "age"] and len(rows) == 151
    assert [r["name"] for r in json.loads(made[1].data)] == ["p000", "p001", "q000", "q001"]
    assert "sql_export" not in sql.WRITE_TOOLS
    with pytest.raises(ValueError, match="only on the table"):
        sql.make_tools(db, only=("other",))["sql_export"].fn(table="people")


# ---------------------------------------------------------------- real processes, offline stand-in

def sampler():
    return role("sampler", kind="plain", handler="handlers.files:sample_file", input="JSON {size, name}")


def test_a_file_at_the_size_limit_arrives_whole(tmp_path, monkeypatch):
    sampler()
    r, lines = run_agent("sampler", json.dumps({"size": results.MAX_BYTES, "name": "big.bin"}), tmp_path, monkeypatch)
    assert r["state"] == TaskState.TASK_STATE_COMPLETED, lines
    one, = r["attachments"]
    assert (one.name, one.media_type, len(one.data)) == ("big.bin", results.OCTETS, results.MAX_BYTES)
    assert one.data == (bytes(range(256)) * (results.MAX_BYTES // 256 + 1))[:results.MAX_BYTES]
    assert r["media_type"] == results.JSON and json.loads("".join(r["artifacts"]))["size"] == results.MAX_BYTES


def test_a_sub_agents_file_reaches_the_result_of_the_task(tmp_path, monkeypatch):
    sampler()
    r, lines = run_agent("generalist", 'pass it on [delegate: sampler -> {"size": 3000, "name": "a.bin"}]', tmp_path, monkeypatch)
    assert r["state"] == TaskState.TASK_STATE_COMPLETED, lines
    assert [(a.name, len(a.data)) for a in r["attachments"]] == [("a.bin", 3000)]
    assert any("attached: a.bin" in line for line in lines)


def test_an_llm_agent_returns_a_text_file(tmp_path, monkeypatch):
    r, lines = run_agent("critic", 'write it [use: attach_file {"name": "n.csv", "content": "a,b"}]', tmp_path, monkeypatch)
    assert r["state"] == TaskState.TASK_STATE_COMPLETED, lines
    assert [(a.name, a.media_type, a.data) for a in r["attachments"]] == [("n.csv", "text/csv", b"a,b")]
    assert r["media_type"] == results.TEXT
