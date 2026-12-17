"""The organizer: the agent at the top of a tree of tasks (normally the lead) alone starts, lends and stops sub-agent
processes, and keeps the book in memory (no file, so nothing can be left locked).

Every message between agents carries the organizer's **hook** (`functions.task.Hook`: its port and a ticket for one root
task), and each agent reports the status of each task straight to it (Reporter). From those reports the organizer has the
live tree of tasks, which is how a cancel reaches every task below one that ended, although the processes are shared and stay.

  Organizer   in the master: the trees (tickets), the tasks running in them, the leases; lends a process for a role
  Remote      in a sub-agent: the three calls to the organizer (lease, release, status)
  Reporter    one per task: sends the status at every change and every few seconds, and hears when the task must stop

A process is stopped only when nothing leases it **and** nothing reports a running task in it, so neither a lost release nor
a wrong one matters for long. One that stops reporting and does not answer is killed: whoever waits for it gets an error
instead of hanging. The process keeping itself (start once, idle stop) is Runnable's."""
import asyncio
import contextvars
import json
import os
import re
import secrets
import time
from collections import deque
from dataclasses import asdict, dataclass

import httpx
from a2a.types import CancelTaskRequest
from starlette.responses import JSONResponse
from starlette.routing import Route

import skills
from functions import auth, vault
from functions.serve import connect
from functions.task import MAX_DEPTH, Hook

LOST_VAR = "BOOTAGENTS_LOST_SECONDS"    # a task that has not reported for this long is looked into
LOST_SECONDS = 15.0
LOST_FACTOR = 3                         # a process that answers is given this many times longer before a task is written off
REPORT_SECONDS = 5.0                    # a running task reports at least this often
LEASE_SECONDS = 120.0                   # a lease call includes starting the process
CALL_SECONDS = 10.0
KEPT_ENDED = 50                         # ended tasks still shown in the tree
MAX_BODY = 20_000

ACCEPTED, RUNNING = "accepted", "running"
ASKING_YOU, ASKING_CALLER = "waiting for you", "waiting for its caller"
FINISHED, FAILED, CANCELLED, LOST = "finished", "failed", "cancelled", "lost"
ACTIVE = (ACCEPTED, RUNNING, ASKING_YOU, ASKING_CALLER)
ENDED = (FINISHED, FAILED, CANCELLED, LOST)


class Declined(Exception):
    """The organizer will not do what was asked. The message says why and holds no value."""


def lost_seconds() -> float:
    try: seconds = float(os.environ.get(LOST_VAR, "").strip() or LOST_SECONDS)
    except ValueError: return LOST_SECONDS
    return seconds if seconds > 0 else LOST_SECONDS


def report_seconds() -> float:
    return min(REPORT_SECONDS, lost_seconds() / 4)


def process_role(role: str) -> str:
    """The role whose process runs a sub-task: a copy of a role in one round (`writer_2`) shares the process of the role."""
    base = re.sub(r"_\d+$", "", role)
    return base if base != role and role not in skills.load() and base in skills.load() else role


@dataclass
class Lease:
    """A process lent for one sub-task."""
    id: str
    port: int
    pid: object
    reused: bool
    given: list                 # names of the credentials the process was handed
    withheld: list              # names the skillset kept from it


@dataclass
class Entry:
    """One task that runs somewhere in a tree, as it last reported itself."""
    ticket: str
    port: int
    task: str
    parent: str
    role: str
    depth: int
    state: str = ACCEPTED
    activity: str = ""
    step: int = 0
    tokens: int = 0
    queued: int = 0             # requests waiting in line for this task
    seen: float = 0.0
    doomed: bool = False        # the organizer wants it stopped: every report is answered with "cancel"


@dataclass(eq=False)
class Tree:
    """One root task and everything below it."""
    ticket: str
    task: str
    job: object
    context: contextvars.Context    # the root task's: its skillset roles, values and credentials, for lending in its name
    budget: int                     # processes it may be lent for one request
    lent: int = 0


@dataclass(eq=False)
class Held:
    ticket: str
    task: str                   # the task that asked
    child: object               # functions.core.runnable.Child


