"""The standard task contract every agent works to, and the limits that keep spawning bounded.

An agent is handed a Task by its caller (another agent, or the human via the demo). The caller's own task id travels in
the A2A message metadata; everything else about the task comes from how the agent process was started."""
import os
import re
from dataclasses import dataclass
from google.protobuf.json_format import MessageToDict

from functions import properties
from functions import request as requests
from functions import skillset as skillsets

MAX_DEPTH = 2        # the root agent is depth 0; an agent at MAX_DEPTH cannot spawn
MAX_CHILDREN = 4     # sub-agents one agent may start
MAX_AGENTS = 12      # sub-agents a whole request may start, handed down the tree as each agent's budget
MAX_ROUNDS = 10      # the most rounds a repeat role may ask for (each round starts a worker and a checker)
DEFAULT_ROUNDS = properties.DEFAULT_ROUNDS   # rounds a repeat role runs when its skill does not say

SERVICE_VAR = "BOOTAGENTS_SERVICE_ID"     # names the service this stack runs for; set in .env or the environment
SERVICE_KEY = "service_id"                # the metadata key it travels under, on every message between agents
SKILLSET_KEY = "skillset"                 # the metadata key a session's skillset travels under, with each task sent down
REQUEST_KEY = "request"                   # the metadata key the task request travels under, with each task sent down
DEBUG_KEY = "debug"                       # marks a status update that carries a debug record, not a log line
ASK_KEY = "ask"                           # on a question: "caller" when it is for the agent above and goes no further
SERVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}")


def service_id() -> str:
    """The service id from the environment (BOOTAGENTS_SERVICE_ID), or "" if it is not set or not of the form
    letters, digits and . _ : @ / - (1 to 64 characters, starting with a letter or digit): it is stamped on every message
    and written to files, so it is kept plain."""
    value = os.environ.get(SERVICE_VAR, "").strip()
    return value if SERVICE_ID.fullmatch(value) else ""


@dataclass(frozen=True)
class Task:
    id: str                         # this task's A2A task id
    text: str                       # the instruction from the caller
    role: str                       # which skill the agent runs under
    depth: int = 0                  # 0 for the root agent
    budget: int = MAX_AGENTS        # sub-agents this agent and its descendants may still start
    parent_id: str | None = None    # the caller's task id, if the caller is an agent
    brief: str = ""                 # what the caller says came before (earlier tasks and results); "" if nothing
    service_id: str = ""            # the service this task belongs to; it follows the task into every message about it
    skillset: "skillsets.Skillset | None" = None   # the rules in force for this task (None: the whole catalog); see functions.skillset
    request: "requests.Request" = requests.DEFAULT   # what the sender asks of every agent of the task (debug, guardrails)

    @property
    def can_spawn(self) -> bool:
        return self.depth < MAX_DEPTH and self.budget >= 1


def split_budget(budget: int, wanted: int) -> tuple[int, int]:
    """How many children an agent may start now, and the budget each of them gets for its own descendants."""
    n = max(0, min(wanted, MAX_CHILDREN, budget))
    return (n, (budget - n) // n) if n else (0, 0)


def spawn_cost(n: int, child_budget: int, child_depth: int) -> int:
    """Worst-case agents one spawn round can create: the n children, plus what each could start in turn."""
    grandchildren = min(child_budget, MAX_CHILDREN) if child_depth < MAX_DEPTH else 0
    return n * (1 + grandchildren)


def share_budget(budget: int, wants: list) -> tuple[int, list[int]]:
    """How many of the children asked for may start now, and the budget each gets for its own descendants. `wants` has one entry
    per child: 0 for a child that starts nobody (an llm, web, sql or plain agent: it is not given budget it cannot use), a number for
    one that needs at most that many (a repeat agent: its worker and checker each round), None for one that may start any (a loop
    agent). What the children do not take stays with the caller, so it can start more agents after this round."""
    n = max(0, min(len(wants), MAX_CHILDREN, budget))
    wants, rest = list(wants[:n]), budget - n
    give = [0] * n
    for i, w in enumerate(wants):                                    # a fixed need is met first
        if w:
            give[i] = min(w, rest)
            rest -= give[i]
    open_ = [i for i, w in enumerate(wants) if w is None]
    for i in open_:
        give[i] = rest // len(open_)                                 # the rest is shared by the children that may start any
    return n, give


def round_cost(budgets: list[int], child_depth: int) -> int:
    """Worst-case agents one spawn round can create, child by child (see spawn_cost)."""
    return sum(1 + (min(b, MAX_CHILDREN) if child_depth < MAX_DEPTH else 0) for b in budgets)


def format_log(role: str, depth: int, text: str) -> str:
    """One log line. Lines are forwarded verbatim up the tree, so the indent shows who is nested under whom."""
    return "  " * depth + f"[{role}] {text}"


def with_parent(message, parent_id: str):
    """Stamp the caller's task id onto an outgoing message."""
    message.metadata.update({"parent_task": parent_id})
    return message


def parent_id_of(message) -> str | None:
    return MessageToDict(message.metadata).get("parent_task")


def with_service(message, sid: str):
    """Stamp the service id onto a message (nothing if there is none). Every message of a task carries it: the task and
    its answers going down, the log lines, questions, result and failure coming back."""
    if sid: message.metadata.update({SERVICE_KEY: sid})
    return message


def service_of(message) -> str:
    """The service id a message carries, "" if none or not of the plain form."""
    found = str(MessageToDict(message.metadata).get(SERVICE_KEY) or "")
    return found if SERVICE_ID.fullmatch(found) else ""


def with_skillset(message, sk):
    """Stamp a skillset onto a task going down (nothing if there is none, or it restricts nothing and says nothing)."""
    if sk is not None and not sk.is_open: message.metadata.update({SKILLSET_KEY: sk.to_wire()})
    return message


def skillset_of(message):
    """The skillset a task message carries, None if it carries none. ValueError if it has one that is not valid: the
    receiver must then refuse the task, never run it without the rules."""
    found = MessageToDict(message.metadata).get(SKILLSET_KEY)
    return None if found is None else skillsets.from_wire(found)


def with_request(message, request):
    """Stamp a task request onto a task going down (nothing if it asks for nothing)."""
    if request is not None and not request.is_default: message.metadata.update({REQUEST_KEY: request.to_wire()})
    return message


def request_of(message):
    """The task request a message carries (the default one if none). ValueError if it has one that is not valid: the
    receiver must then refuse the task."""
    found = MessageToDict(message.metadata).get(REQUEST_KEY)
    return requests.DEFAULT if found is None else requests.from_wire(found)


def with_brief(message, brief: str):
    """Stamp the earlier conversation onto an outgoing message (nothing if there is none)."""
    if brief: message.metadata.update({"brief": brief})
    return message


def brief_of(message) -> str:
    return str(MessageToDict(message.metadata).get("brief") or "")
