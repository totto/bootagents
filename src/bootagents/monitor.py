"""The web page: every agent process (up/down, pid, counts, recent tasks and logs) and a form to send a task to a running
top-level agent, with its log lines, questions and result shown as it works. http://127.0.0.1:9000 (if that port is taken
it takes another and says which; `bootagents-server` prints the address)

The page can start agents' work, so everything is local only: the Host header must be this page's own address (blocks DNS
rebinding), a cross-site Origin is refused, and writes must be JSON (a browser cannot send that cross-site without a
CORS preflight, which this server never grants). A task can only be sent to a registered top-level agent.

The page is plain static files (HTML, CSS and ES modules, no build step) in the `webui` package; the JSON API under /api is
all it uses. Routes: /, /agents, /roles, /skills, /workers, /sessions, /skillsets, /saved-skillsets, /run and /interfaces (the pages), /static/<file> (their files), /api/agents, /api/skills, /api/workers, /api/interfaces, /api/settings, /api/tasks, /api/tasks/<id>/answer, /api/setup (and the page /setup), /api/mcp/inspect and /api/mcp/servers... (and the page /mcp), /api/session(.md|.json),
/api/session/name, /api/session/new, /api/session/open, /api/session/skillset, /api/session/attachments/<file>,
/api/sessions, /api/sessions/<name>/md|json and /api/sessions/<name>/attachments/<file> (a file of a result, only ever as a
download), and the skillsets and the user skills (/api/skillsets..., /api/skills...)."""
import asyncio, httpx, time, uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

import json
from pathlib import Path
from urllib.parse import quote
from a2a.types import TaskState
import inspect
from dataclasses import replace
from google.protobuf.json_format import MessageToDict
import skills, webui
from functions.request import Request
from functions import agents as agent_list, context, tools, properties
from functions import auth, task as task_contract, tokens
from functions import guards, mcp_client, mcp_definitions, params, ports, registry, requirements, results, setup, skillset, skillset_draft, vault, web
from functions.registry import REG
from functions.core.runnable import Runnable, watch_parent
from functions.session import Session, sessions_dir
from functions.runs import Runs
from functions.serve import build_card, send_task

PORT = ports.preferred("monitor")                 # 9000, or BOOTAGENTS_MONITOR_PORT: the port it prefers; Monitor.run sets HOSTS from the one it really gets
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
MAX_TASK_CHARS = 20_000
CONTEXT_TIMEOUT = 120                             # seconds the context agent may take for one summary

def context_agent():
    """The registry entry of the running top-level context agent, or None."""
    return next((d for d in agents().values() if d.get("role") == context.CONTEXT and not d.get("parent_port")), None)

async def summarize(text, held=None):
    """Ask the context agent to write the context of a task (see functions.context). None if it is not running or fails."""
    target = context_agent()
    if target is None:
        return None
    more = {"request": Request(guardrails=held)} if held else {}             # the summarized task's content filters
    r = await asyncio.wait_for(send_task(f"http://127.0.0.1:{target['port']}", text, **more), CONTEXT_TIMEOUT)
    if r["state"] != TaskState.TASK_STATE_COMPLETED:
        return None
    return ("\n".join(r["artifacts"]) or r["text"]).strip() or None

# The page's session is saved by name in works/sessions, and gets a context summary after each step of a task.
RUNS = Runs(Session(store=sessions_dir()), summarizer=summarize)

def agents():                                   # agents register themselves; sub-agents appear and vanish live
    return registry.entries()                   # (entries of processes that no longer exist are dropped as they are read)

GRACE = 30                  # seconds an agent may stay silent before its registry entry is removed as stale
MISSING: dict[int, float] = {}   # port -> when its /status first failed to answer (and has not answered since)

async def one(c, d):
    """An agent's registry entry plus its live status. An agent that does not answer is shown as down, but its entry is
    only removed after GRACE seconds of silence: a busy agent (loading the Claude client, say) answers late, and an agent
    never registers itself again, so removing it on one missed answer would hide a healthy agent for good."""
    port = d["port"]
    try:
        r = await c.get(f"http://127.0.0.1:{port}/status", timeout=1.5)
        MISSING.pop(port, None)
        return {**d, **r.json(), "up": True}
    except Exception:
        if time.time() - MISSING.setdefault(port, time.time()) > GRACE:
            (REG / f"{port}.json").unlink(missing_ok=True)      # stale entry: the process is gone
            MISSING.pop(port, None)
        return {**d, "up": False, "recent": [], "logs": []}

