"""Tasks started from a web page: the human's side of a task, kept in memory by the process serving the page.

Runs.start() hands a task to a running agent (functions.serve.send_task) in the background. The page polls list() to show
each run's log lines, and when the agent asks the human a question the run waits in the state "asking" until answer()
is called with the reply. Runs are not persisted: they live as long as the serving process, and only the last MAX_RUNS
are kept."""
import asyncio, time, uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from a2a.types import TaskState
from functions import context, guards
from functions.request import Request
from functions.session import Session
from functions.serve import send_task

MAX_RUNS = 20            # runs kept; the oldest finished ones are dropped first
MAX_LOG_LINES = 300      # log lines kept per run
MAX_CONTEXT_CHARS = 2000 # characters of a context summary kept in the session


@dataclass
class Run:
    id: str
    url: str                                  # the agent the task was sent to
    role: str                                 # its role, for display
    text: str                                 # the task
    brief: str = ""                           # what came before it in the session, sent along (see context.brief)
    state: str = "running"                   # running | asking | completed | failed
    logs: list = field(default_factory=list)
    question: str | None = None               # what the agent asked, while state is "asking"
    asked: int = 0                            # which question that is, so that an answer meant for an earlier one is refused
    result: str = ""                          # the result (completed) or the reason (failed)
    tokens: dict | None = None                # what the task cost, sub-agents included (functions.tokens), once it ends
    started: float = field(default_factory=time.time)
    ended: float | None = None
    reply: asyncio.Future | None = None       # resolved with the human's answer
    task: asyncio.Task | None = None          # the background coroutine, kept so it is not garbage collected
    agent_task_id: str | None = None          # the id the agent gave the task, known when the run ends
    lines_total: int = 0                      # log lines received, and how many of them the last context summary covered
    lines_seen: int = 0
    summary_task: asyncio.Task | None = None  # the newest context summary in progress (each waits for the one before it)
    request: Request = field(default_factory=Request)   # what was asked of every agent of the task (debug, guardrails)

    @property
    def finished(self) -> bool:
        return self.state in ("completed", "failed")

    def snapshot(self) -> dict:
        return dict(id=self.id, role=self.role, text=self.text, state=self.state,
                    logs=self.logs[-MAX_LOG_LINES:], question=self.question, asked=self.asked, result=self.result, tokens=self.tokens,
                    secs=round((self.ended or time.time()) - self.started, 1),
                    debug=self.request.debug, guardrails=self.request.guardrails.to_dict())


