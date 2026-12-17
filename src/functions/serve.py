"""Tiny helper: host an AgentExecutor as an A2A server (JSON-RPC over HTTP)."""
import os, time, json, asyncio, atexit, contextlib, collections
import uvicorn
from functions import auth, ports, request as requests, results, tokens
from functions.registry import REG
from functions.core.task_queue import Refused
from functions.task import (ASK_KEY, DEBUG_KEY, DONE_KEY, QUESTION_KEY, REQUEST_ID_KEY, SERVICE_KEY, service_id, with_answer,
                            with_brief, with_request, with_service, with_skillset)
from starlette.responses import JSONResponse, HTMLResponse
from starlette.routing import Route
from a2a.server.agent_execution import AgentExecutor
from starlette.applications import Starlette
from starlette.middleware import Middleware
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
import httpx
from a2a.server.tasks import InMemoryTaskStore, InMemoryPushNotificationConfigStore, BasePushNotificationSender
from a2a.types import AgentCard, AgentInterface, AgentCapabilities, AgentSkill
from a2a.utils.errors import UnsupportedOperationError

PAGE = """<!doctype html><meta charset=utf-8><title>agent status</title>
<style>body{font:15px system-ui;margin:2rem;max-width:760px}td,th{padding:4px 10px;text-align:left}
.ok{color:#0a7}.busy{color:#d80}.err{color:#c33}</style>
<h2 id=h></h2><div id=m></div><table id=t></table>
<script>async function p(){const r=await fetch('status',{headers:{Authorization:'Bearer '+location.hash.slice(1)}});
if(!r.ok){h.textContent='needs the token: open this page as /dashboard#<token> (the token is in the registry folder, file .token)';return}
const s=await r.json();
h.textContent=s.name+' (pid '+s.pid+', port '+s.port+')';
m.innerHTML='uptime '+s.uptime_s+'s | active <b class="'+(s.active?'busy':'ok')+'">'+s.active+'</b> | done '+s.completed+' | errors '+s.errors;
t.innerHTML='<tr><th>task<th>input<th>state<th>secs</tr>'+s.recent.map(r=>`<tr><td>${r.id.slice(0,8)}<td>${r.input}<td class="${r.state=='error'?'err':r.state=='ok'?'ok':r.state=='done'?'ok':'busy'}">${r.state}<td>${r.secs}</tr>`).join('')}
p();setInterval(p,1000)</script>"""

class _Q:
    """Event-queue proxy: remembers the last task state the executor published."""
    def __init__(self, q): self.q, self.state = q, None
    async def enqueue_event(self, e):
        if e.__class__.__name__ == "TaskStatusUpdateEvent": self.state = e.status.state
        await self.q.enqueue_event(e)
    def __getattr__(self, n): return getattr(self.q, n)

class Tracked(AgentExecutor):
    """Wraps an executor and records what it is doing, for /status."""
    def __init__(self, inner, name, port):
        self.inner, self.name, self.port = inner, name, port
        self.t0, self.active, self.completed, self.errors = time.time(), 0, 0, 0
        self.log = collections.deque(maxlen=20)
    async def execute(self, context, event_queue):
        rec = dict(id=context.task_id or context.message.message_id,
                   input=(context.get_user_input() or "")[:60], state="running", t=time.time(), secs=0)
        self.log.appendleft(rec); self.active += 1
        try:
            q = _Q(event_queue)
            await self.inner.execute(context, q)
            from a2a.types import TaskState
            waiting = q.state == TaskState.TASK_STATE_INPUT_REQUIRED
            rec["state"] = "input-required" if waiting else "done"; self.completed += 0 if waiting else 1
        except asyncio.CancelledError:
            rec["state"] = "cancelled"; raise
        except BaseException:
            rec["state"] = "error"; self.errors += 1; raise
        finally:
            self.active -= 1; rec["end"] = time.time()
    async def cancel(self, context, event_queue):
        await self.inner.cancel(context, event_queue)
    async def wait_turn(self, message):
        """Hold a message for a running task until the task takes it (Agent.wait_turn); other executors take it at once."""
        wait = getattr(self.inner, "wait_turn", None)
        return await wait(message) if wait else None
    def give_turn_back(self, taken):
        if taken is not None: taken.release()
    def status(self):
        now = time.time()
        for r in self.log:
            r["secs"] = round(r.get("end", now) - r["t"], 1)
        return dict(name=self.name, pid=os.getpid(), port=self.port, uptime_s=int(now - self.t0),
                    active=self.active, completed=self.completed, errors=self.errors, recent=list(self.log),
                    logs=list(getattr(self.inner, "logs", []))[-8:])      # the executor's own log lines, if it keeps any