def formats(role):
    """What the page shows beside the form: the input the role takes and the output it returns."""
    try:
        s = skills.get(role)
        return {"input": skills.input_hint(s), "output": s.output}
    except Exception:
        return {}

def tree_order(items):
    """Parents before their children, depth first, so the page can indent sub-agents under the agent that started them."""
    ports = {i["port"] for i in items}
    kids, roots = {}, []
    for i in items:
        p = i.get("parent_port")
        (kids.setdefault(p, []) if p in ports else roots).append(i)
    out = []
    def walk(i):
        out.append(i)
        for k in kids.get(i["port"], []): walk(k)
    for r in roots: walk(r)
    return out

def error(message, status):
    return JSONResponse({"error": message}, status_code=status)

def local_only(handler, write=False):
    """Wrap a route so only this page itself can call it (see the module docstring)."""
    async def guarded(request):
        if request.headers.get("host", "") not in HOSTS:
            return error("unknown host", 403)
        origin = request.headers.get("origin")
        if origin is not None and origin not in {f"http://{h}" for h in HOSTS}:
            return error("cross-site request refused", 403)
        if write and not request.headers.get("content-type", "").startswith("application/json"):
            return error("send JSON", 415)
        return await handler(request)
    return guarded

async def body_of(request):
    try:
        data = await request.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None

async def api(request):
    async with httpx.AsyncClient(headers=auth.headers()) as c:           # the agents' token, for their /status
        items = tree_order(await asyncio.gather(*[one(c, d) for d in agents().values()]))
    return JSONResponse([{**i, **formats(i.get("role") or i.get("name"))} for i in items])

async def list_skills(request):
    """Every role of the skill catalog with its definition (see skills.describe), for the Skills page. `user` marks the ones
    added in works/skills. With `?skillset=<name>` the roles that skillset has, with their values as they are under it."""
    values, defs = {}, ()
    name = request.query_params.get("skillset", "")
    if name and name != skillset.DEFAULT:
        try: sk = skillset.get(name)
        except LookupError as e: return error(str(e), 404)
        except ValueError as e: return error(str(e), 400)
        values, defs = sk.values, sk.embedded
    try:
        with skills.view(defs):
            token = params.use_layer(values)
            try:
                return JSONResponse([{**skills.describe(s), "user": skills.is_user(s.name)} for s in skills.load().values()])
            finally:
                params.reset_layer(token)
    except ValueError as e:
        return error(str(e), 400)

async def skill_errors(request):
    """The files in works/skills that were skipped because they break a rule, by file name."""
    return JSONResponse(skills.load_errors())

async def skill_options(request):
    """What the form that writes a skill offers: kinds, the runnables a user skill may name, the registered tools and handlers."""
    tools.ensure_loaded()
    return JSONResponse({
        "kinds": [{"kind": k, "label": skills.KIND_LABEL[k]} for k in skills.KINDS],
        "kind_runnable": skills.KIND_RUNNABLE,
        "runnables": sorted({s.runnable for s in skills.builtin().values()}),
        "tools": [{"name": n, "description": t.description, "handler": f"{t.fn.__module__}:{t.fn.__name__}"}
                  for n, t in sorted(tools._REGISTRY.items())],
        "roles": [s.name for s in skills.load().values() if s.kind != "repeat"],
        "mcp": mcp_definitions.offered(),                  # the saved servers' read tools a skill may name
        "search": list(web.SEARCHES), "max_rounds": task_contract.MAX_ROUNDS, "name_rule": skills.USER_NAME.pattern,
        "requirements": requirements.table(), "asks_user": list(requirements.ASKS_USER),
        "guardrails": properties.role_guards(),            # the form builds its limit fields from this
        "filter_types": list(properties.FILTER_TYPES),
        "by_kind": {k: [s.name for s in skills.load().values() if s.kind == k] for k in skills.KINDS}})      # roles to copy from, per kind                      # what each kind must say: the form marks it

async def skill_source(request):
    try: return JSONResponse(skills.user_source(request.path_params["name"]))
    except LookupError as e: return error(str(e), 404)

async def skill_template(request):
    try: return JSONResponse(skills.template(request.path_params["name"]))
    except LookupError as e: return error(str(e), 404)

