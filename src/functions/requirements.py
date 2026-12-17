"""The minimum a skill must say for each kind of agent, and what an agent needs at run time to be able to work.

One table (`KINDS`) is the source for the parser's extra checks, the form on the Skills page, the docs and the tests; a new
agent type adds its entry (a test fails while a kind of `functions.agents.IMPLEMENTATIONS` has none).

Two layers, because a skill file can be right and the machine it runs on still not be ready:

  static   what the skill file itself must contain: `static_problems(fields, instructions)` lists *every* problem at once
           (the form shows them all), and `check(skill)` is the same on a parsed skill. A user skill must pass it; a
           built-in one is checked by a test.
  runtime  what must exist where the agent runs: `runtime_problems(skill)`. Each problem has a level. An **error** means the
           agent cannot do its job (a sql role without its connection credential, a handler that does not import, a repeat
           role without its worker): the agent reports it, refuses its tasks, and loop agents stop offering the role to the
           planner and say why. A **warning** is something that will make one tool fail at the moment it is called (the
           brave key of a web search, a credential a tool reads) and does not stop the agent.

A skillset (functions.skillset) can only narrow, so it can also make a role unusable: `blocked_roles(rules)` lists the roles
that cannot work under it, because it refuses a credential they need, and `skillset_warnings(rules)` also names the tools it
refuses that a role is built on. Messages never contain a credential value."""
import re
from collections import namedtuple

from functions import api, guards, params, properties, refs, results, stores, vault

Field = namedtuple("Field", "key label hint")
Problem = namedtuple("Problem", "level text")             # level: "error" | "warning"


def _field(p) -> Field:
    return Field(p.name, p.label, p.text)


COMMON = tuple(_field(p) for p in properties.COMMON)

# What "Asks the user" may say: a fixed choice, so the planner reads the same words for the same behaviour everywhere.
ASKS_USER = ("never", "only if essential information is missing", "only if it is unclear which item is meant")

def _spec(kind: str) -> dict:
    """What a kind needs and may hold besides what every role says, from its declaration (functions.properties)."""
    declaration, group = properties.DECLARATIONS[kind], properties.one_of(kind)
    own = [p for p in properties.of(kind) if p.skill_file and p not in properties.COMMON
           and p.name not in ("kind", "returns", "spawnable", "param", "credentials")]       # (the form grants no extra credentials unseen)
    spec = dict(required=tuple(_field(p) for p in own if p.name in properties.needed(kind) or p.name in group),
                optional=tuple(_field(p) for p in own if p.name not in properties.needed(kind) and p.name not in group),
                only={p.name: declaration.foreign for p in own if declaration.foreign and properties.owners(p.name) == (kind,)})
    return {**spec, **({"one_of": group} if group else {})}


KINDS = {kind: _spec(kind) for kind in properties.DECLARATIONS}
# the fields of kind X that mean nothing in kind Y: the properties only one kind declares
_OWNED = {name: kind for kind, spec in KINDS.items() for name in spec["only"]}


def table() -> dict:
    """The requirements as plain data, per kind (what `/api/skill-options` gives the form and the docs quote)."""
    def fields(items): return [{"key": f.key, "label": f.label, "hint": f.hint} for f in items]
    return {kind: {"required": fields(spec["required"] if not spec.get("one_of") else ()),
                   "one_of": [f.key for f in spec["required"] if f.key in spec.get("one_of", ())],
                   "optional": fields(spec["optional"]), "body": spec.get("body", "")} for kind, spec in KINDS.items()} | {
        "common": {"required": fields(COMMON)}}


# ---------------------------------------------------------------- static: what the file must say

def _filled(value) -> bool:
    if isinstance(value, (list, tuple)): return any(str(v).strip() for v in value)
    return value is not None and value is not False and bool(str(value).strip())


