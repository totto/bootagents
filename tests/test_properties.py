"""The properties and credentials of the agent classes (functions.properties): the hierarchy, what each class needs, accepts and
defaults to, and that it is enforced everywhere a property can be set: skill files, roles of a skillset and running agents.

The tables here are written out on purpose. A change to the declarations must show up as a change to them."""
import dataclasses, importlib
from pathlib import Path
import pytest
import skills
from functions import agents, params, properties as P, requirements, skillset as ss, vault, web
from functions.core.agent import Agent

ROOT = Path(__file__).resolve().parent.parent
CANARY = "LITERAL-KEY-9f3a2b7c"
KINDS = ("plain", "llm", "loop", "repeat", "sql", "web", "api", "files")
COMMON_NEEDED = ("name", "description", "use_when", "avoid_when", "asks_user", "runnable", "input", "output")
COMMON_ACCEPTED = ("kind", "returns", "credentials", "spawnable", "param")

# kind: (needed besides the common ones, exactly one of, accepted besides the common ones)
EXPECTED = {
    "plain": (("handler",), (), ()),
    "llm": ((), (), ("tools", "mcp", "llm_model", "llm_key", "max_result_tokens")),
    "loop": ((), (), ("tools", "mcp", "llm_model", "llm_key", "max_result_tokens")),
    "repeat": (("worker", "check"), (), ("max_rounds",)),
    "sql": ((), ("database", "connection"), ("tools", "table", "llm_model", "llm_key", "max_result_tokens")),
    "web": (("sites",), (), ("tools", "search", "max_requests", "endpoint", "auth_header", "auth_token", "llm_model", "llm_key", "max_result_tokens")),
    "api": (("endpoint", "operations"), (), ("auth", "auth_token", "auth_name", "auth_user", "max_bytes")),
    "files": (("endpoint",), (), ("store", "files", "operations", "max_bytes")),
}
MODEL = {"llm_model": "@llm_model", "llm_key": "@llm_key"}
DEFAULTS = {
    "plain": {}, "llm": {"tools": (), "mcp": (), **MODEL}, "loop": {"tools": (), "mcp": (), **MODEL}, "repeat": {"max_rounds": 3},
    "sql": {"tools": (), "table": (), **MODEL},
    "web": {"tools": (), "search": "", "max_requests": 10, "endpoint": "", "auth_header": "", "auth_token": "@{role}_auth_token", **MODEL},
    "api": {"auth": "none", "auth_name": "", "auth_user": "", "auth_token": "@{role}_auth_token", "max_bytes": 2_000_000},
    "files": {"store": "folder", "files": "*.txt, *.md, *.csv, *.tsv, *.json, *.xml, *.yaml, *.yml, *.log",
              "operations": "list, find, read", "max_bytes": 2_000_000},
}
COMMON_DEFAULTS = {"kind": "llm", "returns": "text", "credentials": (), "spawnable": "yes"}
SETTABLE_COMMON = ("name", "description", "use_when", "avoid_when", "credentials", "param")
SETTABLE = {
    "plain": (), "llm": ("tools", "llm_model", "llm_key", "max_result_tokens"), "loop": ("tools", "llm_model", "llm_key", "max_result_tokens"),
    "repeat": ("max_rounds",),
    "sql": ("tools", "database", "connection", "table", "llm_model", "llm_key", "max_result_tokens"),
    "web": ("tools", "sites", "max_requests", "endpoint", "auth_header", "auth_token", "llm_model", "llm_key",
            "max_result_tokens"),
    "api": ("endpoint", "operations", "auth", "auth_name", "auth_user", "auth_token", "max_bytes"),
    "files": ("endpoint", "operations", "files", "max_bytes"),
}
GROUPS = {
    "credential": {"credentials", "connection", "auth_token", "llm_key"},
    "setting": {"param", "max_rounds", "database", "table", "sites", "max_requests", "endpoint", "auth_header", "llm_model",
                "auth", "auth_name", "auth_user", "operations", "max_bytes", "files", "max_result_tokens"},
}