async def save_skill(request):
    body = await body_of(request)
    if body is None or not isinstance(body.get("fields"), dict) or not isinstance(body.get("instructions"), str):
        return error('send {"fields": {...}, "instructions": string}', 400)
    try: s = skills.save_user(body["fields"], body["instructions"])
    except ValueError as e: return error(str(e), 400)
    except OSError as e: return error(f"could not save: {e}", 500)
    return JSONResponse({"name": s.name})

async def delete_skill(request):
    try: skills.delete_user(request.path_params["name"])
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 409)
    return JSONResponse({"ok": True})

async def get_setup(request):
    """The names of .env the properties refer to, for the Setup page (functions.setup.listing). A secret's value is never sent."""
    return JSONResponse(setup.listing(), headers={"Cache-Control": "no-store"})

async def save_setup(request):
    """Set or remove values in .env: {"values": {name: value or null}}. All are checked before any is written; the answer is the new
    listing, never a secret value."""
    body = await body_of(request)
    if body is None or not isinstance(body.get("values"), dict):
        return error('send {"values": {"name": "value", or null to remove it}}', 400)
    try:
        setup.save(body["values"])
        data = setup.listing()
    except ValueError as e: return error(str(e), 400)
    except OSError as e: return error(f"could not save: {e}", 500)
    return JSONResponse(data)

async def list_skillsets(request):
    return JSONResponse(skillset.listing())

def shared_options() -> list[dict]:
    """What a skillset's `values` may set: the shared properties (functions.properties) and every role parameter and tool secret."""
    out = [{"name": p.name, "label": p.label, "text": p.text, "secret": p.name in properties.secrets(),
            "default": p.default if isinstance(p.default, str) and p.default.startswith("@") else "",
            "kinds": list(properties.owners(p.name))}
           for p in (properties.BY_NAME[n] for n in properties.shared())]
    plain, slots = params.declarations(params.catalog(()))
    for name, rows in sorted(plain.items()):
        first = rows[0][2]
        out.append({"name": name, "label": name, "text": next((p.description for _, _, p in rows if p.description), ""),
                    "secret": False, "default": first.default or "", "kinds": sorted({w for w, _, _ in rows}), "type": first.type})
    known = {o["name"] for o in out}
    for name, rows in sorted(slots.items()):
        if name not in known and name not in params.PER_ROLE and not any(s.connection == name for _, s, _ in rows):
            out.append({"name": name, "label": name, "text": "a credential of " + ", ".join(sorted({w for w, _, _ in rows})),
                        "secret": True, "default": "@" + params.target(rows[0][1], name, {}), "kinds": []})
    return out

async def skillset_options(request):
    """What the form that writes a skillset offers: the roles a sub-agent may be, the tools and credentials, the limits."""
    roles = [{"name": s.name, "kind": s.kind, "description": s.description, "user": skills.is_user(s.name),
              "settable": [p for p in properties.table(s.kind) if p["skillset"] != properties.FIXED]}     # what a role based on it may set
             for s in skills.load().values() if s.spawnable]
    credentials = sorted({n for s in skills.load().values() for n in skills.declared_credentials(s)} | setup.referenced())
    return JSONResponse({"roles": roles, "tools": skillset.known_tools(), "credentials": credentials,
                         "credential_info": skillset.credential_info(),          # who uses each, and whether .env has it (yes/no only)
                         "shared": shared_options(),                             # what the `values` section may set
                         "limits": {"max_depth": task_contract.MAX_DEPTH, "max_agents": task_contract.MAX_AGENTS,
                                    "max_children": task_contract.MAX_CHILDREN,
                                    "max_tokens": [properties.MAX_TOKENS.least, properties.MAX_TOKENS.most]},
                         "text_chars": skillset.MAX_TEXT})

async def get_skillset(request):
    name = request.path_params["name"]
    try: sk = skillset.get(name)
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 400)
    return JSONResponse({**sk.to_dict(), "overlays": list(sk.embedded), "values": sk.values, "builtin": name in skillset.builtin(),
                         "file": skillset.dump(sk), "json": skillset.dump_json(sk), "md": skillset.dump(sk),
                         "warnings": skillset.warnings(sk), "status": skillset.credential_status(sk)},
                        headers={"Cache-Control": "no-store"})

