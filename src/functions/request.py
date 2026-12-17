"""The task request: what whoever sends a task asks of every agent that works on it.

It is a fixed, declared list (the fields of `Request`), never free names and values:

    debug        every agent sends back a record of what goes in, what each step does and what comes out (functions.trace)
    guardrails   limits for this task, which can only tighten what the classes, the roles and the skillset already allow
                 (functions.guards)

It travels in the metadata of the message that carries a task. A loop agent stamps every sub-agent task with its own, plus
what holds it itself, so a sub-agent is never looser than its parent. Agents cannot change it and a model cannot set it.
It never holds a role's parameters, values or credentials: those are configuration. A request that does not parse fails
the task, because running it without what was asked for could be wrong."""
import json
import time
from dataclasses import dataclass, replace

from functions import guards

MAX_WIRE = 40_000            # characters of a request in a message


@dataclass(frozen=True)
class Request:
    debug: bool = False
    guardrails: guards.Guards = guards.NONE
    deadline: float | None = None            # when max_seconds runs out, as seconds since 1970: set by the sender

    @property
    def is_default(self) -> bool:
        return not self.debug and not self.guardrails and self.deadline is None

    def to_wire(self) -> str:
        doc = {}
        if self.debug: doc["debug"] = True
        if self.guardrails: doc["guardrails"] = self.guardrails.to_dict()
        if self.deadline is not None: doc["deadline"] = self.deadline
        return json.dumps(doc)


DEFAULT = Request()


def from_dict(doc) -> Request:
    """A request from its plain form; ValueError for an unknown field or a value of the wrong form."""
    if not isinstance(doc, dict):
        raise ValueError("a task request is an object")
    if unknown := sorted(str(k) for k in set(doc) - {"debug", "guardrails", "deadline"}):
        raise ValueError(f"a task request has no field {unknown[0][:40]!r}")
    debug, deadline = doc.get("debug", False), doc.get("deadline")
    if not isinstance(debug, bool):
        raise ValueError("debug is true or false")
    if deadline is not None and (not isinstance(deadline, (int, float)) or isinstance(deadline, bool) or not 0 < deadline < 1e12):
        raise ValueError("the deadline is a time in seconds")
    return Request(debug, guards.from_dict(doc.get("guardrails")), None if deadline is None else float(deadline))


def from_wire(text) -> Request:
    if not isinstance(text, str) or len(text) > MAX_WIRE:
        raise ValueError("the task request in the message is missing or too large")
    try:
        doc = json.loads(text)
    except ValueError:
        raise ValueError("the task request in the message is not JSON") from None
    return from_dict(doc)


def started(request: Request, now: float | None = None) -> Request:
    """The request as it is sent: its `max_seconds` counts from now."""
    limit = request.guardrails.get("max_seconds")
    if limit is None or request.deadline is not None:
        return request
    return replace(request, deadline=(time.time() if now is None else now) + limit)