# the guardrails a role of each kind may state: in the skill file and in a skillset role, none of them needed
_ANY, _ONE, _MANY = ("max_seconds", "read_only", "no_network"), ("max_tokens", "max_steps"), ("max_depth", "max_children", "max_agents")
GUARDRAILS = {"plain": _ANY, "llm": _ANY + _ONE, "loop": _ANY + _ONE + _MANY, "repeat": _ANY + ("max_tokens",) + _MANY,
              "sql": _ANY + _ONE, "web": _ANY + _ONE, "api": _ANY, "files": _ANY}
for _kind, _own in GUARDRAILS.items():
    _needed, _group, _accepted = EXPECTED[_kind]
    EXPECTED[_kind] = (_needed, _group, _accepted + _own)
    SETTABLE[_kind] = SETTABLE[_kind] + _own
GROUPS["setting"] |= {n for own in GUARDRAILS.values() for n in own}


@pytest.fixture(autouse=True)
def work_area(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    skills.refresh()
    vault.clear()
    yield
    vault.clear()
    skills.refresh()


# ---------------------------------------------------------------- the hierarchy

def test_every_kind_has_one_declaration_and_one_entry_everywhere():
    assert tuple(P.DECLARATIONS) == KINDS == skills.KINDS == tuple(requirements.KINDS)
    assert tuple(agents.IMPLEMENTATIONS) == KINDS


@pytest.mark.parametrize("kind", KINDS)
def test_what_each_kind_needs_accepts_and_defaults_to(kind):
    needed, group, accepted = EXPECTED[kind]
    assert set(P.needed(kind)) == set(COMMON_NEEDED) | set(needed)
    assert P.one_of(kind) == group
    assert set(P.names(kind)) == set(COMMON_NEEDED) | set(needed) | set(group) | set(COMMON_ACCEPTED) | set(accepted)
    assert P.defaults(kind) == {**COMMON_DEFAULTS, **DEFAULTS[kind]}
    assert set(P.settable(kind)) == (set(SETTABLE_COMMON) | set(SETTABLE[kind]))


def test_every_property_is_complete_and_in_the_right_group():
    for p in P.ALL:
        assert p.label and p.text and p.group in P.GROUPS and p.skillset in (P.FIXED, P.DESCRIBE, P.NARROW, P.POINT), p
    for group, names in GROUPS.items():
        assert {p.name for p in P.ALL if p.group == group} == names
    assert P.per_role() == params.PER_ROLE == {"auth_token"}
    assert [p.name for p in P.ALL if not p.skill_file] == ["mcp", "auth_token"]            # mcp: written mcp.<server> lines


def test_a_class_gets_everything_of_the_class_above_it_but_what_it_drops():
    for cls in P.DECLARATIONS.values():
        parent = next(c for c in cls.__mro__[1:] if issubclass(c, P.Agent))
        mine, theirs = {p.name for p in P.declared(cls)}, {p.name for p in P.declared(parent)}
        assert theirs - set(cls.__dict__.get("drops", ())) <= mine
    assert "tools" not in P.names("repeat") and "tools" in P.names("loop")


def agent_classes():
    out = {}
    for kind, entry in agents.IMPLEMENTATIONS.items():
        module, _, name = entry["cls"].partition(":")
        out[kind] = getattr(importlib.import_module(module), name)
    return out


@pytest.mark.parametrize("kind", KINDS)
def test_each_agent_class_points_at_its_declaration_and_the_two_hierarchies_match(kind):
    classes = agent_classes()
    cls = classes[kind]
    assert cls.declares is P.DECLARATIONS[kind] and Agent.declares is P.Agent
    for other_kind, other in classes.items():
        assert issubclass(cls, other) == issubclass(cls.declares, other.declares), (kind, other_kind)


def test_the_form_and_the_workers_page_read_the_same_declarations():
    table = requirements.table()
    for kind in KINDS:
        needed, group, accepted = EXPECTED[kind]
        assert {f["key"] for f in table[kind]["required"]} == set(needed)
        assert table[kind]["one_of"] == list(group)                                          # exactly one of these, listed apart
        assert {f["key"] for f in table[kind]["optional"]} == set(accepted) - {"auth_token", "mcp"}       # not one field of a skill file
    shown = {w["kind"]: w["properties"] for w in agents.implementations()}
    for kind in KINDS:
        assert [p["name"] for p in shown[kind]] == list(P.names(kind))
        assert all(set(p) == {"name", "label", "group", "text", "skillset", "default", "needed", "one_of", "from", "shared"} for p in shown[kind])


def test_the_hierarchy_document_is_up_to_date():
    stored = (ROOT / "PROPERTIES.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert stored == P.markdown(), "run: python -m skills --properties PROPERTIES.md"
    for name in (p.name for p in P.ALL if p.name != "param"):
        assert f"`{name}`" in stored


# ---------------------------------------------------------------- skill files

COMMON_FIELDS = dict(description="d", use_when="u", avoid_when="a", asks_user="never", input="i", output="o")
MINIMAL = {
    "plain": dict(kind="plain", runnable="bootagents.worker:Worker", handler="handlers.text:word_stats"),
    "llm": dict(kind="llm", runnable="bootagents.worker:Worker"),
    "loop": dict(kind="loop", runnable="bootagents.worker:Worker"),
    "repeat": dict(kind="repeat", runnable="bootagents.worker:Worker", worker="writer", check="done_check"),
    "sql": dict(kind="sql", runnable="bootagents.sql_worker:SQLWorker", database="x.db"),
    "web": dict(kind="web", runnable="bootagents.web_worker:WebWorker", sites="api.example.com"),
    "api": {"kind": "api", "runnable": "bootagents.worker:Worker", "endpoint": "https://api.example.com/v1", "operation.get": "GET /x"},
    "files": dict(kind="files", runnable="bootagents.worker:Worker", endpoint="@files_folder"),
}
# a value each property would be accepted with, on a role whose kind declares it
SAMPLE = {
    "handler": "handlers.text:word_stats", "tools": "note_list", "credentials": "demo_token", "worker": "writer", "check": "done_check",
    "max_rounds": "2", "database": "y.db", "connection": "@my_db", "llm_model": "claude-x", "llm_key": "@llm_key_x", "table": "people", "sites": "example.com", "search": "brave",
    "max_requests": "5", "endpoint": "https://api.example.com/v1", "auth_header": "X-API-Key",
    "auth": "bearer", "auth_name": "X-API-Key", "auth_user": "ann", "max_bytes": "100", "store": "folder", "files": "*.md",
    "max_result_tokens": "100",
}


def text_of(fields: dict, body: str = "Do it.") -> str:
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in fields.items()) + "---\n" + body


def minimal(kind: str, **more) -> str:
    return text_of({"name": "x", **COMMON_FIELDS, **MINIMAL[kind], **more})


@pytest.mark.parametrize("kind", KINDS)
def test_a_minimal_role_of_each_kind_gets_the_declared_defaults(kind):
    s = skills.parse(minimal(kind))
    assert s.kind == kind and s.spawnable is True and s.credentials == () and s.params == ()
    for name, value in P.defaults(kind).items():
        if name in ("kind", "credentials", "spawnable", "auth_token", "llm_model", "llm_key"):
            continue
        if kind == "files" and name == "files":
            value = tuple(value.split(", "))
        if kind == "files" and name == "operations":
            value = tuple((n, "") for n in value.split(", "))
        assert getattr(s, name) == value, name
    assert s.llm_model == "" and s.llm_key == ""                              # empty: the class default is read when it is used
    assert requirements.check(s) == []


def test_a_role_that_says_no_kind_is_an_llm_role():
    fields = {"name": "x", **COMMON_FIELDS, "runnable": "bootagents.worker:Worker"}
    assert skills.parse(text_of(fields)).kind == "llm"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", sorted(SAMPLE))
def test_a_skill_file_may_set_only_what_its_kind_declares(kind, name):
    value = SAMPLE[name]
    extra = {name: value}
    if name == "auth_header": extra["endpoint"] = SAMPLE["endpoint"]
    if name == "connection": extra["database"] = ""
    if name == "endpoint" and kind not in P.CONNECTORS: extra["sites"] = "api.example.com"
    if name == "endpoint" and kind == "files": extra[name] = "@other_folder"           # a folder is only ever a name in .env
    if name == "auth_name": extra["auth"] = "header"
    if name == "auth_user": extra["auth"] = "basic"
    declared = name in P.names(kind)
    if declared and name != "sites":
        s = skills.parse(minimal(kind, **extra))
        if (kind, name) == ("files", "endpoint"):
            assert s.refs == (("endpoint", "@other_folder"),) and s.endpoint == ""
        else:
            assert getattr(s, name) not in ("", (), 0, None)
    elif not declared:
        with pytest.raises(ValueError):
            skills.parse(minimal(kind, **extra))
    else:
        assert skills.parse(minimal(kind, **extra)).sites == ("example.com",)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ["auth_token", "param", "nonsense", "secret", "password", "instructions", "based_on", "keep_tools"])
