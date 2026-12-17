"""The properties and credentials of every agent class, as one hierarchy that mirrors the classes, with the defaults hardcoded.

    Agent                every role: its texts, extra credentials, its own parameters
      Plain              handler
        Connector        endpoint, auth, auth_token (credential), max_bytes (no handler: its class is the code)
          API            operations, auth_name, auth_user
          FileStore      store, files, operations (a folder takes no token, so no auth or auth_token)
      LLM                tools, llm_model, llm_key (credential)
        Loop             (nothing more)
          Repeat         worker, check, max_rounds (and no model, so no tools, llm_model or llm_key)
        SQL              a database or a connection (credential), table
        Web              sites, search, max_requests, endpoint, auth_header, auth_token (credential)

Each class here states what it **needs** (a role cannot do without), what it **accepts** (may be set, with a default) and,
with `one_of`, a group of which exactly one is needed; it gets everything of the class above it, minus what it `drops`. Each
agent class points at its own (`declares`, functions.core), and everything that sets a property is held to it:

  a skill file            may only hold the properties of its class, and gets its defaults from here (skills.parse)
  a skillset's own role   may only set what its standard role's class lets a skillset set, never to more (skills.overlay)
  the settings            parameters are declared per role (`param.<name>`); credentials are slots (functions.params)
  the minimum of a kind   is read from here (functions.requirements)
  a running agent         refuses a role that sets a property its class does not declare (Agent.check_ready)

A property belongs to one group: **skill** (what the role is and can do), **setting** (what can be configured) or
**credential** (secret). Any property a skillset may set takes a literal or `@name` (a value in .env, functions.refs); a
credential takes only `@name`. `skillset` says what a role of a skillset may do with it: describe (its own text), narrow (less
than the standard role), point (which database, address, credential or value) or nothing (fixed). `shared` says that the
`values` section of a skillset may set it for every role that has it.

It is here and not in the agent modules because the main build must be able to read all of it without importing the sql and web
classes, which live in their own executables. Nothing is imported here."""
from dataclasses import dataclass

SKILL, SETTING, CREDENTIAL = "skill", "setting", "credential"
GROUPS = (SKILL, SETTING, CREDENTIAL)
FIXED, DESCRIBE, NARROW, POINT = "fixed", "describe", "narrow", "point"

DEFAULT_KIND = "llm"
DEFAULT_ROUNDS = 3                   # rounds a repeat role runs when it does not say
DEFAULT_REQUESTS = 10                # web requests one task of a web role may make when it does not say
DEFAULT_BYTES = 2_000_000            # the largest answer or file a connector reads; also the most a role may say
MAX_RESULT_TOKENS = 16_000           # the highest max_result_tokens a role may say: what one model turn can give (llm.ANSWER_TOKENS)
DEFAULT_FILES = "*.txt, *.md, *.csv, *.tsv, *.json, *.xml, *.yaml, *.yml, *.log"      # the files a file store gives out


# What a level may give a guardrail (functions.guards): how two values of it are put together is by its form, and every form
# can only get tighter. FLAG: yes wins. NUMBER: the lower wins. DENY: names are added. ALLOW: only what both name. PATTERNS:
# what is read must be allowed by every list.
FLAG, NUMBER, DENY, ALLOW, PATTERNS = "flag", "number", "deny", "allow", "patterns"


@dataclass(frozen=True)
class Guard:
    name: str
    form: str
    text: str                        # what it does, in a line
    least: int = 1                   # NUMBER: the smallest value that means something