class Organizer:
    def __init__(self, agent):
        self.agent = agent                      # the master: it starts and keeps the processes
        self.trees: dict[str, Tree] = {}
        self.tasks: dict[tuple, Entry] = {}     # (port, task id) -> the running task
        self.leases: dict[str, Held] = {}
        self.ended: deque = deque(maxlen=KEPT_ENDED)
        self.background: set = set()            # calls under way (kept so they are not garbage collected)
        self.probing: set = set()

    def later(self, coroutine) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    # ---- trees
    def open(self, task_id: str, job, budget: int) -> Hook:
        """A new root task: its ticket. Call it in the context of the task (skills, values, credentials)."""
        ticket = secrets.token_urlsafe(24)
        self.trees[ticket] = Tree(ticket, task_id, job, contextvars.copy_context(), budget)
        return Hook(self.agent.port, ticket)

    def renew(self, hook: Hook, job, budget: int) -> None:
        """The next request of a root task: it lends under that request's rules."""
        if tree := self.trees.get(hook.ticket):
            tree.job, tree.context, tree.budget, tree.lent = job, contextvars.copy_context(), budget, 0

    def close(self, ticket: str) -> None:
        """The root task is over: its ticket is worth nothing now, and whatever still runs under it stops."""
        if self.trees.pop(ticket, None) is None:
            return
        for entry in [e for e in self.tasks.values() if e.ticket == ticket and e.port != self.agent.port]:
            self.cancel(entry)
        for lease_id in [i for i, h in self.leases.items() if h.ticket == ticket]:
            self.release(lease_id)

    # ---- status
    def child_at(self, port: int):
        return next((c for c in self.agent.children.values() if c.port == port), None)

    def report(self, data: dict) -> dict:
        """A status report. The answer is {"ok": True}, or {"cancel": True, "why": ...}: the task must stop."""
        def stop(why): return {"cancel": True, "why": why}
        ticket, port, task, state = data.get("ticket"), data.get("port"), data.get("task"), data.get("state")
        if not (isinstance(ticket, str) and isinstance(port, int) and isinstance(task, str) and state in ACTIVE + ENDED):
            raise Declined("a status report needs a ticket, a port, a task and a known state")
        key = (port, task)
        entry = self.tasks.get(key)
        if entry is not None and entry.ticket == ticket and state in ENDED:     # a last report counts whenever it comes,
            self.end(key, state)                                                # also after the request it belongs to
            return {"ok": True}
        tree = self.trees.get(ticket)
        if tree is None:
            return stop("the request this task belongs to has ended")
        if entry is None:
            if state != ACCEPTED:
                return {"ok": True}             # late news of a task that is already closed
            parent = str(data.get("parent") or "")
            if not (port == self.agent.port and task == tree.task):
                if self.child_at(port) is None:
                    return stop("this is not a process of this organizer")
                if not any(e.task == parent and e.ticket == ticket and not e.doomed for e in self.tasks.values()):
                    return stop("the task above this one has ended")
            entry = self.tasks[key] = Entry(ticket, port, task, parent, str(data.get("role") or "")[:80],
                                            int(data.get("depth") or 0))
        elif entry.ticket != ticket:
            return stop("that task belongs to another request")
        entry.seen = time.monotonic()
        entry.state = state if state != ACCEPTED else RUNNING
        entry.activity = str(data.get("activity") or "")[:200]
        for name in ("step", "tokens", "queued"):
            if isinstance(data.get(name), int): setattr(entry, name, data[name])
        if state in ENDED:                      # a task whose first report is already its last
            self.end(key, state)
        elif entry.doomed:
            return stop("the task above this one has ended")
        return {"ok": True}

    def end(self, key: tuple, state: str) -> None:
        """A task is over: give back what it had lent and stop whatever still runs below it."""
        entry = self.tasks.pop(key, None)
        if entry is None:
            return
        entry.state = state
        self.ended.append(entry)
        for lease_id in [i for i, h in self.leases.items() if (h.ticket, h.task) == (entry.ticket, entry.task)]:
            self.release(lease_id)
        # (a task below may run in the same process as the one above it: processes are shared)
        for below in [e for e in self.tasks.values() if e.ticket == entry.ticket and e.parent == entry.task]:
            self.cancel(below)
        child = self.child_at(entry.port)
        if child is not None and child.users <= 0 and child.starting is None:
            self.agent.rest(child)

    def cancel(self, entry: Entry) -> None:
        if not entry.doomed:
            entry.doomed = True
            self.later(self.cancel_at(entry.port, entry.task))

    async def cancel_at(self, port: int, task: str) -> None:
        try:
            client = await connect(f"http://127.0.0.1:{port}")
            try: await asyncio.wait_for(client.cancel_task(CancelTaskRequest(id=task)), CALL_SECONDS)
            finally: await client.close()
        except Exception:
            pass                                # ended already, or not answering: its reports are answered with "cancel"

    # ---- processes
    async def lend(self, job, role: str, *, ticket: str = "", asker: str = "", holds=None) -> Lease:
        """A process for `role`, under the rules of `job` (run this in that task's context). `holds` are the credential names
        the asking agent has itself: a process never gets more than its asker could have handed it (None: the master's own)."""
        agent, rules = self.agent, job.task.skillset
        skill = skills.get(role)
        needs, withheld = skills.stored_credentials(skill), []       # names only; the values go down the child's stdin
        if rules is not None:                                        # a skillset hands down only the credentials it lists
            keys = skills.model_keys(skill)                          # a model key is never withheld: the role runs on it
            withheld = [n for n in needs if n not in keys and not rules.allows_credential(n)]
            needs = tuple(n for n in needs if n not in withheld)
        if holds is not None:
            needs = tuple(n for n in needs if n in holds)
        given = [n for n in needs if n in vault.held()]
        roles = skills.embedded_wire(role)                           # the skillset's own roles it can need go down too
        ceiling = 0 if agent.wants_budget(role) == 0 else agent.budget   # the most a task sent to it may be given
        key = agent.parameter_set(job, role, needs, roles, ceiling)
        child, reused = await agent.lease_child(key, role, agent.starter(role, needs, roles, ceiling))
        child.granted = frozenset(given)
        lease = Lease(secrets.token_hex(8), child.port, child.pid, reused, given, withheld)
        self.leases[lease.id] = Held(ticket, asker or job.task.id, child)
        return lease

    async def lend_to(self, data: dict) -> Lease:
        """A sub-agent asks for a process: only for a task that is running here, under the root task's rules."""
        ticket, port, task, role = data.get("ticket"), data.get("port"), data.get("task"), data.get("role")
        if not (isinstance(ticket, str) and isinstance(port, int) and isinstance(task, str) and isinstance(role, str)):
            raise Declined("a lease needs a ticket, a port, a task and a role")
        tree, entry, child = self.trees.get(ticket), self.tasks.get((port, task)), self.child_at(port)
        if tree is None or entry is None or entry.ticket != ticket or entry.doomed or child is None:
            raise Declined("there is no running task that may ask for this")
        if entry.depth >= MAX_DEPTH:
            raise Declined("that task is as deep as a task may be")
        if tree.lent >= tree.budget:
            raise Declined("the request has had all the sub-agents it may start")

        def check() -> None:
            skill, rules = skills.get(role), tree.job.task.skillset
            if not skill.spawnable or (rules is not None and not (rules.allows_role(role) and rules.allows_role(skill.name))):
                raise Declined(f"the role {role[:60]!r} may not be started for this request")
        tree.context.run(check)
        tree.lent += 1
        lending = tree.context.run(asyncio.get_running_loop().create_task,
                                   self.lend(tree.job, role, ticket=ticket, asker=task, holds=child.granted))
        lease = await lending
        if self.tasks.get((port, task)) is not entry or entry.doomed:    # it ended while the process was starting
            self.release(lease.id)
            raise Declined("the task that asked has ended")
        return lease

    def release(self, lease_id: str, ticket: str | None = None) -> None:
        """Give a lent process back. Releasing twice, or what was never lent, is harmless."""
        held = self.leases.get(lease_id)
        if held is None or (ticket is not None and held.ticket != ticket):
            return
        del self.leases[lease_id]
        self.agent.release_child(held.child)

    # ---- health (called by the reaper of the processes)
    def busy(self, port: int) -> bool:
        return any(e.port == port for e in self.tasks.values())

    def gone(self, port: int) -> None:
        """A process is stopped or has ended: what ran in it is lost."""
        for key in [k for k in self.tasks if k[0] == port]:
            self.end(key, LOST)

    def check_health(self) -> None:
        now = time.monotonic()
        for port in {e.port for e in self.tasks.values() if e.port != self.agent.port and now - e.seen > lost_seconds()}:
            if port not in self.probing:
                self.probing.add(port)
                self.later(self.probe(port))

    async def probe(self, port: int) -> None:
        try:
            try:
                async with httpx.AsyncClient(headers=auth.headers()) as h:
                    await h.get(f"http://127.0.0.1:{port}/status", timeout=CALL_SECONDS)       # any answer will do: it is alive
                answers = True
            except Exception:
                answers = False
            now = time.monotonic()
            def silent(seconds): return [k for k, e in self.tasks.items() if e.port == port and now - e.seen > seconds]
            child = self.child_at(port)
            if not answers and child is not None:
                if silent(lost_seconds()):
                    self.agent.discard_child(child, "it stopped answering")   # whoever waits for it gets an error
                    self.gone(port)
                return
            # It answers, so its loop runs. Only a task silent for much longer is written off: if it was this process that
            # stalled, the reports are on their way, and writing a task off stops everything below it.
            for key in silent(LOST_FACTOR * lost_seconds()):
                self.end(key, LOST)
        finally:
            self.probing.discard(port)

    # ---- the tree, and the calls over HTTP
    def tree(self) -> list[dict]:
        """The tasks that run and the last that ended, without tickets: no task text, no results, no values."""
        now = time.monotonic()
        out = []
        for entry in [*self.tasks.values(), *self.ended]:
            row = {k: v for k, v in asdict(entry).items() if k not in ("ticket", "seen", "doomed")}
            row["seconds_since_report"] = round(now - entry.seen, 1)
            out.append(row)
        return out

    def routes(self) -> list:
        def local(handler):
            async def call(request):
                host = request.headers.get("host", "")
                if host not in (f"127.0.0.1:{self.agent.port}", f"localhost:{self.agent.port}") or "origin" in request.headers:
                    return JSONResponse({"error": "not from here"}, 403)
                if not request.headers.get("content-type", "").startswith("application/json"):
                    return JSONResponse({"error": "JSON only"}, 415)
                body = await request.body()
                try:
                    if len(body) > MAX_BODY: raise Declined("too large")
                    data = json.loads(body)
                    if not isinstance(data, dict): raise Declined("not an object")
                    return JSONResponse(await handler(data))
                except Declined as e:
                    return JSONResponse({"error": str(e)}, 403)
                except Exception as e:                      # a process that would not start, a role that is not ready
                    return JSONResponse({"error": vault.scrub(str(e))[:500]}, 500)
            return call

        async def status(data): return self.report(data)
        async def lease(data): return asdict(await self.lend_to(data))
        async def release(data):
            self.release(str(data.get("lease") or ""), ticket=str(data.get("ticket") or ""))
            return {"ok": True}

        async def tasks(request): return JSONResponse({"tasks": self.tree()})
        return [Route("/organizer/status", local(status), methods=["POST"]),
                Route("/organizer/lease", local(lease), methods=["POST"]),
                Route("/organizer/release", local(release), methods=["POST"]),
                Route("/organizer/tasks", tasks, methods=["GET"])]