def skillset_from_body(body):
    """The skillset the page's form describes. The body is its data form (functions.skillset.Skillset.to_dict) with `overlays` and
    `values`; ValueError says what is wrong (never quoting a value typed for a secret)."""
    if not isinstance(body, dict):
        raise ValueError("a skillset is a JSON object")
    body = dict(body)
    if body.pop("secrets", None):
        raise ValueError(skillset.NO_SECRETS)
    body.pop("embedded_names", None)                              # the names come from the roles in `overlays`
    body.pop("value_names", None)                                 # and from `values`
    if "values" not in body:                                       # a form that does not send them keeps them
        kept = skillset.values_of(body.get("name"))
        if kept: body = {**body, "values": kept}
    return skillset.from_dict(body, files=True)                     # (the form may define roles: a message may not)

async def save_skillset(request):
    """Create or replace a skillset (a JSON file in works/skillsets), checked like a file made by hand. The answer says where each
    secret its roles need stands (in .env or not)."""
    body = await body_of(request)
    try:
        sk = skillset_from_body(body)
        skillset.save(sk)
    except ValueError as e: return error(str(e), 400)
    except OSError as e: return error(f"could not save: {e}", 500)
    return JSONResponse({"name": sk.name, "warnings": skillset.warnings(sk), "status": skillset.credential_status(sk)})

async def preview_skillset(request):
    """What saving this form would write, without writing it: the JSON and the Markdown form, the problems that would stop a save,
    the warnings and where each secret stands."""
    body = await body_of(request)
    try:
        sk = skillset_from_body(body)
    except ValueError as e:
        return error(str(e), 400)
    problems = []
    try: skillset.validate(sk)
    except ValueError as e: problems.append(str(e))
    return JSONResponse({"json": skillset.dump_json(sk), "md": skillset.dump(sk) if "\n" not in sk.name + sk.description else "",
                         "problems": problems, "warnings": skillset.warnings(sk), "status": skillset.credential_status(sk)},
                        headers={"Cache-Control": "no-store"})

async def import_skillset(request):
    """Read a skillset document (JSON or Markdown) the page was given as a file or pasted text, and answer with its data form for
    the form. It saves nothing. A document with secret values is refused."""
    body = await body_of(request)
    text = body.get("text") if body else None
    if not isinstance(text, str) or not text.strip():
        return error("give the text of a skillset document (JSON or Markdown)", 400)
    if len(text) > 200_000:
        return error("the document is too large", 400)
    try: sk = skillset.parse_any(text)
    except ValueError as e: return error(str(e), 400)
    d = sk.to_dict()
    d["overlays"] = list(sk.embedded)
    d["values"] = sk.values
    return JSONResponse({"skillset": d, "format": "json" if text.lstrip("\ufeff \t\r\n").startswith("{") else "md",
                         "reaches": skillset.reaches(sk),
                         "problems": [m for m in (_problem(sk),) if m]}, headers={"Cache-Control": "no-store"})

def _problem(sk):
    try: skillset.validate(sk)
    except ValueError as e: return str(e)
    return ""

def named_download(text, media_type, filename, download):
    """A text answer that the browser shows, or with ?download=1 saves under `filename` (which may hold letters outside ASCII)."""
    headers = {"Cache-Control": "no-store"}
    if download:
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return PlainTextResponse(text, media_type=f"{media_type}; charset=utf-8", headers=headers)

async def skillset_json(request):
    try: sk = skillset.get(request.path_params["name"])
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 400)
    return named_download(skillset.dump_json(sk), "application/json", f"{sk.name}.json", "download" in request.query_params)

async def skillset_markdown(request):
    try: sk = skillset.get(request.path_params["name"])
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 400)
    try: text = skillset.dump(sk)
    except ValueError as e: return error(str(e), 400)
    return named_download(text, "text/markdown", f"{sk.name}.md", "download" in request.query_params)

async def export_skillsets(request):
    """Every skillset of the work area in one JSON document."""
    docs, errors = [], {}
    for item in skillset.listing():
        if item["builtin"]:
            continue
        try: docs.append(skillset.to_document(skillset.get(item["name"])))
        except (ValueError, LookupError, OSError) as e: errors[item["name"]] = str(e)
    body = {"format": skillset.FORMAT, "skillsets": docs, **({"errors": errors} if errors else {})}
    return named_download(json.dumps(body, indent=2, ensure_ascii=False) + "\n", "application/json", "skillsets.json", "download" in request.query_params)

DRAFTING = asyncio.Lock()                                           # one draft at a time: each is a model call