MAX_SECONDS = Guard("max_seconds", NUMBER, "stop at the deadline")
DENY_ROLES = Guard("deny_roles", DENY, "these roles refuse the task")
READ_ONLY = Guard("read_only", FLAG, "nothing that changes data is offered or run")
NO_NETWORK = Guard("no_network", FLAG, "no web or API role, no MCP server, no function marked as using the network")
MAX_BYTES = Guard("max_bytes", NUMBER, "a smaller answer or file limit")
OPERATIONS = Guard("operations", ALLOW, "only these calls")
FILES = Guard("files", PATTERNS, "only these files")
MAX_TOKENS = Guard("max_tokens", NUMBER, "stop before the next model call once this many tokens are used")
MAX_STEPS = Guard("max_steps", NUMBER, "at most this many model turns")
NO_QUESTIONS = Guard("no_questions", FLAG, "no question to the human, so what needs their approval is refused")
DENY_TOOLS = Guard("deny_tools", DENY, "these tools are not offered and not run")
MAX_DEPTH = Guard("max_depth", NUMBER, "how deep sub-agents may nest", least=0)
MAX_CHILDREN = Guard("max_children", NUMBER, "sub-agents one agent starts at a time", least=0)
MAX_AGENTS = Guard("max_agents", NUMBER, "sub-agents the task may start", least=0)
MAX_ROUNDS = Guard("max_rounds", NUMBER, "at most this many rounds")
TABLE = Guard("table", ALLOW, "only these tables")
SITES = Guard("sites", PATTERNS, "only these sites")
MAX_REQUESTS = Guard("max_requests", NUMBER, "at most this many web requests")


@dataclass(frozen=True)
class Property:
    name: str
    label: str                       # on a form
    text: str                        # what it is, in a line
    group: str = SKILL
    skillset: str = FIXED            # what a skillset's role may do with it
    default: object = None           # hardcoded: what a role that does not set it gets (None: it has to be given, or has none)
    skill_file: bool = True          # it may be written in a skill file
    per_role: bool = False           # a credential: each role has its own stored one, never a shared one
    shared: bool = False             # a skillset's `values` may set it for every role that has it


_GUARD = dict(group=SETTING, skillset=NARROW)
_SECONDS = Property("max_seconds", "Max seconds", "guardrail: how long one task may take", **_GUARD)
_READ_ONLY = Property("read_only", "Read only", "guardrail (yes): nothing that changes data is offered or run", **_GUARD)
_NO_NETWORK = Property("no_network", "No network", "guardrail (yes): no MCP server and no function that uses the network", **_GUARD)


class Agent:
    """What every agent needs and accepts."""
    kind = ""
    needs = (
        Property("name", "Name", "the role's name, also its file name", skillset=DESCRIBE),
        Property("description", "Description", "what the role is, in a line", skillset=DESCRIBE),
        Property("use_when", "Use when", "when the planner should pick it", skillset=DESCRIBE),
        Property("avoid_when", "Avoid when", "when it should not", skillset=DESCRIBE),
        Property("asks_user", "Asks the user", "whether and when it asks the human: one of the fixed texts"),
        Property("runnable", "Runnable", "module.path:Class that runs it"),
        Property("input", "Input", "what the task must contain, and its format"),
        Property("output", "Output", "the format of the result"),
    )
    accepts = (
        Property("kind", "Kind", "which agent class runs it", default=DEFAULT_KIND),
        Property("returns", "Returns", "what its result is: text, or json (checked before it is sent; a result that is not JSON "
                 "fails the task)", default="text"),
        Property("credentials", "Credentials", "names of extra credentials it holds", CREDENTIAL, NARROW, default=()),
        Property("spawnable", "Spawnable", "no: the planner never picks it", default="yes"),
        Property("param", "Parameters", "its own settings, each declared as param.<name>", SETTING, POINT, shared=True),
        _SECONDS,
    )
    one_of: tuple = ()
    drops: tuple = ()                # names a class above accepts that this one does not
    foreign = ""                     # what to say when another kind sets one of this kind's own properties
    # guardrails: what holds an agent of this class whatever anyone says (fixed), what a role, a skillset or a task may
    # tighten (guards, enforced by the class), and why one of the others cannot concern it (cannot; a test keeps every
    # guardrail on one side or the other for every kind)
    fixed: tuple = ("runs only a role of the catalog that the skillset allows", "credentials are removed from all it sends")
    guards: tuple = (MAX_SECONDS, DENY_ROLES)
    cannot: dict = {
        "max_bytes": "it reads nothing through a connector", "operations": "it has no operations", "files": "it reads no file store",
        "max_tokens": "it calls no model", "max_steps": "it calls no model", "no_questions": "it never asks",
        "deny_tools": "no model picks its tools", "max_depth": "it starts no agents", "max_children": "it starts no agents",
        "max_agents": "it starts no agents", "max_rounds": "it runs no rounds", "table": "it has no database tools",
        "sites": "it reads no web pages", "max_requests": "it makes no web requests"}


