"""The standard agent. Every agent process follows the same lifecycle (Agent), whatever its type:

  1. INTAKE   It is handed a task by its caller (another agent, or the human): a task id, and instructions, which are
              its role's skill plus the task text. The caller's task id, if any, arrives in the message metadata.
  2. RUN      It works on the task and sends log lines back to its caller as status updates. It may ask the human a
              question (the task pauses with INPUT_REQUIRED and resumes with the answer).
  3. SPAWN    Loop and repeat agents start sub-agents (new processes, bounded by functions.task limits), forward
              their logs and questions upward, and wait for all their results.
  4. FINISH   It sends one result back to its caller (a text, and possibly attachments: functions.results), then stops any
              sub-agents it started.

This module holds the base class Agent and what all types share (Job, Done, Pause, Result). The six types are
base classes of their own, each in its own module, and differ only in how they RUN (the work() method):

  plain_agent.PlainAgent  no LLM: runs one Python function from the tools registry on the task text (read or update a
                          database, process the input, ...) and returns what it returns.
  llm_agent.LLMAgent      an LLM conversation with tools: the model may call the tools its skill lists (and ask the
                          human), the agent runs them and feeds back the results, until the model answers.
  loop_agent.LoopAgent    an LLMAgent that can also call spawn_subagents. The children's results come back as the tool
                          result and the loop continues, so it may delegate again or answer.
  repeat_agent.RepeatAgent  no LLM of its own: runs a worker role and then a checker role, round after round, until the
                          checker says the task is done (or max_rounds is reached, which fails the task).
  sql_agent.SQLAgent      an LLMAgent whose tools read and write the SQL tables its skill describes (generated, typed and
                          parameterised: the model never writes SQL).
  web_agent.WebAgent      an LLMAgent whose tools read web pages (and search the web, if its skill allows): read-only,
                          public sites only, through the locked-down fetcher in functions.web.

The process basics (context flags, log buffer, starting and stopping child processes, the parent watch) come from
Runnable. A loop agent starts, for each sub-agent, the runnable its role's skill names (`runnable:`).

Credentials (functions.vault): an agent holds the ones its skill, handler and tools declare and the key of its model, taken
from .env if it is top-level (again for each task, `task_secrets`) or handed down by its parent. They are used only in code. Everything an agent sends out (log lines,
the result, a failure, a question) is scrubbed of the values it holds."""
import asyncio, json, sys, time, traceback
from pathlib import Path
from abc import abstractmethod
from dataclasses import dataclass
from a2a.server.agent_execution import AgentExecutor
from a2a.server.tasks import TaskUpdater
from a2a.helpers import new_task_from_user_message, new_text_message
from a2a.types import TaskState
import skills
from functions import guards, llm, params, properties, requirements, skillset, trace, vault
from functions import request as requests
from functions import results, tokens
from functions.core.runnable import Runnable, wait_for_http
from functions.serve import serve
from functions.task import (ASK_KEY, DEBUG_KEY, MAX_AGENTS, SERVICE_KEY, Task, brief_of, parent_id_of, request_of, service_id,
                            service_of, skillset_of, with_service)


async def wait_for_card(port: int, proc=None, timeout: float = 30.0) -> None:
    """Wait until the agent on this port serves its A2A agent card."""
    await wait_for_http(f"http://127.0.0.1:{port}/.well-known/agent-card.json", proc, timeout)


@dataclass
class Done:
    """work() result: the agent has its final answer."""
    text: str

@dataclass
class Pause:
    """work() result: the agent needs an answer before it can go on. `who` says whose it is and where the question goes:
    ("self", None) its own question to the human, ("child", role) a sub-agent's, passed up; ("caller", None) its own question
    to the agent that started it, ("child_caller", role) a sub-agent's question for the caller, passed one step up."""
    text: str
    who: tuple

@dataclass
class Result:
    """The outcome of one tool call, as fed back to the model."""
    text: str
    error: bool = False