class Remote:
    """A sub-agent's side of the three calls. `port` is the sub-agent's own."""
    def __init__(self, hook: Hook, port: int):
        self.hook, self.port = hook, port

    async def post(self, what: str, data: dict, timeout: float) -> dict:
        async with httpx.AsyncClient(headers=auth.headers()) as h:
            r = await h.post(f"http://127.0.0.1:{self.hook.port}/organizer/{what}", timeout=timeout,
                             json={**data, "ticket": self.hook.ticket, "port": self.port})
        body = r.json()
        if r.status_code != 200:
            raise Declined(str(body.get("error") or f"the organizer answered {r.status_code}"))
        return body

    async def report(self, data: dict) -> dict:
        return await self.post("status", data, CALL_SECONDS)

    async def lease(self, role: str, task: str) -> Lease:
        return Lease(**await self.post("lease", {"role": role, "task": task}, LEASE_SECONDS))

    async def release(self, lease_id: str) -> None:
        try: await self.post("release", {"lease": lease_id}, CALL_SECONDS)
        except Exception: pass                  # the organizer takes it back when the asking task ends


class Reporter:
    """The status of one task, sent to the organizer at every change and every few seconds. `send(data)` delivers one report
    and returns the answer; `on_cancel(why)` is called when the answer is that the task must stop."""
    def __init__(self, send, about: dict, on_cancel):
        self.send, self.on_cancel = send, on_cancel
        self.now = {**about, "state": ACCEPTED, "activity": "", "step": 0, "tokens": 0, "queued": 0}
        self.changed = asyncio.Event()
        self.beat: asyncio.Task | None = None
        self.last: asyncio.Task | None = None
        self.over = False

    async def start(self) -> None:
        """The first report. A task that cannot report itself is not run: Declined."""
        try: answer = await self.send(dict(self.now))
        except Declined: raise
        except Exception as e:
            raise Declined(f"the organizer cannot be reached ({type(e).__name__})") from None
        if answer.get("cancel"):
            raise Declined(str(answer.get("why") or "the organizer does not know this task"))
        self.now["state"] = RUNNING
        self.beat = asyncio.get_running_loop().create_task(self.run())

    def set(self, **values) -> None:
        if not self.over and any(self.now.get(k) != v for k, v in values.items()):
            self.now.update(values)
            self.changed.set()

    async def run(self) -> None:
        while not self.over:
            try: await asyncio.wait_for(self.changed.wait(), report_seconds())
            except TimeoutError: pass
            self.changed.clear()
            if self.over:
                return
            try: answer = await self.send(dict(self.now))
            except Exception: continue          # the organizer is busy or gone (then the parent watch ends this process)
            if answer.get("cancel") and not self.over:
                self.on_cancel(str(answer.get("why") or ""))
                return

    async def end(self, state: str) -> None:
        """The last report. Never fails."""
        if self.over:
            return
        self.over = True
        if self.beat is not None:
            self.beat.cancel()
        self.now.update(state=state, activity="")
        self.last = asyncio.get_running_loop().create_task(self.send(dict(self.now)))
        try: await asyncio.wait_for(asyncio.shield(self.last), CALL_SECONDS)     # sent even if the sender is being cancelled
        except Exception: pass