class Plain(Agent):
    kind = "plain"
    needs = (Property("handler", "Function", "module.path:function, registered with @tool"),)
    accepts = (_READ_ONLY, _NO_NETWORK)
    foreign = "only a plain skill has a handler"
    fixed = ("its input is checked against the function's schema", "a call times out")
    guards = (READ_ONLY, NO_NETWORK)


_TOKEN = Property("auth_token", "Token", "the token of the site or API it calls; each role has its own", CREDENTIAL, POINT,
                  default="@{role}_auth_token", skill_file=False, per_role=True)


class Connector(Plain):
    """An agent that reaches one configured outside system: no model, the task is one call. The base of API and FileStore; no
    role is of this class itself."""
    kind = ""
    needs = (Property("endpoint", "Endpoint", "the address of the one system it reaches: an https address, or @name of a folder",
                      SETTING, POINT),)
    accepts = (Property("auth", "Authentication", "none, bearer, header, query or basic", SETTING, POINT, default="none"),
               _TOKEN,
               Property("max_bytes", "Max size", "the largest answer or file it reads, in bytes", SETTING, NARROW, default=DEFAULT_BYTES,
                        shared=True))
    drops = ("handler",)
    fixed = ("its address and key come from configuration only",)
    guards = (MAX_BYTES,)


class API(Connector):
    kind = "api"
    needs = (Property("operations", "Operations", "the calls it offers, each `operation.<name>: GET /path?x={x}`", SETTING, NARROW),)
    accepts = (Property("auth_name", "Key name", "the header or query parameter the key goes in (auth: header or query)", SETTING,
                        POINT, default=""),
               Property("auth_user", "User name", "the user name of auth: basic", SETTING, POINT, default=""))
    foreign = "only an api skill has auth, auth_name and auth_user"
    fixed = ("GET only, no redirects, public addresses only",)
    guards = (OPERATIONS, NO_NETWORK)


class FileStore(Connector):
    kind = "files"
    needs = ()
    accepts = (Property("store", "Store type", "what kind of file store it is: folder", default="folder"),
               Property("files", "Files", "the files it reads: names or paths with wildcards, such as budget.csv or reports/*.csv",
                        SETTING, NARROW, default=DEFAULT_FILES),
               Property("operations", "Operations", "which of list, find and read it offers", SETTING, NARROW, default="list, find, read"))
    drops = ("auth", "auth_token")
    foreign = "only a files skill has store and files"
    fixed = ("it only reads, inside its folder, and never gives key-like or hidden files",)
    guards = (OPERATIONS, FILES)


class LLM(Agent):
    kind = "llm"
    needs = ()
    accepts = (Property("tools", "Tools", "names of registered tools its model may call", skillset=NARROW, default=()),
               Property("mcp", "MCP servers", "the tools of saved MCP servers it may call, one line per server: "
                        "`mcp.<server>: tool, tool`; a skillset's role narrows them with `tools`", default=(), skill_file=False),
               Property("llm_model", "Model", "the model it runs on", SETTING, POINT, default="@llm_model", shared=True),
               Property("llm_key", "Model key", "the API key of that model; without one the offline stand-in answers", CREDENTIAL, POINT,
                        default="@llm_key", shared=True),
               Property("max_result_tokens", "Max result size", "how long its result may be, in tokens (about 4 characters each): its "
                        "model is told to compress to that and asked once more when it is longer; a result is never cut", SETTING,
                        POINT, shared=True),
               Property("max_tokens", "Max tokens", "guardrail: the tokens one task may use, sub-agents included", **_GUARD),
               Property("max_steps", "Max steps", "guardrail: the model turns one task may take", **_GUARD),
               _READ_ONLY, _NO_NETWORK)
    fixed = ("its model calls only registered tools", "a limit of model turns", "at most 2 questions to the human",
             "a call that changes data on an MCP server needs the human's yes", "an answer that was cut off fails the task")
    guards = (MAX_TOKENS, MAX_STEPS, NO_QUESTIONS, DENY_TOOLS, READ_ONLY, NO_NETWORK)