class Job:
    """Everything that must survive between execute() calls while the agent waits for the human."""
    def __init__(self, task: Task):
        self.task = task
        self.secrets = {}                      # the credentials this task took from its skillset (held per task, see Agent.execute)
        self.roles = ()                        # the roles its skillset defines (definitions read from the skillset's file at intake)
        self.params = {}                       # the values of the parameters the role declares, taken at intake (Agent.load_params)
        self.layer, self.slots = {}, {}        # the skillset's setup for this task, and which stored credential each slot means
        self.sql_tools = None                  # the tools over this task's database (sql agents, built on first use)
        self.remote_tools = None               # the tools of the role's MCP servers (llm agents, built on first use)
        self.asking = None                     # Pause.who: whose answer we are waiting for
        self.pending_answer = None             # the human's answer to this agent's own question, until it is used
        self.approving = None                  # the id of the tool call the human is being asked to approve
        # the LLM conversation (llm and loop agents)
        self.messages = [{"role": "user", "content": task.text}]
        self.queue = []                        # tool calls from the last model turn that still have to run
        self.tool_results = []                 # results of the calls that already ran, for the next model turn
        self.steps = self.asks = 0
        # the result (functions.results)
        self.attachments = []                  # files and binary objects that go with the result, the sub-agents' included
        self.json_retried = False              # the model was asked once to give valid JSON (roles that return json)
        self.shortened = False                 # asked once to compress an answer over its role's max_result_tokens
        self.child_files = {}                  # role -> the attachments of that sub-agent's result, in the running round
        self.round_attachments = []            # those of the round that just ended
        self.child_texts = {}                  # name -> a sub-agent's whole result, for {{result:name}} in the answer
        self.ledger = tokens.Ledger()          # what the model calls of this agent and of every sub-agent below it cost, by role
        # delegation (loop agents)
        self.left = task.budget                # sub-agents this job may still start (itself and below)
        # what holds this task (functions.guards): the role's own guardrails, the task request's, and both together
        self.role_guards, self.task_guards, self.guards = guards.NONE, task.request.guardrails, task.request.guardrails
        self.deadline = task.request.deadline  # when the task has to stop, as seconds since 1970 (None: no time limit)
        self.records = []                      # debug records not yet sent to the caller
        self.sent_messages = 0                 # how much of the model's input the debug records already hold
        self.sent_system = self.sent_tools = None
        # questions between an agent and its sub-agents
        self.caller_asks = 0                   # questions this agent has put to its caller
        self.caller_waiting = []               # (role, question) of sub-agents' questions for this agent, not yet taken
        self.open_question = None              # (role, question) the model has been asked and not answered
        self.answering = None                  # the answer_subagent call whose round is being collected
        self.asked_by_sub = False              # a sub-agent has asked, so the model has the tool that answers
        self.questions_heard = 0               # sub-agents' questions given to the model: answering one is no step of its own
        self.reminded = False                  # the model was told once to answer before it finishes
        self.draining = False                  # the round is collected without the model's answer
        self.spawn_id = None                   # the tool call whose sub-agents are running
        self.subtasks, self.results = [], {}   # that round's sub-agents, and their results by role
        self.procs, self.bg = [], []
        self.events = asyncio.Queue()          # ("log"|"ask"|"done"|"fail", role, text) from the sub-agent coroutines
        self.waiting = []                      # sub-agent questions not yet relayed upward
        self.answers = {}                      # role -> Future resolved with the answer for that sub-agent
        # repetition (repeat agents)
        self.round = 0                         # rounds started so far
        self.phase = None                      # None between rounds, "work" or "check" while that sub-agent runs
        self.last, self.feedback = "", ""      # the worker's latest result, and what the checker said was missing
        self.requests = 0                      # web requests made so far (web agents)
        self.site_tools = None                 # the tools bound to the site the task names (a site-search web agent, built on first use)