def test_a_skill_file_refuses_every_other_key_and_never_echoes_a_value(kind, name):
    with pytest.raises(ValueError) as e:
        skills.parse(minimal(kind, **{name: CANARY}))
    assert CANARY not in str(e.value)


# ---------------------------------------------------------------- roles of a skillset (overlays)

def user_role(kind: str, **more):
    """A standard role of this kind with everything an overlay could narrow, as a user skill of the test's work area."""
    full = {
        "plain": dict(credentials="demo_token, other_token"),
        "llm": dict(tools="note_add, note_list", credentials="demo_token, other_token"),
        "loop": dict(tools="note_add, note_list", credentials="demo_token, other_token"),
        "repeat": dict(max_rounds="4", credentials="demo_token, other_token"),
        "sql": dict(table="people, codes", credentials="demo_token, other_token"),
        "web": dict(sites="example.com, example.org", max_requests="8", credentials="demo_token, other_token"),
        "api": dict(auth="bearer", credentials="demo_token, other_token", **{"operation.get": "GET /{path+}?*", "operation.one": "GET /one"}),
        "files": dict(files="*.md, *.txt", max_bytes="1000", credentials="demo_token, other_token"),
    }[kind]
    fields = {"name": f"base_{kind}", **COMMON_FIELDS, **MINIMAL[kind], **full, "param.tone": "choice; choices=short|long; default=short; t",
              **more}
    skills.save_user(fields, "Standard instructions.")
    return f"base_{kind}"