class Loop(LLM):
    kind = "loop"
    accepts = (Property("max_depth", "Max depth", "guardrail: how deep its sub-agents may nest (0: none)", **_GUARD),
               Property("max_children", "Max at a time", "guardrail: sub-agents it starts at a time", **_GUARD),
               Property("max_agents", "Max agents", "guardrail: sub-agents one task may start", **_GUARD))
    fixed = ("depth 2, 4 sub-agents at a time, 12 in all",)
    guards = (MAX_DEPTH, MAX_CHILDREN, MAX_AGENTS)


class Repeat(Loop):
    kind = "repeat"
    needs = (Property("worker", "Worker role", "the role that does the task each round"),
             Property("check", "Checker role", "the role that says whether it is done"))
    accepts = (Property("max_rounds", "Max rounds", "how many rounds at most", SETTING, NARROW, default=DEFAULT_ROUNDS, shared=True),)
    drops = ("tools", "mcp", "llm_model", "llm_key", "max_result_tokens", "max_steps")
    foreign = "only a repeat skill has worker, check and max_rounds"
    fixed = ("at most 10 rounds",)
    guards = (MAX_ROUNDS,)
    cannot = {"max_steps": "it has no model turns of its own", "no_questions": "it never asks on its own",
              "deny_tools": "it has no tools"}


class SQL(LLM):
    kind = "sql"
    needs = ()
    one_of = (Property("database", "Database file", "a SQLite file in the work area; or give a connection instead", SETTING, POINT,
                       shared=True),
              Property("connection", "Connection", "@name of the value that holds the connection string", CREDENTIAL, POINT, shared=True))
    accepts = (Property("table", "Table(s)", "the only table(s) it may use, comma-separated; without it any table of the database",
                        SETTING, NARROW, default=(), shared=True),)
    drops = ("mcp",)
    foreign = "only a sql skill has a database, a connection or a table"
    fixed = ("no delete, drop or raw SQL", "values are bound and type-checked", "each write is one transaction")
    guards = (TABLE,)


class Web(LLM):
    kind = "web"
    needs = (Property("sites", "Sites", "* or the domains it may read", SETTING, NARROW, shared=True),)
    accepts = (
        Property("search", "Search", "brave (a web search) or site (searches the one site the task names), if it may search", default=""),
        Property("max_requests", "Max requests", "web requests one task may make", SETTING, NARROW, default=DEFAULT_REQUESTS,
                 shared=True),
        Property("endpoint", "Endpoint", "the https address of the API or site it calls; it then reads that host only", SETTING,
                 POINT, default=""),
        Property("auth_header", "Token header", "the header its token goes in (default: Authorization: Bearer)", SETTING, POINT,
                 default=""),
        _TOKEN,
    )
    drops = ("mcp",)
    foreign = "only a web skill has sites, search, max_requests, endpoint and auth_header"
    fixed = ("public addresses only", "robots.txt, size, time and rate limits", "it only reads")
    guards = (SITES, MAX_REQUESTS)


CLASSES = (Plain, Connector, API, FileStore, LLM, Loop, Repeat, SQL, Web)       # the hierarchy, for the document
DECLARATIONS: dict[str, type[Agent]] = {c.kind: c for c in (Plain, LLM, Loop, Repeat, SQL, Web, API, FileStore)}   # as skills.KINDS
CONNECTORS = tuple(k for k, c in DECLARATIONS.items() if issubclass(c, Connector))   # the kinds that reach one configured system
COMMON = Agent.needs                                                  # what every role must say


def chain(cls: type[Agent]) -> list[type[Agent]]:
    """The classes of `cls`, the top one first."""
    return [c for c in reversed(cls.__mro__) if issubclass(c, Agent)]


def declared(cls: type[Agent]) -> tuple[Property, ...]:
    """Every property of a class: its own and those of the classes above, without the ones it drops."""
    out = {}
    for c in chain(cls):
        for name in c.__dict__.get("drops", ()):
            out.pop(name, None)
        for p in (*c.__dict__.get("needs", ()), *c.__dict__.get("one_of", ()), *c.__dict__.get("accepts", ())):
            out[p.name] = p
    return tuple(out.values())