class Agent(Runnable, AgentExecutor):
    about: str = ""                             # what this type of agent is, in a few sentences (functions.agents.IMPLEMENTATIONS)
    declares = properties.Agent                 # what a role of this type needs and accepts (functions.properties)
    default_role: str | None = None            # subclasses may let the role and port be omitted on the command line
    default_port: int | None = None

    def __init__(self, role, port, depth=0, budget=MAX_AGENTS, parent_port=None):
        super().__init__()
        self.role, self.port, self.depth, self.budget, self.parent_port = role, port, depth, budget, parent_port
        self.jobs: dict[str, Job] = {}

    @property
    def label(self) -> str:
        return self.role

    def credential_names(self) -> tuple[str, ...]:
        """What this agent holds: its role's credentials (and, for the root loop agent, those of every role it may start)."""
        return skills.credentials_needed(self.role, root=self.depth == 0)

    @abstractmethod
    async def work(self, job: Job, up) -> "Done | Pause":
        """Run (or continue) the task. Called again after a Pause once the human has answered."""

    # ---- process entry
    @classmethod
    def from_argv(cls, argv):
        p = cls.context_parser()
        p.add_argument("role", nargs="?", default=cls.default_role)
        p.add_argument("port", nargs="?", type=int, default=cls.default_port)
        a = p.parse_args(argv)
        if a.role is None or a.port is None: p.error("role and port are required")
        return cls(a.role, a.port, a.depth, a.budget, a.parent_port)

    @property
    def problems(self) -> list:
        """What stops or limits this agent here (functions.requirements.runtime_problems), worked out once the credentials it
        holds are known, i.e. at its first use."""
        if not hasattr(self, "_problems"):
            token = vault.use_task_secrets({} if self.parent_port else vault.gather(self.credential_names()))
            try: self._problems = requirements.runtime_problems(skills.get(self.role))
            finally: vault.reset_task_secrets(token)
        return self._problems

    def check_properties(self) -> None:
        """Refuse a role that sets a property this class does not declare (functions.properties): it would be silently ignored."""
        supports = tuple(p.name for p in properties.declared(self.declares))
        if self.declares.kind and (extra := properties.undeclared(skills.get(self.role), supports)):
            raise RuntimeError(f"the {self.role} agent is a {type(self).__name__}, which does not support: {', '.join(extra)}")

    def check_ready(self) -> None:
        """Refuse a task while the role's own requirements are not met (a sql role without its connection, a handler that does not
        import, ...): the failure says what is missing, so it can be fixed, instead of a task failing somewhere in the middle."""
        errors = requirements.errors_of(requirements.runtime_problems(skills.get(self.role)))    # now: .env may have changed
        if errors:
            raise RuntimeError(f"the {self.role} agent is not ready: " + "; ".join(errors))

    def run(self):
        s = skills.get(self.role)
        for p in self.problems:
            self.log(f"{p.level}: {p.text}")
        sock = self.listen()                                                      # the port: wanted, or any the OS gives
        serve(self.role, s.description, self.port, self, "work", s.description, sock=sock,
              meta=dict(role=self.role, kind=s.kind, about=self.about, depth=self.depth, parent_port=self.parent_port,
                        live=llm.live(self.role), model=llm.model(self.role) if llm.live(self.role) else None,   # for the monitor page
                        credentials=vault.held(),                               # and the names (never values) held
                        ready=not requirements.errors_of(self.problems),        # whether it can do its job here, and what is wrong
                        problems=[f"{p.level}: {p.text}" for p in self.problems]))

    def task_secrets(self) -> dict[str, str]:
        """The credentials a task runs with, read from .env now: only a top-level agent reads them (a sub-agent is handed its own
        by its parent, so it never gets more than its parent holds)."""
        if self.parent_port:
            return {}
        vault.forget_removed()
        return vault.gather(set(self.credential_names()))

    def load_params(self) -> dict:
        """The values of the parameters this agent's role declares, for one task: the skillset's, else the default. Refuses the
        task if a required one is missing or a value does not fit (functions.params)."""
        skill = skills.get(self.role)
        values, problems = params.resolve(skill.params, skill.name)
        if problems:
            raise RuntimeError(f"the {self.role} agent is not ready: " + "; ".join(problems))
        return values

    def param(self, job: Job, name: str, default=None):
        """The value of one of the role's parameters in this task."""
        return job.params.get(name, default)

    # ---- guardrails (functions.guards): the class declares which it enforces (functions.properties)
    def check_guards(self, job: Job) -> None:
        """Refuse a task the role may not work on at all under its guardrails; a class adds what else it cannot do."""
        skill = skills.get(self.role)
        if name := job.guards.refuses_role(skill):
            raise PermissionError(f"the guardrail {name} ({self.held_by(job, name)}) does not allow the {self.role} agent")
        self.check_deadline(job)

    def held_by(self, job: Job, name: str) -> str:
        """Where a guardrail comes from, for the message that refuses something."""
        return "set by the task" if job.task_guards.get(name) is not None else "set by the role"

    def check_deadline(self, job: Job) -> None:
        """Stop once max_seconds is over (a call that is running is not interrupted)."""
        if job.deadline is not None and time.time() > job.deadline:
            raise RuntimeError(f"{self.role} stopped by the guardrail max_seconds: the time for this task is over")

    def admit(self, rules) -> None:
        """Refuse a task whose skillset does not allow this agent's role. Roles that never run as sub-agents (lead, context)
        are entry points the human picks, so the roles lists do not govern them."""
        if rules is not None and skills.get(self.role).spawnable and not rules.allows_role(self.role):
            raise PermissionError(f"the skillset {rules.name!r} does not allow the role {self.role!r}")

    # ---- logging: lines are kept by Runnable.log/record and sent to the caller as status updates
    def service_for(self, up) -> str:
        """The service id of the task `up` belongs to, so every message about it carries it."""
        job = self.jobs.get(getattr(up, "task_id", None))
        return job.task.service_id if job else service_id()

    def message(self, up, text: str):
        """A message to the caller about the task: scrubbed, with the task's service id."""
        return with_service(new_text_message(vault.scrub(text)), self.service_for(up))

    async def send(self, up, line: str):
        await up.update_status(TaskState.TASK_STATE_WORKING, message=self.message(up, line))

    async def say(self, up, text: str):
        await self.send(up, self.log(text))

    # ---- debug: records go to the caller the way log lines do, marked so that nobody takes them for one
    async def send_record(self, up, record: str):
        message = self.message(up, record)
        message.metadata.update({DEBUG_KEY: True})
        await up.update_status(TaskState.TASK_STATE_WORKING, message=message)

    async def flush(self, job: Job, up):
        """Send what has been recorded since the last time (functions.trace collects it)."""
        while job.records:
            await self.send_record(up, job.records.pop(0))

    async def note(self, job: Job, up, event: str, **data):
        """Record a step of the task and send it on at once."""
        trace.write(self.role, job.task.id, event, **data)
        await self.flush(job, up)

    # ---- the lifecycle
    async def execute(self, context, event_queue):
        tid = context.task_id
        up = TaskUpdater(event_queue, tid, context.context_id)
        held = own = given = layer = slots = box = sink = None           # the task's own credentials, roles, parameters and setup in this context, undone at the end
        records: list = []
        try:
            job = self.jobs.get(tid)
            if job is None:                                              # 1. INTAKE: a new task
                await event_queue.enqueue_event(new_task_from_user_message(context.message))
                asked = request_of(context.message)                      # a request that does not parse fails the task
                if asked.debug: sink = trace.use(records)
                named = skillset_of(context.message)
                roles = () if self.parent_port or named is None else tuple(skillset.embedded_defs(named))   # a top-level agent reads them
                own = skills.use_embedded(roles) if roles else None      # (a sub-agent was handed them by its parent at start-up)
                rules = skillset.combine(named, skillset.floor())        # the task's, and this stack's: both apply
                self.admit(rules)
                store = skillset.task_values(rules)                      # the task's, with the floor's over them
                layer = params.use_layer(store)                          # the skillset's values, over the roles' own
                secrets = self.task_secrets()
                held = vault.use_task_secrets(secrets)                   # from here on they are held, scrubbed and handed down
                skill = skills.get(self.role)
                targets = {slot: params.target(skill, slot) for slot in skills.credentials_of(skill)}
                slots = vault.use_aliases(targets)                       # the role's code reads slots
                self.check_properties()
                self.check_ready()
                values = self.load_params()
                given = params.use(values)
                if skills.get(self.role).kind in ("loop", "repeat"):          # an agent that starts agents does not offer or start the
                    rules = skillset.combine(rules, requirements.not_ready_rules(rules))      # roles that cannot work here
                task = Task(tid, context.get_user_input(), self.role, self.depth,
                            self.budget if rules is None else rules.limit("max_agents", self.budget),
                            parent_id_of(context.message), brief_of(context.message),
                            service_of(context.message) or service_id(),          # the caller's, else this stack's
                            rules, asked)
                job = self.jobs[tid] = Job(task)
                box = results.use(job.attachments)
                job.secrets, job.roles, job.params, job.layer, job.slots = secrets, roles, values, store, targets
                job.records = records
                job.role_guards = guards.of_role(skill)
                job.guards = guards.combine(job.role_guards, job.task_guards)
                if (seconds := job.guards.get("max_seconds")) is not None:       # the role's limit counts from here
                    job.deadline = min(job.deadline or float("inf"), time.time() + seconds)
                job.left = job.guards.low("max_agents", job.left)
                trace.write(self.role, tid, "task", text=task.text, parent=task.parent_id, depth=self.depth, brief=task.brief,
                            parameters=values, credentials=sorted(vault.held()), guardrails=job.guards.to_dict(),
                            skillset=None if rules is None else rules.name)
                await self.flush(job, up)
                self.check_guards(job)
                origin = f" from {task.parent_id[:8]}" if task.parent_id else ""
                await self.say(up, f"started task {tid[:8]}{origin}: {task.text[:60]}")
                if values: await self.say(up, "parameters: " + ", ".join(f"{n}={str(v)[:40]}" for n, v in values.items()))
            else:                                                        # resumed: the question was answered
                if job.task.request.debug: sink = trace.use(job.records)
                held = vault.use_task_secrets(job.secrets)
                own = skills.use_embedded(job.roles) if job.roles else None
                given, layer, slots = params.use(job.params), params.use_layer(job.layer), vault.use_aliases(job.slots)
                box = results.use(job.attachments)
                self.deliver_answer(job, context.get_user_input())
            await self.drive(job, up)
        except Exception as e:                       # report the failure through the task state, so the caller sees it
            print(vault.scrub(traceback.format_exc()), file=sys.stderr)
            trace.write(self.role, tid, "failed", text=repr(e))
            job = self.jobs.get(tid)
            while records or (job and job.records):                      # what was recorded goes out before the failure
                await self.send_record(up, (job.records if job and job.records else records).pop(0))
            self.cleanup(tid)
            where = ""
            if isinstance(e, (TypeError, KeyError, IndexError, AttributeError)) and e.__traceback__:      # a bug, not a refusal: say where
                last = traceback.extract_tb(e.__traceback__)[-1]
                where = f" (at {Path(last.filename).name}:{last.lineno} in {last.name})"
            failure = with_service(new_text_message(vault.scrub(f"{self.role} failed: {e!r}{where}")),
                                   job.task.service_id if job else service_of(context.message) or service_id())
            if job: failure.metadata.update({tokens.KEY: job.ledger.to_dict()})     # a failed task cost tokens too
            await up.failed(failure)
        finally:
            if held is not None: vault.reset_task_secrets(held)
            if own is not None: skills.reset_embedded(own)
            if given is not None: params.reset(given)
            if layer is not None: params.reset_layer(layer)
            if slots is not None: vault.reset_aliases(slots)
            if box is not None: results.reset(box)
            if sink is not None: trace.reset(sink)

    def deliver_answer(self, job: Job, answer: str):
        who, job.asking = job.asking, None
        if who is None: return
        kind, ref = who
        trace.write(self.role, job.task.id, "answer", text=answer, **({"of": ref} if ref else {}))
        if kind in ("self", "caller"): job.pending_answer = answer
        else: job.answers[ref].set_result(answer)

    async def drive(self, job: Job, up):
        await self.flush(job, up)                                        # an answer that resumed the task, if one did
        outcome = await self.work(job, up)                               # 2. RUN (and 3. SPAWN, for loop agents)
        if isinstance(outcome, Pause):
            job.asking = outcome.who
            kind = outcome.who[0]
            for_caller = kind in ("caller", "child_caller")
            if kind == "self": await self.say(up, f"needs input: {outcome.text}")
            if kind == "caller": await self.say(up, f"asks its caller: {outcome.text}")
            await self.note(job, up, "question", to="caller" if for_caller else "human", text=outcome.text)
            message = self.message(up, outcome.text)
            if for_caller: message.metadata.update({ASK_KEY: "caller"})
            await up.requires_input(message)                             # pause; the task stays open
            return                                                       # the framework re-calls execute() on the reply
        await self.finish(job, up, outcome.text)                         # 4. FINISH

    def result_text(self, text: str) -> tuple[str, str]:
        """(the text to send, its media type). A role that `returns: json` sends nothing but JSON."""
        text = vault.scrub(text)
        if skills.get(self.role).returns != "json":
            return text, results.type_of(text)
        checked = results.as_json(text)
        if checked is None:
            raise RuntimeError(f"the {self.role} agent returns JSON, but its result is not valid JSON: {text[:300]}")
        return checked, results.JSON

    async def finish(self, job: Job, up, text: str):
        text, media_type = self.result_text(text)
        attached = [results.make(a.name, a.data, a.media_type) for a in job.attachments]       # checked against what is held here
        if attached: await self.say(up, "attached: " + results.describe(attached))
        await self.say(up, "finished")
        await self.note(job, up, "result", text=text, tokens=job.ledger.to_dict(),
                        **({"attachments": [a.info() for a in attached]} if attached else {}))
        await up.add_artifact(results.parts(text, media_type, attached), name=f"{self.role} result",
                              metadata={tokens.KEY: job.ledger.to_dict(),        # every answer says what it cost, sub-agents included
                                        **({SERVICE_KEY: job.task.service_id} if job.task.service_id else {})})
        await up.complete()
        self.cleanup(job.task.id)

    def cleanup(self, tid: str):
        job = self.jobs.pop(tid, None)
        if job:
            for t in job.bg: t.cancel()
            self.stop(job.procs)

    async def cancel(self, context, event_queue): self.cleanup(context.task_id)