KEPT_WITH_FILES = 3            # finished tasks with attachments an agent keeps in memory
KEPT_FINISHED = 20             # finished tasks a sub-agent keeps: it is reused, so its memory must not grow with them
FINISHED = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")


class TaskStore(InMemoryTaskStore):
    """The server's tasks, in memory. A long-running agent would hold every file it ever returned, so only the last few tasks
    that had attachments are kept; with `keep`, only that many finished tasks of any kind."""
    def __init__(self, keep: int | None = None):
        super().__init__()
        self.with_files: list[str] = []
        self.keep, self.finished = keep, []

    async def save(self, task, context) -> None:
        kept = [m for m in task.history if DEBUG_KEY not in m.metadata.fields]      # debug records went to the caller as
        if len(kept) != len(task.history):                                          # they were made: none are held here
            del task.history[:]
            task.history.extend(kept)
        await super().save(task, context)
        if self.keep is not None and task.id not in self.finished:
            from a2a.types import TaskState
            if TaskState.Name(task.status.state) in FINISHED:
                self.finished.append(task.id)
                while len(self.finished) > self.keep:
                    await self.delete(self.finished.pop(0), context)
        if task.id not in self.with_files and any(p.HasField("raw") for a in task.artifacts for p in a.parts):
            self.with_files.append(task.id)
            while len(self.with_files) > KEPT_WITH_FILES:
                await self.delete(self.with_files.pop(0), context)


def build_card(name, desc, port, skill_id, skill_desc, push=False) -> AgentCard:
    """The A2A agent card an agent serves at /.well-known/agent-card.json: who it is, where to send messages (the real port) and
    what it accepts. Every agent has exactly one skill, whatever its role. The Interfaces page of the monitor shows one made here."""
    return AgentCard(
        name=name, description=desc, version="0.1",
        supported_interfaces=[AgentInterface(url=f"http://127.0.0.1:{port}/", protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=True, push_notifications=push),
        default_input_modes=["text/plain"], default_output_modes=["text/plain"],
        skills=[AgentSkill(id=skill_id, name=skill_id, description=skill_desc, tags=[skill_id])],
    )


class QueueingHandler(DefaultRequestHandlerV2):
    """The library's request handler, with one thing before it: a message for a running task waits for its turn (an answer to
    the open question does not). Without this the library runs a queued message on a task that has already ended."""
    def __init__(self, *args, turns, **kwargs):
        super().__init__(*args, **kwargs)
        self.turns = turns

    async def take_turn(self, params):
        try: return await self.turns.wait_turn(params.message)
        except Refused as e: raise UnsupportedOperationError(message=str(e)) from None

    async def on_message_send_stream(self, params, context):
        taken, started = await self.take_turn(params), False
        try:
            async for event in super().on_message_send_stream(params, context):
                started = True
                yield event
        except Exception:
            if not started: self.turns.give_turn_back(taken)       # it never reached the agent: the next one may
            raise

    async def on_message_send(self, params, context):
        taken = await self.take_turn(params)
        try: return await super().on_message_send(params, context)
        except Exception:
            self.turns.give_turn_back(taken)
            raise


def serve(name, desc, port, executor, skill_id, skill_desc, push=False, meta=None, sock=None, extra_routes=()):
    """Host the executor until the process ends. `sock` is the listening socket to serve on (see functions.ports.bind and
    Runnable.listen), which is how an agent gets a port the OS chose and no one else can take; without it `port` is
    bound here (and a busy one falls back to any free port). The agent card and the registry entry carry the real port.
    meta: extra fields written to this agent's registry entry (role, depth, parent_port, ...) for the monitor."""
    auth.token()                                  # make sure the token exists before the first call can arrive
    sock = sock or ports.bind(port)
    port = sock.getsockname()[1]
    card = build_card(name, desc, port, skill_id, skill_desc, push)
    extra = {}
    if push:
        store = InMemoryPushNotificationConfigStore()
        extra = dict(push_config_store=store,
                     push_sender=BasePushNotificationSender(httpx.AsyncClient(), store))
    executor = Tracked(executor, name, port)
    store = TaskStore(keep=KEPT_FINISHED if (meta or {}).get("parent_port") else None)
    handler = QueueingHandler(agent_executor=executor, task_store=store, agent_card=card, turns=executor, **extra)
    routes = create_agent_card_routes(card) + create_jsonrpc_routes(handler, rpc_url="/") + [
        Route("/status", lambda r: JSONResponse(executor.status()), methods=["GET"]),
        Route("/dashboard", lambda r: HTMLResponse(PAGE), methods=["GET"]), *extra_routes]
    @contextlib.asynccontextmanager
    async def lifespan(app):                      # advertise this agent so the monitor can find it
        REG.mkdir(parents=True, exist_ok=True)
        f = REG / f"{port}.json"
        f.write_text(json.dumps(dict(name=name, port=port, pid=os.getpid(), **(meta or {}))))
        atexit.register(lambda: f.unlink(missing_ok=True))
        try: yield
        finally: f.unlink(missing_ok=True)

    app = Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(auth.RequireToken)])
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])