ALL: tuple[Property, ...] = tuple({p.name: p for c in (Agent, *DECLARATIONS.values()) for p in declared(c)}.values())
BY_NAME: dict[str, Property] = {p.name: p for p in ALL}


def of(kind: str) -> tuple[Property, ...]:
    """The properties a role of this kind supports."""
    return declared(DECLARATIONS[kind])


def names(kind: str) -> tuple[str, ...]:
    return tuple(p.name for p in of(kind))


def needed(kind: str) -> tuple[str, ...]:
    """The names a role of this kind cannot do without (the one_of group aside)."""
    mine = names(kind)
    return tuple(p.name for c in chain(DECLARATIONS[kind]) for p in c.__dict__.get("needs", ()) if p.name in mine)


def one_of(kind: str) -> tuple[str, ...]:
    return tuple(p.name for p in DECLARATIONS[kind].one_of)


def defaults(kind: str) -> dict:
    """The hardcoded default of every property of this kind that has one."""
    return {p.name: p.default for p in of(kind) if p.default is not None}


def default(name: str):
    return BY_NAME[name].default


def per_role() -> frozenset[str]:
    """The credentials each role has its own of."""
    return frozenset(p.name for p in ALL if p.per_role)


def shared() -> tuple[str, ...]:
    """The properties a skillset's `values` may set (besides role parameters)."""
    return tuple(p.name for p in ALL if p.shared and p.name != "param")


def secrets() -> frozenset[str]:
    """The properties whose value is secret, so only `@name` is accepted."""
    return frozenset(p.name for p in ALL if p.group == CREDENTIAL and p.name != "credentials")


def owners(name: str) -> tuple[str, ...]:
    """The kinds that support the property."""
    return tuple(k for k in DECLARATIONS if name in names(k))


def skill_file_keys() -> tuple[str, ...]:
    """The keys a skill file may hold besides `spawnable` and the `param.<name>` lines, in the order they are written."""
    return tuple(p.name for p in ALL if p.skill_file and p.name not in ("spawnable", "param"))


def settable(kind: str) -> tuple[str, ...]:
    """The properties a skillset's role based on a role of this kind may set."""
    return tuple(p.name for p in of(kind) if p.skillset != FIXED)


def guards_of(cls: type[Agent]) -> tuple[tuple[Guard, ...], dict]:
    """(the guardrails the class enforces, its own and inherited; why each of the others cannot concern it)."""
    have, why = {}, {}
    for c in chain(cls):
        for g in c.__dict__.get("guards", ()):
            have[g.name] = g
            why.pop(g.name, None)
        for name, reason in c.__dict__.get("cannot", {}).items():
            have.pop(name, None)
            why[name] = reason
    return tuple(have.values()), {n: w for n, w in why.items() if n not in have}


def fixed_of(cls: type[Agent]) -> tuple[str, ...]:
    """What holds every agent of the class, whatever a role, a skillset or a task says."""
    return tuple(line for c in chain(cls) for line in c.__dict__.get("fixed", ()))


ALL_GUARDS: dict[str, Guard] = {g.name: g for c in (Agent, *CLASSES) for g in c.__dict__.get("guards", ())}


def table(kind: str) -> list[dict]:
    """The declaration of a kind as plain data, for the pages: each property with the class that declares it."""
    by = {p.name: c.__name__ for c in chain(DECLARATIONS[kind])
          for p in (*c.__dict__.get("needs", ()), *c.__dict__.get("one_of", ()), *c.__dict__.get("accepts", ()))}
    def show(p: Property) -> str:
        v = p.default
        return "" if v in (None, "", ()) else str(v)
    return [{"name": p.name, "label": p.label, "group": p.group, "text": p.text, "skillset": p.skillset, "default": show(p),
             "shared": p.shared,
             "needed": p.name in needed(kind), "one_of": p.name in one_of(kind), "from": by[p.name]} for p in of(kind)]


# ---------------------------------------------------------------- the hierarchy as a document

def _parent(cls: type[Agent]) -> type[Agent] | None:
    return next((c for c in cls.__mro__[1:] if issubclass(c, Agent)), None)


