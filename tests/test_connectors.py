"""The connectors (kinds `api` and `files`): what a task may say, what address or file it reaches, and what never gets out.

Every agent run goes through the agent's own intake (Agent.execute); only the network is simulated."""
import asyncio, json, os, subprocess, sys
from types import SimpleNamespace
import httpx
import pytest
import skills
from functions import request as requests
from functions import api, connectors, env, requirements, setup, skillset as ss, stores, vault, web
from functions.connectors import ConnectorError
from functions.core.api_agent import APIAgent
from functions.core.file_agent import FileStoreAgent
from test_endpoint import Up
from test_web import PUBLIC, REAL_FETCHER, Net, page

KEY = "CRM KEY/+=71ac09"                                   # with characters that change when written into an address
BASE = "https://api.crm.example.com/v2"
OPERATIONS = {"find": "GET /customers?name={name}&limit={limit?}; keep=id,name; items=2; Customers by name",
              "orders": "GET /customers/{id}/orders"}


@pytest.fixture(autouse=True)
def work_area(tmp_path, monkeypatch, dotenv):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    skills.refresh()
    vault.clear()
    yield
    vault.clear()
    skills.refresh()


class Internet(Net):
    def __init__(self, pages, **kw):
        super().__init__(pages, **kw)
        self.sent = []

    def handler(self, request):
        self.sent.append((str(request.url), dict(request.headers)))
        return super().handler(request)


def install(monkeypatch, pages):
    net = Internet(pages)
    monkeypatch.setattr(web, "Fetcher", lambda sites, transport=None, resolve=None, interval=0, sleep=None, exact=False, max_bytes=web.MAX_BYTES:
                        REAL_FETCHER(sites, httpx.MockTransport(net.handler), net.resolve, 0.0, net.slept.append, exact, max_bytes))
    return net


def answer(data, **kw):
    return page(json.dumps(data), kind="application/json", **kw)


def operation(spec, name="op"):
    return api.parse_operation(name, spec)


# ---------------------------------------------------------------- the task

def test_a_task_is_one_call_of_an_offered_operation():
    assert connectors.parse_call('{"operation": "a", "params": {"x": 1}}', ["a"]) == ("a", {"x": 1})
    assert connectors.parse_call(' {"operation": "a"} ', ["a"]) == ("a", {})
    for bad in ("fetch the customers", "[1]", '{"operation": 1}', '{"operation": "a", "url": "https://x"}',
                '{"operation": "a", "params": [1]}', '{"operation": "b"}', "x" * 30_000):
        with pytest.raises(ConnectorError):
            connectors.parse_call(bad, ["a"])


# ---------------------------------------------------------------- an API's operations

def test_an_operation_says_what_a_caller_gives():
    op = operation(OPERATIONS["find"], "find")
    assert op.params() == [("name", True), ("limit", False)] and op.keep == ("id", "name") and op.items == 2
    assert op.hint() == "find(name, limit?): Customers by name"
    assert operation("GET /{path+}?*").hint() == "op(path, ...)"


@pytest.mark.parametrize("spec", [
    "POST /x", "DELETE /x", "GET x", "GET //evil.example.com/x", "GET https://evil.example.com/", "GET /a/../b", "GET /a b",
    "GET /a#f", "GET /{a?}", "GET /{bad name}", "GET /x?y", "GET /x?q={q+}", "GET /x; items=0", "GET /x; items=lots",
])
def test_an_operation_that_could_leave_the_api_or_write_is_refused(spec):
    with pytest.raises(ValueError):
        operation(spec)


def test_the_address_is_built_from_the_template_and_every_value_is_encoded():
    op = operation("GET /users/{id}/x?q={q?}&v=2")
    assert api.build(BASE + "/", op, {"id": "a b?c#d", "q": "x&admin=1"}) == BASE + "/users/a%20b%3Fc%23d/x?q=x%26admin%3D1&v=2"
    assert api.build(BASE, op, {"id": 42}) == BASE + "/users/42/x?v=2"
    free = operation("GET /{path+}?*")
    assert api.build(BASE, free, {"path": "a/b", "page": 2}) == BASE + "/a/b?page=2"