def overlay(of_kind: str, /, **d):
    base = user_role(of_kind)
    return skills.embedded_skills([{"name": "mine", "role": base, "description": "my own", **d}])["mine"]


@pytest.mark.parametrize("kind", KINDS)
def test_an_overlay_that_only_describes_keeps_everything_else_of_the_standard_role(kind):
    s = overlay(kind)
    base = skills.get(f"base_{kind}") if f"base_{kind}" in skills.load() else None
    assert (s.name, s.based_on, s.description, s.kind) == ("mine", f"base_{kind}", "my own", kind)
    changed = {f.name for f in dataclasses.fields(s) if getattr(s, f.name) != getattr(base, f.name)}
    # a role of a skillset holds no @name of its own: one of its standard role that is not in .env is noted as missing on it
    unset = {"refs", "absent"} if kind == "files" else set()
    assert changed == {"name", "based_on", "description"} | unset


# property: (a value an overlay may lay over `user_role`, what the role then has)
NARROWED = {
    "tools": (["note_list"], ("tools", ("note_list",))),
    "credentials": (["demo_token"], ("credentials", ("demo_token",))),
    "max_rounds": (2, ("max_rounds", 2)),
    "database": ("mine.db", ("database", "mine.db")),
    "connection": ("@my_db", ("connection", "my_db")),
    "llm_model": ("claude-mine", ("llm_model", "claude-mine")),
    "llm_key": ("@llm_key_mine", ("llm_key", "llm_key_mine")),
    "table": (["codes"], ("table", ("codes",))),
    "sites": (["api.example.com"], ("sites", ("api.example.com",))),
    "max_requests": (2, ("max_requests", 2)),
    "endpoint": ("https://api.example.com/v2", ("endpoint", "https://api.example.com/v2")),
    "auth_header": ("X-API-Key", ("auth_header", "X-API-Key")),
    "auth_token": ("@my_key", None),
    "auth": ("basic", ("auth", "basic")),
    "auth_name": ("X-Key", ("auth_name", "X-Key")),
    "auth_user": ("ann", ("auth_user", "ann")),
    "operations": (["read"], ("operations", (("read", ""),))),
    "files": (["*.md"], ("files", ("*.md",))),
    "max_bytes": (100, ("max_bytes", 100)),
    "max_result_tokens": (100, ("max_result_tokens", 100)),
}
TOOLS_OF = {"sql": ["sql_describe", "sql_select"], "web": ["web_fetch"]}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", sorted(NARROWED))
def test_an_overlay_may_set_only_what_the_kind_lets_a_skillset_set(kind, name):
    value, expect = NARROWED[name]
    if name == "tools" and kind in TOOLS_OF:
        value, expect = TOOLS_OF[kind], ("keep_tools", tuple(TOOLS_OF[kind]))
    if name == "operations" and kind == "api":
        value, expect = ["one"], ("operations", (("one", "GET /one"),))
    if name == "endpoint" and kind == "files":
        value, expect = "@my_folder", None
    d = {name: value}
    if (name == "auth_header" and kind != "files") or (name == "auth_token" and kind == "web"): d["endpoint"] = "https://api.example.com/v2"
    if kind == "api" and name == "auth_name": d["auth"] = "header"
    if kind == "api" and name == "auth_user": d["auth"] = "basic"
    if kind == "api" and name == "auth": d["auth_user"] = "ann"
    if name not in P.settable(kind):
        with pytest.raises(ValueError, match="only for a role based on|sends no token|has no"):
            overlay(kind, **d)
        return
    s = overlay(kind, **d)
    if expect:
        assert getattr(s, expect[0]) == expect[1]
    elif name == "endpoint":
        assert s.absent == (("endpoint", "my_folder"),) and s.endpoint == ""       # read from .env, which has no such line
    else:
        assert params.target(s, "auth_token") == "my_key"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ["kind", "runnable", "handler", "worker", "check", "search", "asks_user", "input", "output",
                                  "spawnable", "instructions", "fields", "based_on", "keep_tools", "secrets", "token"])