async def draft_skillset(request):
    """A draft skillset for a description (functions.skillset_draft): proposed by the model from the whole catalog and cleaned, for
    the person to read, change and save. Saves nothing."""
    body = await body_of(request)
    description = body.get("description") if body else None
    if not isinstance(description, str):
        return error("send the description of what the skillset is for", 400)
    async with DRAFTING:
        try: return JSONResponse(await asyncio.wait_for(skillset_draft.draft(description), 120), headers={"Cache-Control": "no-store"})
        except ValueError as e: return error(str(e), 400)
        except asyncio.TimeoutError: return error("the model took too long: try again", 504)
        except Exception as e: return error(vault.scrub(f"the draft failed: {type(e).__name__}: {e}")[:300], 502)

async def delete_skillset(request):
    try: skillset.delete(request.path_params["name"])
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 400)
    return JSONResponse({"ok": True})

async def list_workers(request):
    """The worker implementations (one per kind of agent), each with the text that explains it and the roles that run as it."""
    return JSONResponse(agent_list.implementations())

async def get_interfaces(request):
    """The numbers and key names the Interfaces page quotes, read from the code that enforces them."""
    wait = inspect.signature(watch_parent).parameters
    example = skills.get("word_counter")                                # an agent card as the code builds it, for a sample port
    return JSONResponse({
        "agent_card": MessageToDict(build_card(example.name, example.description, 51234, "work", example.description)),
        "limits": {"max_depth": task_contract.MAX_DEPTH, "max_children": task_contract.MAX_CHILDREN,
                   "max_agents": task_contract.MAX_AGENTS, "max_rounds": task_contract.MAX_ROUNDS,
                   "default_rounds": task_contract.DEFAULT_ROUNDS},
        "metadata": {"parent_task": "parent_task", "service_id": task_contract.SERVICE_KEY, "skillset": task_contract.SKILLSET_KEY,
                     "brief": "brief", "tokens": tokens.KEY, "request": task_contract.REQUEST_KEY,
                     "debug": task_contract.DEBUG_KEY, "ask": task_contract.ASK_KEY},
        "service_var": task_contract.SERVICE_VAR,
        "parent_check_s": wait["interval"].default, "parent_misses": wait["misses"].default,
        "tool_timeout_s": tools.TIMEOUT,
        "attachments": {"each_mb": results.MAX_BYTES // 1_000_000, "count": results.MAX_COUNT,
                        "total_mb": results.MAX_TOTAL // 1_000_000}})

async def get_settings(request):
    """What the page's session was made under: {"service_id": BOOTAGENTS_SERVICE_ID or None}. The menu shows it on every page."""
    return JSONResponse(RUNS.session.settings)

async def list_tasks(request):
    return JSONResponse(RUNS.list())

async def start_task(request):
    body = await body_of(request)
    try: port, text = int(body["port"]), str(body["text"]).strip()
    except Exception: return error('send {"port": number, "text": string}', 400)
    if not text or len(text) > MAX_TASK_CHARS:
        return error(f"the task must be 1 to {MAX_TASK_CHARS} characters", 400)
    with_context, history = body.get("context", True), body.get("history", context.EXCHANGES)
    if not isinstance(with_context, bool) or isinstance(history, bool) or not isinstance(history, int) or not 0 <= history <= context.MAX_HISTORY:
        return error(f'"context" is true or false and "history" a whole number from 0 to {context.MAX_HISTORY}', 400)
    debug = body.get("debug", False)
    if not isinstance(debug, bool):
        return error('"debug" is true or false', 400)
    try: held = guards.from_dict(body.get("guardrails"))
    except ValueError as e: return error(str(e), 400)
    target = agents().get(port)
    if target is None or target.get("parent_port"):
        return error("that is not a running top-level agent", 404)        # no sub-agents, no arbitrary ports
    role = target.get("role") or target.get("name", "agent")
    rules = RUNS.session.rules()
    if skills.get(role).spawnable and not rules.allows_role(role):          # (entry-point roles such as lead are not governed by the lists)
        return error(f"the session's skillset {rules.name!r} does not allow the {role} agent", 403)
    run = RUNS.start(f"http://127.0.0.1:{port}", role, text, with_context, history, debug, held)
    return JSONResponse({"id": run.id}, status_code=201)

async def answer_task(request):
    body = await body_of(request)
    if body is None or not isinstance(body.get("text"), str):
        return error('send {"text": string}', 400)
    asked = body.get("asked")
    if asked is not None and type(asked) is not int:
        return error('"asked" is the number of the question', 400)
    try: RUNS.answer(request.path_params["id"], body["text"].strip(), asked)
    except LookupError: return error("no such task", 404)
    except ValueError as e: return error(str(e), 409)
    return JSONResponse({"ok": True})

async def get_session(request):
    return JSONResponse(RUNS.session.snapshot())

async def get_debug(request):
    """The debug records of one task of the current session, from number `from` on (the page adds to what it has). `id` is the
    task's id, or `latest` for the newest task that has records."""
    wanted = request.path_params["id"]
    steps = [s for s in RUNS.session.steps if s["type"] == "debug"]
    step = steps[-1] if wanted == "latest" and steps else next((s for s in steps if s["task_id"] == wanted), None)
    if step is None:
        return error("there are no debug records for that task in this session", 404)
    try: start = max(int(request.query_params.get("from", "0")), 0)
    except ValueError: return error('"from" is a number', 400)
    task = RUNS.session.find(step["task_id"], "input") or {}
    run = RUNS.get(step["task_id"])
    return JSONResponse({"id": step["task_id"], "role": step["role"], "text": task.get("text", ""), "full": bool(step.get("full")),
                         "state": run.state if run else None, "total": len(step["records"]), "records": step["records"][start:]},
                        headers={"Cache-Control": "no-store"})

def attachment(text, media_type, extension):
    filename = quote(f"{RUNS.session.name}.{extension}")        # the name may hold letters outside ASCII
    return PlainTextResponse(text, media_type=f"{media_type}; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})

async def download_markdown(request):
    return attachment(RUNS.session.markdown(), "text/markdown", "md")

async def download_json(request):
    return attachment(json.dumps(RUNS.session.to_json(), indent=2, ensure_ascii=False), "application/json", "json")

async def rename_session(request):
    body = await body_of(request)
    if body is None or not isinstance(body.get("name"), str):
        return error('send {"name": string}', 400)
    try: RUNS.session.rename(body["name"])
    except ValueError as e: return error(str(e), 400)
    except FileExistsError: return error("a session with that name already exists", 409)
    except OSError as e: return error(f"could not rename: {e}", 500)
    return JSONResponse({"name": RUNS.session.name})

async def new_session(request):
    """Start an empty session (the saved one stays in works/sessions); an optional name, else one from the time, and an
    optional skillset to rule it (else the stack's default)."""
    body = await body_of(request) or {}
    name = body["name"].strip() if isinstance(body.get("name"), str) else ""
    rules = body["skillset"].strip() if isinstance(body.get("skillset"), str) else ""
    try: RUNS.session.new(name or None, rules or None)
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 400)
    except FileExistsError: return error("a session with that name already exists", 409)
    return JSONResponse({"name": RUNS.session.name})

async def list_sessions(request):
    """The saved sessions (and this one), newest first, to pick one to go on with."""
    return JSONResponse(RUNS.session.listing(), headers={"Cache-Control": "no-store"})

async def open_session(request):
    """Make a saved session the current one, so the Tasks page goes on in it. Refused (409) while a task of the current session is
    still running, because its progress would be lost."""
    body = await body_of(request)
    if body is None or not isinstance(body.get("name"), str):
        return error('send {"name": string}', 400)
    ids = {s["task_id"] for s in RUNS.session.steps}
    if any(r["id"] in ids and r["state"] in ("running", "asking") for r in RUNS.list()):
        return error("a task of the current session is still running: wait for it to end before opening another session", 409)
    try: RUNS.session.open(body["name"])
    except LookupError: return error("there is no saved session with that name", 404)
    except ValueError as e: return error(str(e), 400)
    return JSONResponse({"name": RUNS.session.name})

def saved_session(request):
    """The saved session named in the path as a read-only Session, or the error answer."""
    try: return RUNS.session.view(request.path_params["name"]), None
    except LookupError: return None, error("there is no saved session with that name", 404)
    except ValueError as e: return None, error(str(e), 400)

async def saved_session_markdown(request):
    s, err = saved_session(request)
    return err or named_download(s.markdown(), "text/markdown", f"{s.name}.md", "download" in request.query_params)

async def saved_session_json(request):
    s, err = saved_session(request)
    return err or named_download(json.dumps(s.to_json(), indent=2, ensure_ascii=False), "application/json", f"{s.name}.json", "download" in request.query_params)

async def get_attachment(request):
    """A file of a result of the current session, or of a saved one. Only ever a download: it may hold anything an agent or an
    outside system made, so it is never shown on this page's own address (where a script could start agents' work)."""
    name = request.path_params.get("name")
    session = RUNS.session
    if name is not None and name != session.name:
        session, err = saved_session(request)
        if err: return err
    try: entry, data = session.attachment(request.path_params["file"])
    except LookupError: return error("there is no such attachment", 404)
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(results.clean_name(entry.get('name')))}",
                             "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
                             "Cache-Control": "no-store"})