@pytest.mark.parametrize("params, why", [
    ({}, "needs the parameter id"), ({"id": ""}, "needs the parameter id"), ({"id": ".."}, "cannot be"),
    ({"id": "a/b"}, "cannot be"), ({"id": "a\\b"}, "cannot be"), ({"id": ["1"]}, "text or a number"),
    ({"id": "1", "extra": "x"}, "no parameter"),
])
def test_a_parameter_cannot_change_where_the_call_goes(params, why):
    with pytest.raises(ConnectorError, match=why):
        api.build(BASE, operation("GET /users/{id}"), params)


@pytest.mark.parametrize("path", ["../admin", "a/../../admin", "a//b", "."])
def test_a_many_segment_parameter_cannot_climb(path):
    with pytest.raises(ConnectorError):
        api.build(BASE, operation("GET /{path+}"), {"path": path})


def test_the_key_parameter_is_never_the_callers():
    with pytest.raises(ConnectorError, match="holds the key"):
        api.build(BASE, operation("GET /x?*"), {"api_key": "mine"}, reserved="api_key")


@pytest.mark.parametrize("auth, name, user, ok", [
    ("none", "", "", True), ("bearer", "", "", True), ("header", "X-API-Key", "", True), ("query", "api_key", "", True),
    ("basic", "", "ann", True), ("magic", "", "", False), ("header", "", "", False), ("header", "Host", "", False),
    ("header", "Cookie", "", False), ("query", "a b", "", False), ("basic", "", "", False), ("basic", "", "a:b", False),
    ("bearer", "X", "", False), ("none", "", "ann", False),
])
def test_how_a_role_may_authenticate(auth, name, user, ok):
    assert (api.auth_problem(auth, name, user) == "") is ok


def test_only_the_kept_fields_and_so_many_items_come_back():
    data = {"items": [{"id": 1, "secret": "s", "who": {"name": "a", "ssn": "x"}}, {"id": 2}, {"id": 3}], "total": 3}
    assert api.select(data, ("items.id", "items.who.name")) == {"items": [{"id": 1, "who": {"name": "a"}}, {"id": 2}, {"id": 3}]}
    cut = []
    assert api.limit(data, 2, cut)["items"][-1] == {"id": 2} and cut


@pytest.mark.parametrize("auth, name, user, check", [
    ("bearer", "", "", lambda url, h: h["authorization"] == f"Bearer {KEY}"),
    ("header", "X-API-Key", "", lambda url, h: h["x-api-key"] == KEY),
    ("basic", "", "ann", lambda url, h: h["authorization"].startswith("Basic ")),
    ("query", "api_key", "", lambda url, h: "api_key=CRM+KEY%2F%2B%3D71ac09" in url),
])
def test_the_key_goes_where_the_role_says(monkeypatch, auth, name, user, check):
    op = operation("GET /x")
    url = BASE + "/x" + ("?api_key=CRM+KEY%2F%2B%3D71ac09" if auth == "query" else "")
    net = install(monkeypatch, {url: answer({"ok": True})})
    out = api.call(BASE, op, {}, auth, name, user, KEY)
    assert out["data"] == {"ok": True} and out["warning"] == connectors.UNTRUSTED
    sent_url, headers = net.sent[-1]
    assert check(sent_url, headers)


def test_the_key_never_comes_back_in_an_answer_or_an_error(monkeypatch):
    echo = {"you_sent": KEY, "url": "?api_key=CRM+KEY%2F%2B%3D71ac09"}
    url = BASE + "/x?api_key=CRM+KEY%2F%2B%3D71ac09"
    install(monkeypatch, {url: answer(echo)})
    out = json.dumps(api.call(BASE, operation("GET /x"), {}, "query", "api_key", "", KEY))
    assert KEY not in out and "CRM+KEY" not in out and "[secret:auth_token]" in out
    install(monkeypatch, {url: page(f"bad key {KEY}", status=401, kind="text/plain")})
    with pytest.raises(ConnectorError) as e:
        api.call(BASE, operation("GET /x"), {}, "query", "api_key", "", KEY)
    assert "401" in str(e.value) and KEY not in str(e.value) and "CRM+KEY" not in str(e.value)