async def connect(url, registry=None):
    """A2A client with no read timeout, so long-running agents can be awaited. It carries the agents' token (functions.auth): the one of this process's registry folder, or of `registry`
    when the agent runs under another one (the eval rig starts each run's agents in a sandbox with its own)."""
    from a2a.client import create_client, ClientConfig
    return await create_client(url, ClientConfig(httpx_client=httpx.AsyncClient(timeout=httpx.Timeout(None), headers=auth.headers(registry))))


async def own_events(stream, request: str, on_task=None):
    """The events of one request: what another request of the same task sent is left out (a waiting caller can see the tail
    of the one before it). `on_task(task_id)` is told the task's id as soon as an event carries it."""
    from google.protobuf.json_format import MessageToDict
    async for r in stream:
        kind = r.WhichOneof("payload")
        task_id = found = None
        if kind == "status_update":
            u = r.status_update
            task_id, found = u.task_id, MessageToDict(u.status.message.metadata).get(REQUEST_ID_KEY)
        elif kind == "artifact_update":
            u = r.artifact_update
            task_id, found = u.task_id, MessageToDict(u.artifact.metadata).get(REQUEST_ID_KEY)
        elif kind == "task":
            task_id = r.task.id
        if on_task and task_id: on_task(task_id)
        if found is None or found == request:
            yield r