async def inspect_mcp(request):
    """Read what an MCP server offers, for the MCP page. It calls no tool and saves nothing; the address is https and public,
    and the key only an @name ending in _mcp_key (functions.mcp_client)."""
    body = await body_of(request)
    if body is None or not all(isinstance(body.get(k, ""), str) for k in ("url", "key", "header")) or not body.get("url"):
        return error("send {url, key, header}: the address of the server, and optionally @name of its key and the header", 400)
    try:
        url, key, header = mcp_client.settings(body["url"], body.get("key", ""), body.get("header", ""))
        found = await asyncio.to_thread(mcp_client.inspect, url, key, header)
    except ValueError as e:
        return error(str(e), 400)
    return JSONResponse(found, headers={"Cache-Control": "no-store"})

async def list_mcp_servers(request):
    return JSONResponse(mcp_definitions.listing())

async def get_mcp_server(request):
    try:
        return JSONResponse(mcp_definitions.load(request.path_params["name"]))
    except ValueError as e:
        return error(str(e), 404)

async def save_mcp_server(request):
    """Save the definition of an MCP server, with the tool texts the human saw and the marks they gave (functions.mcp_definitions)."""
    body = await body_of(request)
    if body is None or not isinstance(body.get("server"), dict):
        return error("send {server: {name, mode, url, auth_key, tools, ...}, replace}", 400)
    try:
        saved = mcp_definitions.save(body["server"], replace=body.get("replace") is True)
    except mcp_definitions.Exists as e:
        return error(str(e), 409)
    except ValueError as e:
        return error(str(e), 400)
    return JSONResponse(saved)