def test_no_key_no_call(monkeypatch):
    net = install(monkeypatch, {})
    with pytest.raises(ConnectorError, match="key is not available"):
        api.call(BASE, operation("GET /x"), {}, "bearer")
    assert not net.sent


def test_a_redirect_is_never_followed(monkeypatch):
    net = install(monkeypatch, {BASE + "/x": page("", status=302, location="https://evil.example.net/")})
    with pytest.raises(ConnectorError, match="not followed") as e:
        api.call(BASE, operation("GET /x"), {}, "bearer", token=KEY)
    assert "evil" not in str(e.value) and len(net.sent) == 1


def test_an_address_that_resolves_to_this_machine_is_refused(monkeypatch):
    net = Internet({}, ips={"api.crm.example.com": ["127.0.0.1"]})
    monkeypatch.setattr(web, "Fetcher", lambda sites, exact=False, max_bytes=web.MAX_BYTES, **kw:
                        REAL_FETCHER(sites, httpx.MockTransport(net.handler), net.resolve, 0.0, net.slept.append, exact, max_bytes))
    with pytest.raises(ConnectorError):
        api.call(BASE, operation("GET /x"), {})
    assert not net.sent


def test_something_that_is_too_large_is_refused(monkeypatch):     # (one that is not text is attached: test_results)
    install(monkeypatch, {BASE + "/x": answer({"long": "y" * 500})})
    with pytest.raises(ConnectorError, match="larger than 100"):
        api.call(BASE, operation("GET /x"), {}, max_bytes=100)


def test_a_long_answer_is_cut(monkeypatch):
    install(monkeypatch, {BASE + "/x": answer({"long": "y" * 50_000})})
    out = api.call(BASE, operation("GET /x"), {})
    assert len(out["text"]) == connectors.RESULT_CHARS and "cut" in out["note"] and "data" not in out


# ---------------------------------------------------------------- a folder

@pytest.fixture
def share(tmp_path):
    root = tmp_path / "share"
    (root / "reports").mkdir(parents=True)
    (root / ".git").mkdir()
    for name, text in {"notes.md": "hello", "reports/budget 2026.csv": "a,b\n1,2\n", "secrets.txt": "no", ".hidden.txt": "no",
                       ".git/config.txt": "no", "tool.exe": "no", "key.pem": "no"}.items():
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    (tmp_path / "outside.txt").write_text("OUTSIDE", encoding="utf-8")
    return root


def test_a_folder_lists_finds_and_reads_only_what_it_gives(share):
    store = stores.FolderStore(str(share))
    assert [e["name"] for e in store.list()["entries"]] == ["notes.md", "reports"]
    assert [f["path"] for f in store.find("budget")["files"]] == ["reports/budget 2026.csv"]
    assert store.find("*")["files"] and all("secrets" not in f["path"] and ".git" not in f["path"] for f in store.find("*")["files"])
    assert store.read("reports/budget 2026.csv") == {"path": "reports/budget 2026.csv", "length": 8, "text": "a,b\n1,2\n", "next_start": None}
    assert store.read("notes.md", start=1, max_chars=2)["text"] == "el" and store.read("notes.md", max_chars=2)["next_start"] == 2


@pytest.mark.parametrize("path", [
    "../outside.txt", "reports/../../outside.txt", "/etc/passwd", "\\\\server\\share\\x.txt", "C:/Windows/win.ini", "notes.md:stream",
    "secrets.txt", ".hidden.txt", ".git/config.txt", "key.pem", "tool.exe", "notes.md.", "reports", "nothing.txt",
])
def test_a_path_never_leaves_the_folder_or_opens_what_is_not_given(share, path):
    with pytest.raises(ConnectorError) as e:
        stores.FolderStore(str(share)).read(path)
    assert "OUTSIDE" not in str(e.value)


def test_a_link_out_of_the_folder_is_not_followed(share, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "far.txt").write_text("FAR", encoding="utf-8")
    link = share / "door"
    if sys.platform == "win32":                             # a junction needs no special right, a symbolic link does
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(other)], check=True, capture_output=True)
    else:
        os.symlink(other, link, target_is_directory=True)
    store = stores.FolderStore(str(share))
    assert "door" not in [e["name"] for e in store.list()["entries"]]
    assert store.find("far")["files"] == []
    for call in (lambda: store.read("door/far.txt"), lambda: store.list("door")):
        with pytest.raises(ConnectorError):
            call()