def static_problems(fields: dict, instructions: str) -> list[str]:
    """Everything wrong with a skill's fields and instructions, all at once ([] if it is complete). The fields are as written
    in the file (`kind`, `database`, ... ; lists and booleans are accepted too)."""
    kind = str(fields.get("kind") or "llm").strip()
    if kind not in KINDS:
        return [f"kind must be one of {', '.join(KINDS)}, not {kind!r}"]
    problems = []
    missing = [f.label for f in COMMON if not _filled(fields.get(f.key))]
    if missing:
        problems.append(f"missing: {', '.join(missing)}")
    spec = KINDS[kind]
    if kind == "api" and any(str(k).startswith("operation.") and _filled(v) for k, v in fields.items()):
        fields = {**fields, "operations": "written one per line"}
    one_of = spec.get("one_of", ())
    absent = [f.label for f in spec["required"] if f.key not in one_of and not _filled(fields.get(f.key))]
    if absent:
        problems.append(f"a {kind} skill also needs: {', '.join(absent)}")
    if one_of:
        given = [k for k in one_of if _filled(fields.get(k))]
        names = " or ".join(next(f.label.lower() for f in spec["required"] if f.key == k) for k in one_of)
        if not given:
            problems.append(f"a {kind} skill needs a {names}")
        elif len(given) > 1:
            problems.append(f"give a {names}, not both")
    for key, owner in _OWNED.items():
        if owner != kind and _filled(fields.get(key)):
            problems.append(KINDS[owner]["only"][key])
    asks = str(fields.get("asks_user") or "").strip()
    if asks and asks not in ASKS_USER:
        problems.append(f"asks the user must be one of: {'; '.join(ASKS_USER)} (not {asks!r})")
    returns = str(fields.get("returns") or "").strip().lower()
    if returns and returns not in results.RETURNS:
        problems.append(f"returns must be one of {', '.join(results.RETURNS)}, not {returns[:40]!r}")
    if not str(instructions or "").strip():
        problems.append("the instructions are empty")
    problems += guard_problems(fields, kind)
    return list(dict.fromkeys(problems))


def _yes(value) -> bool:
    return value is True or str(value or "").strip().lower() in ("yes", "true")


def guard_problems(fields: dict, kind: str) -> list[str]:
    """What a role asks for that its own guardrails forbid: a read_only role with a tool that changes data, a no_network role
    of a kind, a function or a server that is nothing but network."""
    from functions import tools
    read_only, offline = _yes(fields.get("read_only")), _yes(fields.get("no_network"))
    if not (read_only or offline):
        return []
    out = []
    if offline and kind in guards.NETWORK_KINDS:
        out.append(f"no_network: a {kind} role does nothing but use the network")
    if offline and any(str(k).startswith("mcp.") and _filled(v) for k, v in fields.items()):
        out.append("no_network: an MCP server is reached over the network")
    named = fields.get("tools") or ""
    named = named.split(",") if isinstance(named, str) else named
    found = []
    for name in (str(n).strip() for n in named):
        try: found.append(tools.get(name))
        except Exception: pass                   # an unknown tool is reported where the tools are checked
    if handler := str(fields.get("handler") or "").strip():
        try: found.append(tools.resolve_handler(handler))
        except Exception: pass
    for t in found:
        if read_only and t.writes:
            out.append(f"read_only: the role has {t.name}, which changes data")
        if offline and t.network:
            out.append(f"no_network: the role has {t.name}, which uses the network")
    return out


def check(skill) -> list[str]:
    """`static_problems` for a parsed skill."""
    fields = {k: getattr(skill, k, "") for k in (*(f.key for f in COMMON), "kind", "handler", "worker", "check", "database", "connection",
                                                  "sites", "search", "endpoint", "auth_header", "auth_name", "auth_user", "store")}
    if skill.kind == "api":
        fields.update(auth=skill.auth, operations=", ".join(n for n, _ in skill.operations))
    if skill.kind == "files":
        fields["files"] = ", ".join(skill.files)
    fields["max_rounds"] = skill.max_rounds or ""
    fields.update(read_only=skill.read_only, no_network=skill.no_network, tools=", ".join(skill.tools))
    fields.update({f"mcp.{server}": ", ".join(chosen) for server, chosen in skill.mcp})
    fields["table"] = ", ".join(getattr(skill, "table", ()))
    fields.update(dict(skill.refs))                                  # a setting written @name is written all the same
    fields.update({prop: f"@{name}" for prop, name in skill.absent})
    if skill.connection: fields["connection"] = "@" + skill.connection
    return static_problems(fields, skill.instructions)