class Runs:
    def __init__(self, session: Session | None = None, summarizer: Callable[[str], Awaitable[str | None]] | None = None):
        self.runs: dict[str, Run] = {}        # oldest first
        # Every task goes into the session with its run id as task id: the input and log when it is sent, the log lines,
        # questions and answers as the run goes on, and the result when it ends.
        self.session = session or Session()
        # Writes the context of a task: gets the text made by functions.context.payload, returns the summary (or None).
        # Without one no context steps are added.
        self.summarizer = summarizer

    def start(self, url: str, role: str, text: str, with_context: bool = True, history: int = context.EXCHANGES,
              debug: bool = False, guardrails: guards.Guards = guards.NONE) -> Run:
        """Send `text` to the agent at `url` in the background; must be called from a running event loop.
        Unless `with_context` is false the agent gets the session's earlier tasks and results with the task, so "make it a CSV"
        means something: the running summary and the last `history` completed tasks (0: the summary alone). The session itself
        shows only what was typed. A new session starts a new conversation.
        With `debug` every agent sends a record of what it does, kept in the session; `guardrails` (functions.guards) hold this
        task and everything started for it."""
        self.drop_old()
        brief = context.brief(*self.session.earlier(limit=history)) if with_context else ""
        run = Run(id=uuid.uuid4().hex[:12], url=url, role=role, text=text, brief=brief, request=Request(debug, guardrails))
        self.session.start(run.id, role, text, debug, guardrails.to_dict())
        self.runs[run.id] = run
        run.task = asyncio.create_task(self.drive(run))
        self.milestone(run, "input", f"the task was sent to the {role} agent")
        return run

    def milestone(self, run: Run, after: str, event: str) -> None:
        """A step of the task happened: have its context summarized, in the background and without holding the run up.
        The log lines since the last summary go with it. Summaries of one task are written one at a time, in order."""
        if self.summarizer is None:
            return
        new = run.lines_total - run.lines_seen
        fresh = run.logs[-new:] if new > 0 else []
        run.lines_seen = run.lines_total
        run.summary_task = asyncio.create_task(self.summarize(run, after, event, fresh, run.summary_task))

    async def summarize(self, run: Run, after: str, event: str, fresh: list[str], before: asyncio.Task | None) -> None:
        if before is not None:
            await before                                     # never raises: this method swallows its own errors
        try:
            # the first summary of a task continues the session's newest one, so the context runs on from task to task
            previous = self.session.latest_context(run.id) or self.session.earlier(run.id)[1]
            text = await self.summarizer(context.payload(run.text, run.role, previous, fresh, event))
        except Exception:                                    # no context agent, or it failed: the session just has no summary
            return
        if text:
            self.session.context(run.id, text[:MAX_CONTEXT_CHARS], after)

    def get(self, run_id: str) -> Run | None:
        return self.runs.get(run_id)

    def list(self) -> list[dict]:
        """Every run as a plain dict, newest first."""
        return [r.snapshot() for r in reversed(self.runs.values())]

    def answer(self, run_id: str, text: str, asked: int | None = None) -> None:
        """Give the agent the human's reply. Raises LookupError for an unknown run, ValueError if it is not asking, or if
        `asked` names an earlier question (a second click must not approve something that was not on the screen)."""
        run = self.runs.get(run_id)
        if run is None: raise LookupError(run_id)
        if run.state != "asking" or run.reply is None or run.reply.done():
            raise ValueError("this run is not waiting for an answer")
        if asked is not None and asked != run.asked:
            raise ValueError("that answer was for an earlier question")
        run.reply.set_result(text)

    def drop_old(self) -> None:
        for run_id in [i for i, r in self.runs.items() if r.finished][:max(0, len(self.runs) - MAX_RUNS + 1)]:
            del self.runs[run_id]

    async def drive(self, run: Run) -> None:
        def on_status(state, text):
            if text:
                run.logs.append(text)
                del run.logs[:-MAX_LOG_LINES]
                run.lines_total += 1
                self.session.log(run.id, text)

        async def ask(question):
            run.question, run.state = question, "asking"
            run.asked += 1
            run.reply = asyncio.get_running_loop().create_future()
            self.session.log(run.id, question, "question")
            self.milestone(run, "question", f"the agent asked the human: {question}")
            try:
                answer = (await run.reply) or "no preference"
                self.session.log(run.id, answer, "answer")
                self.milestone(run, "answer", f"the human answered: {answer}")
                return answer
            finally: run.reply, run.question, run.state = None, None, "running"

        def on_debug(record):
            self.session.debug(run.id, record)

        media_type, attachments = None, []
        try:
            asked = {} if run.request.is_default else {"request": run.request, "on_debug": on_debug}
            r = await send_task(run.url, run.text, on_status=on_status, ask=ask, brief=run.brief, **asked,
                                service=self.session.settings.get("service_id") or None,   # the session's service id goes with every message
                                skillset=self.session.rules())                             # and the rules of its skillset with every task
            run.agent_task_id = r.get("task_id")
            run.tokens = r.get("tokens")
            if r["state"] == TaskState.TASK_STATE_COMPLETED:          # (a failed task returns no attachments)
                media_type, attachments = r.get("media_type"), r.get("attachments") or []
            if r["state"] == TaskState.TASK_STATE_COMPLETED:
                run.state, run.result = "completed", "\n".join(r["artifacts"]) or r["text"]
            else:
                run.state, run.result = "failed", r["text"] or f"ended in state {r['state']}"
        except Exception as e:                                  # the agent is gone, unreachable, or broke the protocol
            run.state, run.result = "failed", f"{type(e).__name__}: {e}"
        finally:
            run.ended = time.time()
            self.session.finish(run.id, run.result, ok=run.state == "completed", secs=round(run.ended - run.started, 1),
                                 agent_task_id=run.agent_task_id, tokens=run.tokens, media_type=media_type, attachments=attachments)
            self.milestone(run, "result", f"the run completed with this result: {run.result}" if run.state == "completed"
                           else f"the run failed: {run.result}")
