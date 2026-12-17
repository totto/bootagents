"""The minimum each kind of agent needs: what a skill file must say (static), what must exist where the agent runs (runtime), the
sql connection credential, and how a role that is not ready (or that a skillset starves) is kept away from the planner."""
import pytest
from starlette.testclient import TestClient
import skills
from bootagents import monitor
from functions import agents, requirements as req, skillset as ss, sql, vault
from functions.core.loop_agent import LoopAgent
from functions.runs import Runs

LOCAL = "http://127.0.0.1:9000"
BODY = "Keeps orders. Describe the table first; create it only when it is missing."
COMMON = dict(description="d", use_when="u", avoid_when="a", asks_user="never", input="i", output="o")
ORDERS = dict(name="order_book", runnable="bootagents.sql_worker:SQLWorker", kind="sql", connection="@orders_db", **COMMON)


@pytest.fixture(autouse=True)
def work_area(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    skills.refresh()
    vault.clear()
    yield
    vault.clear()


# ---------------------------------------------------------------- the table

def test_every_kind_of_agent_has_its_requirements():
    assert set(req.KINDS) == set(agents.IMPLEMENTATIONS) == set(skills.KINDS)            # a new agent type adds its entry here
    t = req.table()
    assert t["sql"]["one_of"] == ["database", "connection"] and t["sql"]["body"] == ""
    assert [f["key"] for f in t["plain"]["optional"]] == ["max_seconds", "read_only", "no_network"] and [f["key"] for f in t["repeat"]["required"]] == ["worker", "check"]
    assert {f["key"] for f in t["common"]["required"]} == {"name", "description", "use_when", "avoid_when", "asks_user", "runnable", "input", "output"}


def test_every_built_in_skill_meets_the_minimum_of_its_kind():
    for s in skills.builtin().values():
        assert req.check(s) == [], s.name


def test_nothing_in_the_catalog_is_unusable_where_it_is_checked_without_credentials():
    assert req.blocked_roles(held=[]) == {}                                                # only warnings: a missing key fails one call
    assert req.not_ready_rules(held=[]) is None


# ---------------------------------------------------------------- static: all problems at once

def test_a_skill_that_says_nothing_is_told_everything_that_is_missing():
    problems = req.static_problems({"kind": "sql", "name": "x"}, "")
    assert problems[0].startswith("missing: Description, Use when") and "a database file or connection" in problems[1]
    assert problems[-1] == "the instructions are empty"


@pytest.mark.parametrize("fields, text, expect", [
    ({"kind": "plain"}, "do", "a plain skill also needs: Function"),
    ({"kind": "repeat"}, "do", "a repeat skill also needs: Worker role, Checker role"),
    ({"kind": "web"}, "do", "a web skill also needs: Sites"),
    ({"kind": "sql", "database": "a.db", "connection": "c"}, BODY, "give a database file or connection, not both"),
    ({"kind": "llm", "database": "a.db"}, "do", "only a sql skill has a database, a connection or a table"),
    ({"kind": "llm", "worker": "x"}, "do", "only a repeat skill has worker, check and max_rounds"),
    ({"kind": "llm", "sites": "*"}, "do", "only a web skill has sites, search, max_requests"),
    ({"kind": "web", "handler": "h:f", "sites": "*"}, "do", "only a plain skill has a handler"),
    ({"kind": "nope"}, "do", "kind must be one of"),
])
def test_each_kind_names_what_it_lacks(fields, text, expect):
    full = {**COMMON, "name": "x", "runnable": "r", **fields}
    assert any(expect in p for p in req.static_problems(full, text)), req.static_problems(full, text)


def test_a_complete_skill_has_no_static_problems():
    assert req.static_problems({**ORDERS}, BODY) == []
    assert req.static_problems({**COMMON, "name": "x", "runnable": "r", "kind": "llm"}, "do it") == []


# ---------------------------------------------------------------- the sql connection

def test_a_sql_skill_names_a_credential_not_a_connection_string():
    s = skills.save_user(ORDERS, BODY)
    assert s.connection == "orders_db" and s.database == "" and "orders_db" in skills.credentials_of(s)
    assert "orders_db" not in (skills.user_dir() / "order_book.md").read_text().replace("connection: @orders_db", "")
    with pytest.raises(ValueError, match="never the value itself"):
        skills.save_user({**ORDERS, "name": "other_book", "connection": "sqlite:///x.db"}, BODY)            # a string, not a name
    with pytest.raises(ValueError, match="never the value itself"):
        skills.save_user({**ORDERS, "name": "other_book", "connection": "orders_db"}, BODY)                 # a name needs its @
    with pytest.raises(ValueError, match="database or a connection, not both|not both"):
        skills.save_user({**ORDERS, "database": "o.db"}, BODY)
    with pytest.raises(ValueError, match="database file or connection"):
        skills.save_user({k: v for k, v in ORDERS.items() if k != "connection"}, BODY)


def test_the_database_comes_from_the_credential_and_its_value_never_shows_in_an_error(tmp_path):
    s = skills.save_user(ORDERS, BODY)
    vault.hold({"orders_db": "sqlite:///orders.sqlite"})
    assert sql.database_file(s) == tmp_path / "works" / "orders.sqlite"                    # a relative file is in the work area
    vault.hold({"orders_db": f"sqlite:///{(tmp_path / 'elsewhere.db').as_posix()}"})
    assert sql.database_file(s) == tmp_path / "elsewhere.db"
    vault.hold({"orders_db": "postgres://user:SECRETPW@host/db"})
    with pytest.raises(ValueError, match="sqlite:///<file>") as e:
        sql.database_file(s)
    assert "SECRETPW" not in str(e.value) and "postgres" not in str(e.value)
    assert sql.database_file(skills.get("sql")) == tmp_path / "works" / "testdb.db"                   # database: unchanged


def test_a_sql_role_without_its_connection_is_not_ready():
    s = skills.save_user(ORDERS, BODY)
    assert [p.level for p in req.runtime_problems(s, held=[])] == ["error"]
    assert "orders_db" in req.errors_of(req.runtime_problems(s, held=[]))[0] and req.runtime_problems(s, held=["orders_db"]) == []
    agent = LoopAgent.__new__(LoopAgent); agent.role = "order_book"
    with pytest.raises(RuntimeError, match="order_book agent is not ready: the connection credential orders_db"):
        agent.check_ready()
    vault.hold({"orders_db": "sqlite:///o.db"})
    agent2 = LoopAgent.__new__(LoopAgent); agent2.role = "order_book"
    agent2.check_ready()


# ---------------------------------------------------------------- runtime problems of other kinds

def test_a_missing_tool_key_is_a_warning_and_does_not_stop_the_agent(brave_role):
    problems = req.runtime_problems(skills.get(brave_role), held=[])
    assert [(p.level, "brave_searcher_auth_token" in p.text) for p in problems] == [("warning", True)]
    assert req.errors_of(problems) == []


def test_a_repeat_role_whose_worker_is_gone_and_a_plain_role_with_a_bad_handler_are_not_ready(monkeypatch):
    broken = skills.parse(skills.dump({**COMMON, "name": "r", "runnable": "bootagents.worker:Worker", "kind": "repeat", "worker": "gone", "check": "critic"}, "x"))
    assert any("gone does not exist" in t for t in req.errors_of(req.runtime_problems(broken, held=[])))
    plain = skills.parse(skills.dump({**COMMON, "name": "p", "runnable": "bootagents.worker:Worker", "kind": "plain", "handler": "handlers.notes:ghost"}, "x"))
    assert any("handler handlers.notes:ghost is not usable" in t for t in req.errors_of(req.runtime_problems(plain, held=[])))


# ---------------------------------------------------------------- keeping unready roles from the planner

def test_roles_that_are_not_ready_are_denied_with_their_reasons_for_the_planner():
    skills.save_user(ORDERS, BODY)
    rules = req.not_ready_rules(held=[])
    assert rules.deny_roles == {"order_book"} and "order_book" in rules.text and "orders_db" in rules.text
    assert not rules.allows_role("order_book") and rules.allows_role("researcher")
    assert req.not_ready_rules(held=["orders_db"]) is None
    combined = ss.combine(ss.Skillset(name="ro", roles=frozenset({"researcher", "order_book"})), rules)
    assert combined.roles == {"researcher", "order_book"} and not combined.allows_role("order_book")


def test_a_skillset_that_refuses_the_connection_credential_makes_the_role_unusable():
    skills.save_user(ORDERS, BODY)
    sk = ss.Skillset(name="nocred", credentials=frozenset())
    assert req.blocked_roles(sk, held=["orders_db"]) == {"order_book": ["it needs the credential orders_db, which the skillset 'nocred' does not allow"]}
    assert any("order_book needs the credential orders_db" in w for w in ss.warnings(sk))
    ok = ss.Skillset(name="ok", credentials=frozenset({"orders_db"}))
    assert req.blocked_roles(ok, held=["orders_db"]) == {} and not any("needs the credential" in w for w in ss.warnings(ok))


def test_a_skillset_warns_about_the_tools_it_takes_from_a_role(brave_role):
    sk = ss.Skillset(name="ro", deny_tools=frozenset({"sql_insert", "web_search"}))
    warnings = ss.warnings(sk)
    assert any(w.startswith("sql loses the tool(s) sql_insert") for w in warnings)
    assert any(w.startswith("brave_searcher loses the tool(s) web_search") for w in warnings)
    assert ss.warnings(ss.builtin()["default"]) == []


def test_a_loop_agent_refuses_to_start_a_role_the_task_rules_deny_as_not_ready():
    skills.save_user(ORDERS, BODY)
    rules = req.not_ready_rules(held=[])
    from types import SimpleNamespace
    from functions.task import Task
    from functions import guards
    job = SimpleNamespace(task=Task("t", "x", "lead", 0, 10, "", "", "", rules), left=5, guards=guards.NONE)
    agent = LoopAgent.__new__(LoopAgent); agent.depth = 0
    why = agent.refusal(job, [{"role": "order_book", "task": "t"}])
    assert "order_book" in why and "researcher" in why                                     # refused, and the allowed ones are named
    assert "order_book" not in [r for r in agent.allowed_roles(job)]


# ---------------------------------------------------------------- the monitor

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(monitor, "RUNS", Runs())
    with TestClient(monitor.app, base_url=LOCAL) as c:
        yield c


def test_the_form_options_carry_the_requirements_and_a_sql_skill_can_be_saved(client):
    assert client.get("/api/skill-options").json()["requirements"]["sql"]["one_of"] == ["database", "connection"]
    assert any(k["kind"] == "sql" for k in client.get("/api/skill-options").json()["kinds"])
    bad = client.post("/api/skills", json={"fields": {**ORDERS, "connection": ""}, "instructions": BODY})
    assert bad.status_code == 400 and "database file or connection" in bad.json()["error"]
    ok = client.post("/api/skills", json={"fields": ORDERS, "instructions": BODY})
    assert ok.status_code == 200
    listed = {s["name"]: s for s in client.get("/api/skills").json()}
    assert listed["order_book"]["connection"] == "orders_db" and listed["order_book"]["user"] is True
    assert "orders_db" not in str(client.get("/api/skills/order_book/source").json()["instructions"])


def test_saving_a_skillset_reports_what_it_takes_from_the_roles_it_allows(client):
    skills.save_user(ORDERS, BODY)
    r = client.post("/api/skillsets", json={"name": "nocred", "credentials": []})
    assert r.status_code == 200 and any("order_book needs the credential orders_db" in w for w in r.json()["warnings"])
    assert client.get("/api/skillsets/nocred").json()["warnings"] == r.json()["warnings"]


def test_the_one_sql_role_is_a_general_interface_and_needs_no_description_of_tables():
    role = skills.get("sql")
    assert (role.kind, role.database) == ("sql", "testdb.db") and req.check(role) == []
    assert "## Tables" not in role.instructions and "sql_ensure_table" in role.instructions        # the model reads how to work
    assert {s.name for s in skills.builtin().values() if s.kind == "sql"} == {"sql"}                # read_rows, update_rows, delete_rows are gone
    fields = dict(name="people", runnable="bootagents.sql_worker:SQLWorker", kind="sql", database="p.db", **COMMON)
    assert req.static_problems(fields, "Keeps people.") == []                                      # no table section is asked for


def test_asks_the_user_is_one_of_the_fixed_texts():
    assert req.ASKS_USER[0] == "never" and len(set(req.ASKS_USER)) == len(req.ASKS_USER)
    assert {s.asks_user for s in skills.builtin().values()} <= set(req.ASKS_USER)         # every built-in role uses one of them
    fields = dict(name="poet", runnable="bootagents.worker:Worker", kind="llm", **{**COMMON, "asks_user": "when it feels like it"})
    assert any("asks the user must be one of" in p for p in req.static_problems(fields, "Write."))
    for text in req.ASKS_USER:
        assert req.static_problems({**fields, "asks_user": text}, "Write.") == []


def test_the_form_is_offered_the_fixed_texts(client):
    assert client.get("/api/skill-options").json()["asks_user"] == list(req.ASKS_USER)