# ---------------------------------------------------------------- runtime: what must exist where it runs

def required_credentials(skill) -> tuple[str, ...]:
    """The credentials without which the role cannot do its job at all (the connection of a sql role); the others a role
    reads (a tool's, the search key) only make the call that uses them fail."""
    connection = (skill.connection,) if getattr(skill, "connection", "") else ()
    key = ()
    if getattr(skill, "kind", "") in properties.owners(refs.MODEL_KEY) and params.target(skill, refs.MODEL_KEY) != refs.MODEL_KEY:
        key = (refs.MODEL_KEY,)                 # a key it is pointed at must be there: without the default one it is offline
    if getattr(skill, "kind", "") in properties.CONNECTORS and skill.auth not in ("", "none"):
        key += ("auth_token",)                  # a connector that authenticates cannot do anything without its key
    if getattr(skill, "mcp", ()):
        from functions import mcp_tools
        key += tuple(sorted(mcp_tools.keys(mcp_tools.kept(skill))))     # a server cannot be called without its key
    return connection + key + tuple(p.name for p in getattr(skill, "params", ()) if p.type == params.SECRET and p.required)


def runtime_problems(skill, held=None) -> list[Problem]:
    """What stops or limits this role here. `held` is the credential names this process holds (default: the vault's)."""
    import skills
    from functions import sql, tools
    held = set(vault.held() if held is None else held)
    out = []
    def error(text): out.append(Problem("error", text))
    try:
        needed = skills.credentials_of(skill)
    except Exception as e:                       # a handler, tool or worker role that does not exist
        needed = ()
        error(str(e) or type(e).__name__)
    if skill.kind == "plain" and skill.handler:
        try: tools.resolve_handler(skill.handler)
        except Exception as e: error(f"handler {skill.handler} is not usable: {e}")
    for t in skill.tools:
        try: tools.get(t)
        except Exception as e: error(f"tool {t} is not usable: {e}")
    if skill.kind == "repeat":
        for role in (skill.worker, skill.check):
            try:
                other = skills.load()[role]
                if other.kind == "repeat": error(f"{role} is a repeat role and cannot be a worker or checker")
            except KeyError:
                error(f"the role {role} does not exist")
    if skill.mcp:
        from functions import mcp_tools
        for problem in mcp_tools.problems(skill):
            error(problem)
    for problem in guard_problems({"read_only": skill.read_only, "no_network": skill.no_network, "handler": skill.handler,
                                   "tools": skill.tools, **{f"mcp.{s}": ", ".join(c) for s, c in skill.mcp}}, skill.kind):
        error(problem)
    for problem in skill.problems:
        error(problem)
    for prop, name in skill.absent:
        error(f"{prop} refers to @{name}, which is not in .env")
    if skill.kind in properties.CONNECTORS:
        if not skill.endpoint:
            if not any(prop == "endpoint" for prop, _ in skill.absent):
                ref = dict(skill.refs).get("endpoint")
                error(f"endpoint refers to {ref}, which is not in .env" if ref else "it has no endpoint")
        elif skill.kind == "files" and (why := stores.root_problem(skill.endpoint)):
            error(why)
        if skill.kind == "api" and (why := api.auth_problem(skill.auth, skill.auth_name, skill.auth_user)):
            error(why)
    if skill.kind == "sql" and not skill.connection and skill.database:
        try: sql.database_path(skill.database)                      # a plain file name; the file is made when it is first used
        except ValueError as e: error(str(e))
    required = {params.target(skill, slot): slot for slot in required_credentials(skill)}     # (the stored names the slots mean)
    for name, slot in required.items():
        if name not in held:
            what = "connection " if slot == skill.connection else "model key " if slot == refs.MODEL_KEY else ""
            error(f"the {what}credential {name} is not available: set it in .env or on the Setup page")
    if needed:
        for text in params.bad_slots(skill, skills.own_credentials(skill)):
            error(text)
        for name in skills.stored_credentials(skill):
            if name not in held and name not in required and name != refs.MODEL_KEY:      # (no default key: the stand-in)
                out.append(Problem("warning", f"the credential {name} is not available, so what needs it will fail"))
    return out