def _tree(cls: type[Agent], depth: int = 0) -> list[str]:
    own = [p for p in (*cls.__dict__.get("needs", ()), *cls.__dict__.get("one_of", ()), *cls.__dict__.get("accepts", ()))]
    creds = [p.name for p in own if p.group == CREDENTIAL]
    others = [p.name for p in own if p.group != CREDENTIAL]
    line = f"{'  ' * depth}{cls.__name__}"
    bits = ([f"properties: {', '.join(others)}"] if others else []) + ([f"credentials: {', '.join(creds)}"] if creds else [])
    if cls.__dict__.get("drops"): bits.append(f"not: {', '.join(cls.drops)}")
    out = [f"{line:<16}{'; '.join(bits) or '(nothing more)'}"]
    for child in (c for c in CLASSES if _parent(c) is cls):
        out += _tree(child, depth + 1)
    return out


def _rows(cls: type[Agent]) -> list[str]:
    needs = {p.name for p in cls.__dict__.get("needs", ())}
    one = {p.name for p in cls.__dict__.get("one_of", ())}
    out = ["| Name | Group | Needed | Default | A skillset role may | Shared | What it is |", "|---|---|---|---|---|---|---|"]
    for p in (*cls.__dict__.get("needs", ()), *cls.__dict__.get("one_of", ()), *cls.__dict__.get("accepts", ())):
        value = "" if p.default in (None, "", ()) else f"`{p.default}`"
        must = "yes" if p.name in needs else "one of the group" if p.name in one else ""
        may = "" if p.skillset == FIXED else p.skillset
        name = "param.<name>" if p.name == "param" else p.name
        out.append(f"| `{name}` | {p.group} | {must} | {value} | {may} | {'yes' if p.shared else ''} | {p.text.replace('|', '/')} |")
    return out