@pytest.mark.parametrize("files, given", [
    ("notes.md", ["notes.md"]),
    ("*.csv", ["reports/budget 2026.csv"]),                                   # a name: in any folder
    ("reports/*.csv", ["reports/budget 2026.csv"]),
    ("reports\\budget*", ["reports/budget 2026.csv"]),
    ("**/*.md", ["notes.md"]),
    ("reports/**", ["reports/budget 2026.csv"]),
    ("*/*.md", []),                                                           # "*" stays in its folder
    ("other/*.csv", []),
    ("*", ["notes.md", "reports/budget 2026.csv", "tool.exe"]),               # never a hidden file or one that looks like a key
])
def test_files_says_which_files_are_read_by_name_or_path(share, files, given):
    store = stores.FolderStore(str(share), files)
    assert sorted(f["path"] for f in store.find("*")["files"]) == given


def test_a_folder_that_can_hold_nothing_of_the_role_is_not_shown(share):
    assert [e["name"] for e in stores.FolderStore(str(share), "*.md, other/*.csv").list()["entries"]] == ["notes.md", "reports"]
    assert [e["name"] for e in stores.FolderStore(str(share), "other/*.csv").list()["entries"]] == []


@pytest.mark.parametrize("files", ["../x", "/etc/passwd", "C:/x", "a/../b", "a//b", ""])
def test_files_cannot_point_outside_the_folder(files):
    with pytest.raises(ValueError):
        stores.parse_files(files or [])


def test_read_without_a_path_reads_the_files_of_the_role(share):
    out = stores.FolderStore(str(share), "reports/*.csv").read()
    assert [f["path"] for f in out["files"]] == ["reports/budget 2026.csv"] and out["files"][0]["text"] == "a,b\n1,2\n"
    cut = stores.FolderStore(str(share), "*.md, *.csv").read(max_chars=5)
    assert [f["text"] for f in cut["files"]] == ["hello"] and cut["not_read"] == ["reports/budget 2026.csv"]
    with pytest.raises(ConnectorError, match="no file that is"):
        stores.FolderStore(str(share), "missing.csv").read()


def test_a_skillset_role_may_name_a_file_and_never_reads_more_than_its_standard_role(share):
    base = {"name": "base_docs", "description": "d", "use_when": "u", "avoid_when": "a", "asks_user": "never", "input": "i",
            "output": "o", "runnable": "bootagents.worker:Worker", "kind": "files", "endpoint": "@share_docs", "files": "*.csv"}
    skills.save_user(base, "x")
    mine = skills.embedded_skills([{"name": "mine", "role": "base_docs", "description": "d", "files": ["notes.md", "reports/*"]}])["mine"]
    store = stores.FolderStore(str(share), mine.files, within=mine.within)
    assert [f["path"] for f in store.find("*")["files"]] == ["reports/budget 2026.csv"]        # notes.md is not a *.csv
    named = skills.embedded_skills([{"name": "one", "role": "file_reader", "description": "d", "files": ["notes.md"]}])["one"]
    assert named.files == ("notes.md",)


def test_a_file_that_is_too_large_is_not_read(share):
    (share / "big.txt").write_text("x" * 200, encoding="utf-8")
    with pytest.raises(ConnectorError, match="over this role's limit"):
        stores.FolderStore(str(share), max_bytes=100).read("big.txt")


def test_the_programs_own_folders_are_never_a_store(tmp_path, dotenv):
    for root in (env.ROOT, env.ROOT / "src", env.ROOT.parent, env.works_dir()):
        env.works_dir().mkdir(parents=True, exist_ok=True)
        assert stores.root_problem(str(root))
    assert stores.root_problem("relative/path") and stores.root_problem(str(tmp_path / "missing"))


# ---------------------------------------------------------------- the roles

def test_the_standard_connectors_say_nothing_until_they_are_set_up():
    for name in ("api_reader", "file_reader"):
        s = skills.get(name)
        assert requirements.check(s) == [] and name not in skills.spawnable_names()
        assert any(p.level == "error" and "not in .env" in p.text for p in requirements.runtime_problems(s))
    assert requirements.blocked_roles(held=[]) == {}