async def send_task(url, text, on_status=None, ask=None, brief="", service=None, skillset=None, request=None, on_debug=None,
                    task=None, on_task=None, registry=None):
    """Hand one task to the agent at `url` and see it through: log lines go to on_status(state, text), and whenever the
    agent needs the human (INPUT_REQUIRED) the question goes to the async function `ask` and its answer is sent back.
    `brief` is what came before the task (see functions.context.brief); it rides along in the message metadata.
    `skillset` (functions.skillset.Skillset) is the rules the task runs under: it travels with the task and every sub-agent task
    below it (None, or one that restricts nothing, sends none).
    `request` (functions.request.Request) is what is asked of every agent of the task: debug records, which then go to
    `on_debug(dict)` as they are made, and guardrails; its max_seconds counts from now.
    `service` is the service id to send it under (default: BOOTAGENTS_SERVICE_ID); it is stamped on the task and on the human's
    answers, and the summary's "service_id" is the one the agent's answer carried.
    `registry` is the registry folder of the agent's own stack when it is not this process's (see connect).
    `task` is the id of a running task this is the next request for: it runs when the preceding ones have
    their results, and the call returns with this request's own result. `on_task(task_id)` is told the id once it is known.
    The summary's "tokens" is what the task cost, sub-agents included (functions.tokens), or None. Returns the final summary from consume(); without `ask`, a question ends the call with its state INPUT_REQUIRED."""
    from a2a.helpers import new_text_message
    from a2a.types import SendMessageRequest, TaskState
    client = await connect(url, registry)
    try:
        sid = service_id() if service is None else service
        ids = {} if task is None else {"task_id": task}
        msg = with_skillset(with_service(with_brief(new_text_message(text, role=1, **ids), brief), sid), skillset)
        own = msg.message_id
        if request is not None:
            with_request(msg, requests.started(request))
        def record(text):
            try: data = json.loads(text)
            except ValueError: return
            if on_debug and isinstance(data, dict): on_debug(data)
        while True:
            stream = own_events(client.send_message(SendMessageRequest(message=msg)), own, on_task=on_task)
            r = await consume(stream, on_status=on_status, on_debug=record)
            if r["state"] != TaskState.TASK_STATE_INPUT_REQUIRED or ask is None:
                return r
            answer = new_text_message(await ask(r["text"]), role=1, task_id=r["task_id"], context_id=r["context_id"])
            msg = with_answer(with_service(answer, sid), r.get("question"))
    finally:
        await client.close()


async def consume(stream, on_status=None, on_debug=None):
    """Drain an A2A response stream into one summary: final state, ids, status text, artifact text, the media type of that
    text and the attachments (functions.results.Attachment), and "ask": "caller" when the pause is a question for the caller.
    A debug record (a status update marked as one) goes to `on_debug(text)` alone: it is never a log line or a status."""
    from a2a.types import TaskState
    from a2a.helpers import get_stream_response_text, get_artifact_text
    from google.protobuf.json_format import MessageToDict
    out = dict(state=None, task_id=None, context_id=None, text="", artifacts=[], tokens=None, service_id=None,
               media_type=None, attachments=[], ask=None, question=None)
    def took(meta):                                   # what the agent said its task cost and which service it was for, from artifact or message metadata
        d = MessageToDict(meta)
        if isinstance(d.get(tokens.KEY), dict): out["tokens"] = d[tokens.KEY]
        if isinstance(d.get(SERVICE_KEY), str): out["service_id"] = d[SERVICE_KEY]
    def received(artifact):                           # what is in a result besides its text
        media_type, files = results.read(artifact)
        out["media_type"] = media_type or out["media_type"]
        results.add(out["attachments"], files)
        took(artifact.metadata)
    async for r in stream:
        k = r.WhichOneof("payload")
        if k == "task":
            t = r.task; out.update(task_id=t.id, context_id=t.context_id, state=t.status.state)
            out["artifacts"] += [get_artifact_text(a) for a in t.artifacts]
            for a in t.artifacts: received(a)
            took(t.status.message.metadata)
        elif k == "status_update":
            u = r.status_update
            if DEBUG_KEY in u.status.message.metadata.fields:
                if on_debug: on_debug(get_stream_response_text(r))
                continue
            if DONE_KEY in u.status.message.metadata.fields:      # this request is done; the task goes on with the next one
                out.update(task_id=u.task_id, context_id=u.context_id, state=TaskState.TASK_STATE_COMPLETED)
                took(u.status.message.metadata)
                continue
            out.update(task_id=u.task_id, context_id=u.context_id, state=u.status.state,
                       text=get_stream_response_text(r),
                       ask=MessageToDict(u.status.message.metadata).get(ASK_KEY),
                       question=MessageToDict(u.status.message.metadata).get(QUESTION_KEY))
            took(u.status.message.metadata)
            if on_status: on_status(out["state"], out["text"])
        elif k == "artifact_update":
            out["artifacts"].append(get_stream_response_text(r))
            received(r.artifact_update.artifact)
        elif k == "message":
            out["text"] = get_stream_response_text(r); out["state"] = TaskState.TASK_STATE_COMPLETED
    return out