def markdown() -> str:
    """PROPERTIES.md: the hierarchy of properties and credentials, generated from the classes above so it cannot drift.
    `python -m skills --properties PROPERTIES.md` writes it; a test keeps the checked-in copy in step."""
    out = [
        "# Properties and credentials of the agent classes", "",
        "Generated from `src/functions/properties.py` by `python -m skills --properties PROPERTIES.md`. Do not edit it by hand.", "",
        "Every agent class declares what it **needs**, what it **accepts** and the **defaults**. A class has everything of the",
        "class above it. Nothing outside the declaration can be set: not in a skill file, not by a role of a skillset, and a",
        "running agent refuses a role that sets a property its class does not declare.", "",
        "## The hierarchy", "", "```", *_tree(Agent), "```", "",
        "## The three groups", "",
        "| Group | What it is | What may be written |", "|---|---|---|",
        "| skill | what the role is and can do: texts, code, tools | a literal; in a skillset also `@name` |",
        "| setting | what can be configured: limits, what it works on, its parameters | a literal or `@name` |",
        "| credential | **secret** | only `@name` |", "",
        "`@name` is a value in `.env`.", "",
        "## Where a property's value comes from", "",
        "Five levels; **the highest one that sets a property wins**.", "",
        "```",
        "level 4   skillset role      a role of the skillset's own (`overlays`)",
        "level 3   skillset values    `values`: shared by every role that has the property",
        "level 2   standard role      its skill file",
        "level 1   class default      hardcoded below",
        "level 0   .env               what `@name` refers to",
        "```", "",
        "- A level may write a literal or `@name`; a credential only `@name`.",
        "- **Shared** properties (the column below, and every role parameter) may be set in `values`; the others only per role.",
        "- A shared value never widens a role: for a limit the lower number wins, and a site or table outside the role's own list",
        "  is refused when the skillset is saved. `max_result_tokens` is a size, not a permission: the highest level that sets it",
        "  wins, up or down.",
        "- A name that is not in `.env` stops the role (it refuses its tasks), except the defaults `@llm_key` and `@llm_model`:",
        "  without them the offline stand-in answers and the built-in model name is used.", "",
        "## The guards", "",
        "- `BOOTAGENTS_*` and `A2A_*` are settings of the program: no property may refer to them.",
        "- A model key is named `llm_key...`, and only `llm_key` may refer to such a name.",
        "- A property that is not a credential cannot refer to a name that a credential uses, or one ending in `_key`, `_token`,",
        "  `_secret` or `_password`.",
        "- A value never comes from a task, a message or a model, and a secret is never in a skill, a log or a page.", "",
        "## What a skillset may do", "",
        "| Word | Meaning |", "|---|---|",
        "| describe | give its own role a name and texts |",
        "| narrow | less than the standard role has: fewer tools, fewer sites or tables, a lower limit |",
        "| point | say which database, address, credential, model or parameter value it works with |",
        "| (empty) | fixed: a skillset cannot set it (kind, code, instructions) |", "",
        "Notes added by a skillset role follow the standard instructions; they never replace them.", "",
    ]
    out += [
        "## Guardrails", "",
        "Guardrails are built into the agent classes. Four levels, **each only tighter** than the one before:", "",
        "1. **the class**: fixed in code, nothing turns it off;",
        "2. **the role**: properties in its skill file (`read_only: yes`, `max_tokens: 50000`, and `asks_user: never`);",
        "3. **the skillset**: its limits, and its own roles narrowing a standard one;",
        "4. **the task**: the guardrails sent with it (the task request), for that task only.", "",
        "An agent hands what holds it on to every sub-agent it starts.", "",
        "| Class | Always on | A role, skillset or task may tighten |", "|---|---|---|",
        *[f"| {c.__name__} | {'; '.join(c.__dict__.get('fixed', ())) or '(as the class above)'} | "
          f"{', '.join(f'`{g.name}`' for g in c.__dict__.get('guards', ()))} |" for c in (Agent, *CLASSES)], "",
        "A class has everything of the class above it. A kind that drops an inherited guardrail says why in `cannot`.", "",
    ]
    for cls in (Agent, *CLASSES):
        parent = _parent(cls)
        title = ("Agent (every role)" if cls is Agent else f"{cls.__name__} (kind `{cls.kind}`)" if cls.kind
                 else f"{cls.__name__} (the base of the classes below it)")
        out += [f"## {title}", ""]
        if parent is not None:
            out += [f"Everything of {parent.__name__}" + (f" except {', '.join(f'`{n}`' for n in cls.drops)}" if cls.__dict__.get("drops") else "")
                    + ", and:" if _rows(cls)[2:] else f"Everything of {parent.__name__}, and nothing more.", ""]
        if _rows(cls)[2:]:
            out += [*_rows(cls), ""]
    out += [
        "## Credential slots", "",
        "A role reads a secret through a **slot**: the name its code uses. Which value in `.env` the slot means is configuration.", "",
        "| Slot | Declared by | Name in `.env` unless a level says otherwise |", "|---|---|---|",
        "| the names a handler or tool declares, and `credentials` | any role | the same name |",
        "| a parameter of type `secret` | any role | its `default=@name`, else the same name |",
        "| `connection` | SQL | the name the role gives |",
        "| `llm_key` | LLM, Loop, SQL, Web | `llm_key` |",
        "| `auth_token` | Web (an endpoint, a search, or a site search that lists its sites), API (`auth` other than none) | `<role>_auth_token`: one per role |",
        "",
        "`auth_token` can only be pointed by a skillset role, so one token never reaches two services.", "",
    ]
    return "\n".join(out)


# the fields of a parsed skill that hold a property (the others every kind has)
_SKILL_FIELDS = ("handler", "tools", "worker", "check", "max_rounds", "database", "connection", "table", "sites", "search",
                 "max_requests", "endpoint", "auth_header", "llm_model", "llm_key", "max_result_tokens", "auth", "auth_name", "auth_user", "operations",
                  "max_bytes", "store", "files", "mcp", "max_seconds", "read_only", "no_network", "max_tokens", "max_steps",
                  "max_depth", "max_children", "max_agents")


def undeclared(skill, supports) -> list[str]:
    """The properties a parsed skill sets that `supports` (the names an agent class declares) does not have."""
    return [n for n in _SKILL_FIELDS if getattr(skill, n, None) not in (None, False, "", ()) and n not in supports]