def crm(**more):
    return {"name": "crm", "role": "api_reader", "description": "Customers", "endpoint": BASE, "operations": OPERATIONS, **more}


def run_task(monkeypatch, cls, role, sk, call) -> str:
    """Run one call through Agent.execute, under the skillset when one is given; the text of everything sent back."""
    if sk:
        ss.save(sk)
    up = Up()

    class Context:
        task_id, context_id = "t1", "c1"
        message = SimpleNamespace(metadata={})
        def get_user_input(self): return json.dumps(call)

    class Events:
        async def enqueue_event(self, e): pass

    monkeypatch.setattr("functions.core.agent.TaskUpdater", lambda q, t, c: up)
    monkeypatch.setattr("functions.core.agent.new_task_from_user_message", lambda m: None)
    for name in ("parent_id_of", "brief_of", "service_of"):
        monkeypatch.setattr(f"functions.core.agent.{name}", lambda m: "")
    monkeypatch.setattr("functions.core.agent.skillset_of", lambda m: ss.from_wire(sk.to_wire()) if sk else None)
    monkeypatch.setattr("functions.core.agent.request_of", lambda m: requests.DEFAULT)
    asyncio.run(cls(role, 0).execute(Context(), Events()))
    parts = [p for m in up.sent if m is not None for p in (m if isinstance(m, list) else m.parts)]
    return "\n".join(p.text for p in parts)


def skillset(*roles, **more):
    return ss.from_dict({"name": "work", "overlays": list(roles), **more}, files=True)


def test_a_skillset_role_of_an_api_runs_end_to_end(monkeypatch, dotenv):
    dotenv(crm_key=KEY)
    net = install(monkeypatch, {BASE + "/customers/7/orders": answer([{"total": 5}])})
    sk = skillset(crm(auth="header", auth_name="X-API-Key", auth_token="@crm_key"))
    out = run_task(monkeypatch, APIAgent, "crm", sk, {"operation": "orders", "params": {"id": "7"}})
    assert net.sent and net.sent[-1][1]["x-api-key"] == KEY, out
    assert '"total": 5' in out and KEY not in out


def test_a_skillset_role_of_a_folder_runs_end_to_end(monkeypatch, dotenv, share):
    dotenv(share_docs=str(share))
    sk = skillset({"name": "docs", "role": "file_reader", "description": "Docs", "endpoint": "@share_docs", "files": ["*.md"]})
    out = run_task(monkeypatch, FileStoreAgent, "docs", sk, {"operation": "read", "params": {"path": "notes.md"}})
    assert '"text": "hello"' in out


def test_a_folder_typed_into_a_role_is_refused(share):
    with pytest.raises(ValueError, match="@name"):
        skills.embedded_skills([{"name": "docs", "role": "file_reader", "description": "Docs", "endpoint": str(share)}])


def test_a_narrower_role_cannot_add_an_operation():
    base = {"name": "base_crm", "description": "d", "use_when": "u", "avoid_when": "a", "asks_user": "never", "input": "i",
            "output": "o", "runnable": "bootagents.worker:Worker", "kind": "api", "endpoint": BASE, "operation.one": "GET /one"}
    skills.save_user(base, "x")
    for operations in (["two"], {"two": "GET /two"}, {"one": "GET /other"}):
        with pytest.raises(ValueError):
            skills.embedded_skills([{"name": "mine", "role": "base_crm", "description": "d", "operations": operations}])


def test_the_values_of_a_connector_can_be_listed():
    """The Setup page, the Roles page and the Skillsets page read this for every role."""
    for name in ("api_reader", "file_reader"):
        rows = {r["name"]: r["value"] for r in skills.explain(skills.get(name))}
        assert rows["operations"] == ", ".join(n for n, _ in skills.get(name).operations)
    assert {"api_url", "files_folder"} <= set(setup.references())                  # the Setup page asks for both


def test_the_planner_is_told_the_operations_of_a_configured_role():
    with skills.view([crm()]):
        shown = skills.catalog_text(["crm"])
    assert "find(name, limit?): Customers by name" in shown and "orders(id)" in shown