def test_an_overlay_can_never_set_what_is_fixed(kind, name):
    with pytest.raises(ValueError) as e:
        overlay(kind, **{name: CANARY})
    assert CANARY not in str(e.value)


@pytest.mark.parametrize("kind, d, message", [
    ("llm", {"tools": ["note_update"]}, "has no tool note_update"),
    ("sql", {"tools": ["web_fetch"]}, "has no tool web_fetch"),
    ("web", {"tools": ["sql_select"]}, "has no tool sql_select"),
    ("plain", {"credentials": ["third_token"]}, "has no credential third_token"),
    ("sql", {"table": ["secrets"]}, "does not work on the table"),
    ("sql", {"table": ["codes", "secrets"]}, "does not work on the table"),
    ("sql", {"database": "../out.db"}, "database"),
    ("sql", {"database": "C:/x.db"}, "database"),
    ("sql", {"database": "a.db", "connection": "@b"}, "not both"),
    ("web", {"sites": ["*"]}, "may not read"),
    ("web", {"sites": ["evil.net"]}, "may not read evil.net"),
    ("web", {"sites": ["notexample.com"]}, "may not read"),
    ("web", {"max_requests": 9}, "from 1 to 8"),
    ("web", {"max_requests": 0}, "from 1 to 50"),
    ("web", {"max_requests": -1}, "from 1 to 50"),
    ("repeat", {"max_rounds": 5}, "from 1 to 4"),
    ("repeat", {"max_rounds": 0}, "from 1 to 10"),
    ("web", {"endpoint": "http://api.example.com/"}, "https"),
    ("web", {"endpoint": "https://api.evil.net/"}, "not one of the sites"),
    ("web", {"endpoint": "https://u:p@api.example.com/"}, "no user name"),
    ("web", {"endpoint": "https://api.example.com/?key=1"}, "query"),
    ("web", {"endpoint": "https://api.example.com/#x"}, "fragment"),
    ("web", {"endpoint": "https://localhost/"}, "https address"),
    ("web", {"endpoint": "https://api.example.com/", "sites": ["example.org"]}, "not one of the sites"),
    ("web", {"auth_header": "X-API-Key"}, "goes with an endpoint"),
    ("web", {"endpoint": "https://api.example.com/", "auth_header": "Cookie"}, "auth_header"),
    ("web", {"endpoint": "https://api.example.com/", "auth_header": "Host"}, "auth_header"),
    ("web", {"endpoint": "https://api.example.com/", "auth_header": "a b"}, "auth_header"),
    ("web", {"auth_token": "@k"}, "sends no token"),
    ("llm", {"params": {"unknown": "x"}}, "takes no parameter called unknown"),
    ("llm", {"params": {"tone": "loud"}}, "must be one of short, long"),
])
def test_an_overlay_is_never_more_than_its_standard_role(kind, d, message):
    with pytest.raises(ValueError, match=message):
        overlay(kind, **d)