async def delete_mcp_server(request):
    try:
        mcp_definitions.delete(request.path_params["name"])
    except ValueError as e:
        return error(str(e), 404)
    return JSONResponse({"deleted": request.path_params["name"]})

async def set_session_skillset(request):
    """Choose the skillset of a session that has no task yet."""
    body = await body_of(request)
    if body is None or not isinstance(body.get("name"), str):
        return error('send {"name": string}', 400)
    try: RUNS.session.set_skillset(body["name"].strip())
    except LookupError as e: return error(str(e), 404)
    except ValueError as e: return error(str(e), 400)
    except PermissionError as e: return error(str(e), 409)
    return JSONResponse(RUNS.session.settings)

# The page itself is static files in the `webui` package (index.html, style.css, ES modules). Only the names listed here are
# served, never a path taken from the request, so there is nothing to traverse; tests/test_monitor.py checks the list is
# the whole folder. The headers keep the page to its own scripts: nothing inline, so text an agent produces cannot run.
PAGES = {"/": "index.html", "/agents": "agents.html", "/roles": "roles.html", "/skills": "skills.html", "/workers": "workers.html", "/sessions": "sessions.html", "/skillsets": "skillsets.html", "/saved-skillsets": "saved.html", "/run": "run.html", "/debug": "debug.html", "/interfaces": "interfaces.html", "/setup": "setup.html", "/mcp": "mcp.html"}          # the pages (each has the menu, see webui/menu.js)
STATIC = ("api.js", "agents.js", "app.js", "debug.js", "session.js", "dom.js", "interfaces.js", "mcp.js", "menu.js", "roleview.js", "roles.js", "run.js", "saved.js", "sendoptions.js", "sessions.js", "sessionview.js", "setup.js", "skills.js", "skillsets.js", "style.css", "workers.js")
MEDIA = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}
WEBUI = Path(webui.__file__).parent
PAGE_HEADERS = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"}

def asset(name):
    media = MEDIA[Path(name).suffix]
    async def serve(request):
        return Response((WEBUI / name).read_bytes(), media_type=media, headers=PAGE_HEADERS)
    return serve

