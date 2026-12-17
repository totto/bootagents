"""Guardrails: the limits that hold an agent, as values.

Which class enforces which is declared in functions.properties (`guards`, with `fixed` for what nothing can turn off). This
module holds what a role, a task or both say, and puts them together: every form can only get tighter (yes wins, the lower
number wins, refusals add up, lists of what is allowed meet, and what is read must be allowed by every list). So there is no
way to loosen a guardrail: not from a role, a task, a model or a sub-agent.

An agent hands what holds it on to every sub-agent it starts (functions.request)."""
import re
from dataclasses import dataclass

from functions import properties, sql, stores, web
from functions.properties import ALLOW, DENY, FLAG, NUMBER, PATTERNS

MAX_ITEMS = 100                      # names or patterns in one list
MAX_NUMBER = 1_000_000_000
NAME = re.compile(r"[A-Za-z0-9_]{1,100}")
NETWORK_KINDS = ("web", "api")       # the kinds whose whole job is the network
# the guardrails a role states as properties of its own (the others come from a task, or are a property the role already
# enforces itself, such as its sites or max_rounds)
ROLE_GUARDS = ("max_seconds", "read_only", "no_network", "max_tokens", "max_steps", "max_depth", "max_children", "max_agents")


@dataclass(frozen=True)
class Guards:
    """What is set, as (name, value) pairs in the order of the names. Flags are True, numbers ints, DENY and ALLOW
    frozensets, PATTERNS a tuple of groups (each a tuple of patterns), every one of which has to allow what is read."""
    items: tuple = ()

    def __bool__(self) -> bool:
        return bool(self.items)

    def get(self, name: str, default=None):
        return next((v for n, v in self.items if n == name), default)

    def low(self, name: str, standard):
        """The lower of this guardrail and `standard` (None: no standard limit)."""
        mine = self.get(name)
        return standard if mine is None else mine if standard is None else min(mine, standard)

    def to_dict(self) -> dict:
        out = {}
        for name, value in self.items:
            form = properties.ALL_GUARDS[name].form
            if form in (DENY, ALLOW):
                out[name] = sorted(value)
            elif form == PATTERNS:
                out[name] = [list(group) for group in value]
            else:
                out[name] = value
        return out

    # ---- what they refuse
    def refuses_tool(self, name: str, tool=None) -> str:
        """Why the tool may not be offered or run, "" if it may. `tool` (functions.tools.Tool) says whether it changes
        data or uses the network."""
        if name in self.get("deny_tools", ()):
            return "deny_tools"
        if tool is not None and self.get("read_only") and tool.writes:
            return "read_only"
        if tool is not None and self.get("no_network") and tool.network:
            return "no_network"
        return ""

    def refuses_role(self, skill) -> str:
        """Why no agent of this role may work, "" if it may."""
        denied = self.get("deny_roles", ())
        names = (skill.name, re.sub(r"_\d+$", "", skill.name), getattr(skill, "based_on", ""))     # also a narrowed copy
        if any(n in denied for n in names if n):
            return "deny_roles"
        if self.get("no_network") and skill.kind in NETWORK_KINDS:
            return "no_network"
        return ""


NONE = Guards()


def _make(values: dict) -> Guards:
    return Guards(tuple(sorted(values.items())))


def _strings(name: str, value) -> list[str]:
    if not (isinstance(value, (list, tuple)) and len(value) <= MAX_ITEMS and all(isinstance(i, str) for i in value)):
        raise ValueError(f"the guardrail {name} is a list of at most {MAX_ITEMS} texts")
    return [i.strip() for i in value if i.strip()]


def _group(name: str, value) -> tuple[str, ...]:
    """One list of patterns, checked the way the property of the same name is."""
    items = _strings(name, value)
    if not items:
        raise ValueError(f"the guardrail {name} names nothing")
    if name == "sites":
        return tuple(web.parse_sites(", ".join(items)))
    return tuple(stores.parse_files(", ".join(items)))


def _value(name: str, form: str, least: int, value):
    """One value from a message or a form, checked. None: it says nothing (a flag that is off, an empty refusal list)."""
    if form == FLAG:
        if not isinstance(value, bool):
            raise ValueError(f"the guardrail {name} is true or false")
        return value or None
    if form == NUMBER:
        if not isinstance(value, int) or isinstance(value, bool) or not least <= value <= MAX_NUMBER:
            raise ValueError(f"the guardrail {name} is a whole number from {least}")
        return value
    if form in (DENY, ALLOW):
        items = _strings(name, value)
        if name == "table":
            items = list(sql.parse_tables(", ".join(items)))
        elif any(not NAME.fullmatch(i) for i in items):
            raise ValueError(f"the guardrail {name} is a list of names")
        if form == ALLOW and not items:
            raise ValueError(f"the guardrail {name} names nothing")
        return frozenset(items) or None
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"the guardrail {name} is a list")
    groups = value if value and all(isinstance(g, (list, tuple)) for g in value) else [value]
    if len(groups) > MAX_ITEMS:
        raise ValueError(f"the guardrail {name} has too many lists")
    return tuple(_group(name, g) for g in groups)


def from_dict(doc) -> Guards:
    """Guardrails from a message or a form, strictly: ValueError for a name no class declares or a value of another form.
    The text of a refused value is never repeated."""
    if doc in (None, {}):
        return NONE
    if not isinstance(doc, dict):
        raise ValueError("guardrails are an object of names and values")
    out = {}
    for name, value in doc.items():
        guard = properties.ALL_GUARDS.get(name)
        if guard is None:
            raise ValueError(f"there is no guardrail {str(name)[:40]!r}; they are {', '.join(sorted(properties.ALL_GUARDS))}")
        if (checked := _value(name, guard.form, guard.least, value)) is not None:
            out[name] = checked
    return _make(out)


def combine(a: Guards, b: Guards) -> Guards:
    """Both at once: never looser than either."""
    if not a or not b:
        return a or b
    out = dict(a.items)
    for name, value in b.items:
        if name not in out:
            out[name] = value
            continue
        form, mine = properties.ALL_GUARDS[name].form, out[name]
        out[name] = (True if form == FLAG else min(mine, value) if form == NUMBER else mine | value if form == DENY
                     else mine & value if form == ALLOW else tuple(dict.fromkeys((*mine, *value))))
    return _make(out)


def of_role(skill) -> Guards:
    """The guardrails a role states itself (level 2)."""
    out = {}
    for name in ROLE_GUARDS:
        value = getattr(skill, name, None)
        if value is not None and value is not False:
            out[name] = value
    return _make(out)