@pytest.mark.parametrize("key", ["auth_token", "connection"])
def test_a_credential_in_an_overlay_is_a_name_and_a_typed_value_is_never_echoed(key):
    kind = "web" if key == "auth_token" else "sql"
    more = {"endpoint": "https://api.example.com/"} if kind == "web" else {}
    for typed in (CANARY, f"#{CANARY}", f"sqlite:///{CANARY}", f"{CANARY} {CANARY}"):
        with pytest.raises(ValueError, match="never the value itself") as e:
            overlay(kind, **{key: typed}, **more)
        assert CANARY not in str(e.value)


def test_an_overlay_needs_a_name_a_description_and_a_standard_role():
    base = user_role("llm")
    for d, message in [({"role": base, "description": "d"}, "needs a name"),
                       ({"name": "mine", "description": "d"}, "needs a name and the standard role"),
                       ({"name": "mine", "role": base}, "needs a description"),
                       ({"name": "mine", "role": "nothing", "description": "d"}, "no standard role"),
                       ({"name": "mine", "role": "lead", "description": "d"}, "root role"),
                       ({"name": "critic", "role": base, "description": "d"}, "already a role"),
                       ({"name": base, "role": base, "description": "d"}, "already a role"),
                       ({"name": "a_2", "role": base, "description": "d"}, "a name is lowercase")]:
        with pytest.raises(ValueError, match=message):
            skills.embedded_skills([d])
    ok = {"name": "one", "role": base, "description": "d"}
    with pytest.raises(ValueError, match="defined twice"):
        skills.embedded_skills([ok, ok])
    with pytest.raises(ValueError, match="no standard role 'one'"):                      # never an overlay of an overlay
        skills.embedded_skills([ok, {"name": "two", "role": "one", "description": "d"}])


def test_notes_are_added_after_the_standard_instructions_and_never_replace_them():
    s = overlay("llm", notes="Paths: /users")
    assert s.instructions.startswith("Standard instructions.") and s.instructions.endswith("Paths: /users")


def test_one_skillset_may_hold_many_roles_of_the_same_kind_each_with_its_own_target_and_token():
    base = user_role("web")
    found = skills.embedded_skills([
        {"name": "crm", "role": base, "description": "c", "endpoint": "https://crm.example.com/"},
        {"name": "shop", "role": base, "description": "s", "endpoint": "https://shop.example.org/", "auth_header": "X-API-Key"},
        {"name": "shared", "role": base, "description": "s", "endpoint": "https://a.example.com/", "auth_token": "@common_key"}])
    assert [(s.sites, params.target(s, "auth_token")) for s in found.values()] == [
        (("crm.example.com",), "crm_auth_token"), (("shop.example.org",), "shop_auth_token"), (("a.example.com",), "common_key")]