app = Starlette(routes=[
    *[Route(path, local_only(asset(name))) for path, name in PAGES.items()],
    *[Route(f"/static/{name}", local_only(asset(name))) for name in STATIC],
    Route("/api", local_only(api)),                      # the old name of /api/agents
    Route("/api/agents", local_only(api)),
    Route("/api/skills", local_only(list_skills), methods=["GET"]),
    Route("/api/skills", local_only(save_skill, write=True), methods=["POST"]),
    Route("/api/skills/errors", local_only(skill_errors)),
    Route("/api/skill-options", local_only(skill_options)),
    Route("/api/skills/{name}/source", local_only(skill_source)),
    Route("/api/skills/{name}/template", local_only(skill_template)),
    Route("/api/skills/{name}/delete", local_only(delete_skill, write=True), methods=["POST"]),
    Route("/api/skillsets", local_only(list_skillsets), methods=["GET"]),
    Route("/api/skillsets", local_only(save_skillset, write=True), methods=["POST"]),
    Route("/api/skillset-options", local_only(skillset_options)),
    Route("/api/skillset-preview", local_only(preview_skillset, write=True), methods=["POST"]),
    Route("/api/skillset-import", local_only(import_skillset, write=True), methods=["POST"]),
    Route("/api/skillset-draft", local_only(draft_skillset, write=True), methods=["POST"]),
    Route("/api/skillset-export", local_only(export_skillsets), methods=["GET"]),
    Route("/api/skillsets/{name}", local_only(get_skillset), methods=["GET"]),
    Route("/api/skillsets/{name}/json", local_only(skillset_json), methods=["GET"]),
    Route("/api/skillsets/{name}/md", local_only(skillset_markdown), methods=["GET"]),
    Route("/api/skillsets/{name}/delete", local_only(delete_skillset, write=True), methods=["POST"]),
    Route("/api/setup", local_only(get_setup), methods=["GET"]),
    Route("/api/setup", local_only(save_setup, write=True), methods=["POST"]),
    Route("/api/mcp/inspect", local_only(inspect_mcp, write=True), methods=["POST"]),
    Route("/api/mcp/servers", local_only(list_mcp_servers), methods=["GET"]),
    Route("/api/mcp/servers", local_only(save_mcp_server, write=True), methods=["POST"]),
    Route("/api/mcp/servers/{name}", local_only(get_mcp_server), methods=["GET"]),
    Route("/api/mcp/servers/{name}/delete", local_only(delete_mcp_server, write=True), methods=["POST"]),
    Route("/api/settings", local_only(get_settings)),
    Route("/api/workers", local_only(list_workers)),
    Route("/api/interfaces", local_only(get_interfaces)),
    Route("/api/tasks", local_only(list_tasks), methods=["GET"]),
    Route("/api/tasks", local_only(start_task, write=True), methods=["POST"]),
    Route("/api/tasks/{id}/answer", local_only(answer_task, write=True), methods=["POST"]),
    Route("/api/session", local_only(get_session)),
    Route("/api/session/debug/{id}", local_only(get_debug)),
    Route("/api/session.md", local_only(download_markdown)),
    Route("/api/session.json", local_only(download_json)),
    Route("/api/session/name", local_only(rename_session, write=True), methods=["POST"]),
    Route("/api/session/new", local_only(new_session, write=True), methods=["POST"]),
    Route("/api/session/skillset", local_only(set_session_skillset, write=True), methods=["POST"]),
    Route("/api/session/open", local_only(open_session, write=True), methods=["POST"]),
    Route("/api/session/attachments/{file}", local_only(get_attachment)),
    Route("/api/sessions/{name}/attachments/{file}", local_only(get_attachment)),
    Route("/api/sessions", local_only(list_sessions)),
    Route("/api/sessions/{name}/md", local_only(saved_session_markdown)),
    Route("/api/sessions/{name}/json", local_only(saved_session_json)),
])

class Monitor(Runnable):
    port = PORT

    def run(self):
        RUNS.session.restore_latest()                                 # go on in the session that was last open, with its skillset
        sock = self.listen()                                          # PORT if it is free, else whatever the OS gives
        HOSTS.clear()
        HOSTS.update({f"127.0.0.1:{self.port}", f"localhost:{self.port}"})   # the Host header must be this page's real address
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])

main = Monitor.main

if __name__ == "__main__":
    main()