def errors_of(problems) -> list[str]:
    return [p.text for p in problems if p.level == "error"]


def blocked_roles(rules=None, held=None) -> dict[str, list[str]]:
    """The roles a loop agent must not offer or start here, with the reasons: those with an error of their own (`runtime_problems`)
    and those that need a credential the rules refuse. Never raises for one broken role: that role is the one reported."""
    import skills
    out = {}
    for s in skills.load().values():
        if not s.spawnable or (not skills.configured(s) and not s.absent):
            continue                  # (a standard connector nobody set up is not offered at all: that is not a fault to report)
        why = errors_of(runtime_problems(s, held)) + params.resolve(s.params, s.name)[1]     # (a required parameter without a value)
        if rules is not None:
            why += [f"it needs the credential {n}, which the skillset {rules.name!r} does not allow"
                    for n in (params.target(s, slot) for slot in required_credentials(s) if slot != refs.MODEL_KEY)
                    if not rules.allows_credential(n)]
        if why:
            out[s.name] = why
    return out


def not_ready_rules(rules=None, held=None):
    """A skillset that refuses the roles in `blocked_roles` (with the reasons as its text, which the planner reads), or None if
    every role can work. Combine it with the task's skillset: the roles stay out of the planner's view and are refused if asked for."""
    from functions import skillset
    blocked = blocked_roles(rules, held)
    if not blocked:
        return None
    text = "These roles cannot be used now, so do not plan with them: " + "; ".join(
        f"{role} ({' / '.join(why)})" for role, why in sorted(blocked.items()))
    return skillset.Skillset(name="roles that are not ready", deny_roles=frozenset(blocked), text=text[:skillset.MAX_TEXT])


def skillset_warnings(rules) -> list[str]:
    """What a skillset takes away from the roles it allows, for the page that edits it: a refused credential a role cannot work
    without, and tools a role is built on."""
    import skills
    from functions import sql, web
    out = []
    for s in skills.load().values():
        if not s.spawnable or not rules.allows_role(s.name):
            continue
        for n in (params.target(s, slot) for slot in required_credentials(s) if slot != refs.MODEL_KEY):
            if not rules.allows_credential(n):
                out.append(f"{s.name} needs the credential {n}, which this skillset does not allow: the role cannot work under it")
        listed = set(s.tools)
        if s.mcp:
            from functions import mcp_tools
            listed |= set(mcp_tools.names(s.mcp))
        if s.kind == "sql":
            listed |= set(sql.TOOL_NAMES)
        if s.kind == "web":
            listed |= set(web.SITE_TOOLS) if s.search == "site" else {"web_fetch", "web_tables"} | ({"web_search"} if s.search else set())
        if s.keep_tools is not None:
            listed &= set(s.keep_tools)
        if s.based_on:                                   # a role the skillset itself points somewhere: say when its token or
            for n in (params.target(s, slot) for slot in skills.own_credentials(s) if slot != refs.MODEL_KEY):   # not handed down
                if not rules.allows_credential(n) and n not in (params.target(s, x) for x in required_credentials(s)):
                    out.append(f"{s.name} uses the credential {n}, which this skillset does not allow")
        refused = sorted(t for t in listed if not rules.allows_tool(t))
        if refused:
            denied = [t for t in refused if t in rules.deny_tools]
            why = ("refused by it, under Refused tools" if len(denied) == len(refused)
                   else "not ticked in its tools list" if not denied else "refused, or not ticked in its tools list")
            out.append(f"{s.name} loses the tool(s) {', '.join(refused)} ({why})")
    return out