# ---------------------------------------------------------------- where a value comes from

def web_role(**more):
    return overlay("web", endpoint="https://api.example.com/", **more)


@pytest.mark.parametrize("values, declared, expected", [
    ({}, None, "mine_auth_token"),                                       # the class default
    ({}, "@declared", "declared"),                                       # the skillset's own role
    ({"auth_token": "@shared"}, None, "mine_auth_token"),                # a shared token is never followed
    ({"auth_token": "@shared"}, "@declared", "declared"),
])
def test_which_value_of_the_env_file_a_roles_token_is(values, declared, expected):
    s = web_role(**({"auth_token": declared} if declared else {}))
    assert params.target(s, "auth_token", values) == expected


@pytest.mark.parametrize("values, expected", [
    ({}, "long"),                                                        # the value on the role
    ({"tone": "short"}, "long"),                                         # a shared value never overrides what a role set itself
])
def test_the_value_a_skillset_role_sets_is_not_overridden_by_a_shared_one(values, expected):
    s = overlay("llm", params={"tone": "long"})
    assert params.resolve(s.params, s.name, values) == ({"tone": expected}, [])


def test_a_parameter_the_role_does_not_set_follows_the_shared_value():
    s = overlay("llm")
    assert params.resolve(s.params, "mine", {})[0] == {"tone": "short"}
    assert params.resolve(s.params, "mine", {"tone": "long"})[0] == {"tone": "long"}


def test_the_token_of_each_role_is_its_own_and_never_a_shared_value():
    s = web_role()
    plain, slots = params.declarations([("mine", s)])
    with pytest.raises(ValueError, match="each role's own"):
        params.check_entry("auth_token", "@k", plain, slots)
    with pytest.raises(ValueError, match="no role.name") as e:
        params.check_entry("mine.auth_token", CANARY, plain, slots)
    assert CANARY not in str(e.value)


# ---------------------------------------------------------------- a shared value never widens a role

def shared(**values):
    return ss.from_dict({"name": "team", "values": values}, files=True)


def under(role, **values):
    token = params.use_layer(values)
    try: return skills.get(role)
    finally: params.reset_layer(token)


def test_a_shared_limit_takes_the_lower_of_the_two():
    base = user_role("web")                                              # max_requests 8
    assert under(base, max_requests=20).max_requests == 8 and under(base, max_requests=3).max_requests == 3
    looped = user_role("repeat")                                         # max_rounds 4
    assert under(looped, max_rounds=9).max_rounds == 4 and under(looped, max_rounds=1).max_rounds == 1


def test_a_shared_list_narrows_a_role_and_one_outside_its_list_is_not_saved():
    web_base, sql_base = user_role("web"), user_role("sql")
    assert under(web_base, sites="example.com").sites == ("example.com",)
    assert under(sql_base, table="codes").table == ("codes",)
    for values, role in (({"sites": "evil.net"}, web_base), ({"table": "secrets"}, sql_base)):
        with pytest.raises(ValueError, match=f"the role {role}"):
            ss.save(shared(**values))


# ---------------------------------------------------------------- a running agent

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("other", KINDS)
def test_an_agent_refuses_a_role_with_a_property_its_class_does_not_declare(kind, other, monkeypatch):
    """Whatever wrote the role: a class never runs one that sets something it would ignore."""
    role = skills.parse(minimal(other))
    monkeypatch.setattr(skills, "get", lambda name: role)
    agent = object.__new__(agent_classes()[kind])
    agent.role = "x"
    extra = P.undeclared(role, P.names(kind))
    if extra:
        with pytest.raises(RuntimeError, match="does not support: " + extra[0]):
            agent.check_properties()
    else:
        agent.check_properties()
    assert P.undeclared(role, P.names(other)) == []


def test_every_built_in_and_user_role_passes_its_own_class():
    for s in skills.load().values():
        assert P.undeclared(s, P.names(s.kind)) == [], s.name
