# bootagents

Multi-process A2A agent demo. Every agent (the lead and all sub-agents) is its own Python process running the same
lifecycle: intake a task, run it while logging to its caller, optionally spawn sub-agents and wait for them, then finish
with one result. See README.md for the full description.

## Layout and terminology

- `src/bootagents/` holds the **runnables**: `lead`, `worker`, `web_worker`, `sql_worker`, `dummy`, `context`, `send`, `monitor`, `server`, `demo`. Each
  can be started as its own process and has a `main()` plus a console script (`bootagents-demo`, `-lead`, `-worker`, `-dummy`, `-context`,
  `-send`, `-monitor`, `-server`). `server` starts `monitor` + `lead` + `context` and stays up; `monitor` is the web page (port 9000)
  with a form that sends a task to a registered top-level agent. Its runs (`functions.runs.Runs`) are in memory: the
  page polls them, and an agent's question holds the run until `POST /api/tasks/<id>/answer`. `Runs.session`
  (`functions.session.Session`) is the page's session: JSON `{"name", "steps"}`, an array of `input`, `log` and
  `result` steps that share the run id as `task_id`. `Runs.start()` adds the input and an empty log, `drive()` appends log
  lines, the question and the human's answer (`kind` log/question/answer) and `finish()` adds the result (`ok` false for a
  failure). After each milestone (sent, question, answer, result) `Runs.milestone()` has the context written in the
  background, one summary at a time per task: `Runs(summarizer=...)` calls it with `functions.context.payload()` (goal,
  role, the previous context, the new log lines, the event) and adds the answer as a `context` step (`after` says which
  milestone); `monitor.summarize` sends it to the running top-level agent with role `context` (`bootagents.context:Context`,
  port 9500, an `LLMAgent` with `can_ask = False`; offline it answers `functions.context.offline_summary`). No context
  agent, or a failure: no step, and the run is unaffected. The history also goes forward: `Runs.start()` sends each task
  with a **brief** (`functions.context.brief(*session.earlier())`: the newest summary plus the last 5 completed
  tasks and their results, capped) in the message metadata (`task.with_brief`/`brief_of`, `Task.brief`, `send_task(brief=)`). A task may go without it or with another number of earlier
  tasks: `Runs.start(with_context=, history=)` (default `context.EXCHANGES`; 0 = the summary alone, `Session.earlier(limit=0)` gives no
  pairs), `POST /api/tasks` `{"context": bool, "history": 0..context.MAX_HISTORY}` (anything else is a 400) and the form's checkbox and number (`sendoptions.js`, kept in localStorage; the HTML's min/max/default must equal the constants, a test checks).
  `LLMAgent` passes `job.task.brief` to `llm.chat(..., brief)`, which puts it in the live system prompt; the task text
  stays the first message, so the offline stand-in, plain agents and the session's input are unchanged. Sub-agents are
  not given it (the lead writes their tasks); a new session is a new conversation. Events for a task not in the session (sent before `new()`)
  are ignored, so there is no generation counter. It is
  saved as `<name>.json` after every change in `sessions_dir()` = `works/sessions` (`works_dir()` is `BOOTAGENTS_WORKS`, relative to the project
  root, default `works/`, git-ignored, and also holds the sql databases; names are validated by `clean_name`, never a path); the monitor builds it with a
  store, `Runs()` alone is in memory (what tests use, and `tests/conftest.py` points `BOOTAGENTS_WORKS` at a temp folder).
  Routes: `/api/agents` (also `/api`), `/api/session`, `.md`, `.json`, `POST /api/session/name` (rename) and `POST /api/session/new`. Every agent writes `live` and `model`
  (from `llm.LIVE`/`llm.MODEL`) into its registry entry; the page's mode banner is built from the top-level LLM/loop
  agents' `live` flags. The page is static files in `src/webui/` (`index.html`, `style.css`, ES modules `app`, `api`, `agents`, `session`, `dom`;
  vanilla JS, no build step, DOM built with `textContent` never HTML strings), the pages of `monitor.PAGES`: Tasks at `/`, Agents at `/agents`, Roles at `/roles` (every role of the catalog with its definition, filterable, from `GET /api/skills` = `skills.describe`; `/roles?kind=plain` opens filtered), Skills at `/skills` (the editor of the user's own roles; `/skills?edit=<name>` opens one), Workers at `/workers` (the worker implementations from `GET /api/workers` = `agents.implementations()`), Sessions at `/sessions` (the saved sessions, to open one and go on in it: `Session.listing/open`, `GET /api/sessions`, `POST /api/session/open`, 409 while a task runs; `sessions.js`), Skillsets at `/skillsets` (the clean suggest/edit page, ends in a link to the Tasks page, `/?skillset=<name>`, which picks it for the session; `?name=` opens one, `skillsets.js`). The Tasks page has the session on top (id, the skillset it stores, "new session"; a session with tasks keeps its skillset), then the send form, the agent status and the cards; a role name in a log line or the agent list opens that role's rules in a popup (`roleview.js`), and "view session" opens the session as Markdown/JSON with copy and download (`sessionview.js`, also per saved session on the Sessions page via `GET /api/sessions/<name>/md|json`). A new session is saved at once (empty, with its skillset) and the monitor goes on in the last written session at start-up (`Session.restore_latest`, called in `Monitor.run`, not at import), so a restart keeps the session and its skillset; the Sessions list hides empty sessions that are not the current one, Saved skillsets at `/saved-skillsets` (the list, `saved.js`), Run at `/run` (`?id=<task id>`: one live run, `run.js`, reusing the cards of `session.js`) Setup at `/setup` (the credentials and parameters the roles declare, see the Parameters and the setup bullet) MCP at `/mcp` (`mcp.js`, `/api/mcp/...`: an MCP server's description and tools, read by `functions.mcp_client`, saved as pinned definitions in
  `works/mcp/` by `functions.mcp_definitions` (tool `access` is the human's mark; a definition never holds a key); no tool is
  called; a public server needs https, one on this computer or network may be http (the agent makes the call; the user's decision), link-local
  and reserved addresses are refused, `api` mode needs a public address, the key only as `@..._mcp_key`: keep it so; how roles use a saved
  server is the MCP tools bullet below) and Interfaces at `/interfaces` (how agents talk to each other: prose in the HTML, with the limits and metadata keys filled in from the code by `GET /api/interfaces` through `data-fill` attributes; a test checks every one resolves). They share the top menu `menu.js` mounts (four sections, Work / Skillsets / Roles / System, each with its pages as a row of tabs under the menu; `SECTIONS` lists every page once) into `<nav id="menu">`, which also shows the service id (`GET /api/settings`)
  (a new page: an HTML file, a `PAGES` entry in `monitor.py` and one in `menu.js`), their files at `/static/<file>` from the fixed
  list `monitor.STATIC` (a test fails if a file in the folder is not listed) with a CSP that forbids inline scripts, so a new
  script is a new file there, not a `<script>` block; every endpoint the page calls is in `webui/api.js`. A new
  file type or folder in `webui` needs a line in `pyproject.toml` package-data and `bootagents.spec`. Every monitor route goes
  through `local_only` (Host must be `127.0.0.1:9000`/`localhost:9000`, no foreign Origin, writes must be JSON); keep new
  routes behind it, because the page can start agents' work. `send` is the human's console client for one running agent (result on stdout, logs on stderr, exit codes
  0/1/2); `demo` and `send` share `functions.serve.send_task`, which relays an agent's questions to the human.
  `dummy` is a top-level `PlainAgent` subclass (port 9400, skill `dummy`, handler `handlers.dummy`): the template for a
  standalone agent of a fixed type, which skips the `Worker` factory. It is also spawnable, as the example of a role whose
  skill names a runnable other than `Worker`.
- `functions.core.agent.Agent` implements the A2A lifecycle (`execute` -> `drive` -> `work` -> `finish`), with `Job`,
  `Done`, `Pause` and `Result`. The eight agent types are base classes in their own modules and only differ in `work()`:
  `core.plain_agent.PlainAgent` (no LLM; runs the skill's `handler` function), `core.llm_agent.LLMAgent` (tool loop with
  `llm.chat`, capped by `max_steps`) and `core.loop_agent.LoopAgent(LLMAgent)` (adds the `spawn_subagents` tool; a spawn
  call is a "round": `start_round` -> wait on `job.events` -> `end_round`, and its result goes back to the model as the
  tool result), and `core.repeat_agent.RepeatAgent(LoopAgent)` (no LLM of its own: rounds of the skill's `worker` role then its
  `check` role as leaf sub-agents, via `LoopAgent.start_round(leaf=True)`/`collect`, until the checker's verdict is done, else
  a failure after `max_rounds`; its round state lives in `Job.round/phase/last/feedback`). `core.sql_agent.SQLAgent(LLMAgent)` is a general SQL interface (`kind: sql`, `database: <file in works/>` or `connection`; the skill only names
  the database): it offers the six tools of `functions.sql.make_tools(SQLite(path))` (`sql_describe`, `sql_ensure_table` (checks first, creates only a
  missing table), `sql_select`, `sql_export` (every matching row as an attachment), `sql_insert` (looks a row up by its key first; `on_exists` skip/update/error), `sql_update`), and the model turns the
  instruction into calls of them, so an LLM never writes SQL (names checked and quoted, values bound and type-checked, schema-validated by
  `tools.run`, every write one transaction; there is no delete/drop/raw-SQL tool: keep it that way, and keep writes denyable by skillset via
  `sql.WRITE_TOOLS`). An optional skill field `table` (`Skill.table`) limits a role to named tables (`make_tools(db, only=)` guards every tool). The built-in role is `sql` over `works/testdb.db`; `SqlInterface` is the abstract class, `SQLite` the implementation. `core.web_agent.WebAgent(LLMAgent)` (`kind: web`; skill fields `sites`, `search`, `max_requests`) offers
  the read-only tools `functions.web.make_tools` builds: `web_fetch`, `web_tables` and, with `search: brave`, `web_search`. All
  requests go through `web.Fetcher`, which is the security boundary and must stay so: public addresses only (every address a host
  resolves to, re-checked on each redirect: all agents listen unauthenticated on 127.0.0.1, so a web agent that could fetch
  loopback would let a page drive them; there is deliberately no switch for it), the `sites` list, robots.txt, size/time/rate
  limits, and `job.requests` against `max_requests`. Page text is untrusted: keep the `warning` on results and keep web agents
  without any tool that writes. The token of a site or API is the credential `auth_token`, **one per role**
  (`params.PER_ROLE`: `@<role>_auth_token` unless a skillset role says `@other`; never a shared value of a skillset).
  A role with `endpoint` (`check_endpoint`) reads that exact host only (`Fetcher(exact=True)`) and sends the token there and
  nowhere else (`Authorization: Bearer`, or the header `auth_header` names, `check_header`); a role without one never sends a
  token with a page read (site search aside). Keep it so. `search: site` (role `site_searcher`) swaps those
  tools for `web.make_site_tools` (`site_find_search`, `site_search`, `site_read`), bound per task by `WebAgent.tools_for` to the site named
  in the task text (`web.site_of`: the task is fixed at intake, a page cannot change it), with the fetcher limited to that domain; it finds a
  GET search form without JavaScript and never submits a POST. Its optional token (`auth_token`) goes only to the exact host the
  task names, over https, and only when the skill's `sites` lists that site by name (`credentials_of` declares it only then; a `*` role never
  sends it): keep it so, a `*` role plus a key would let any page-chosen site collect it. `tests/test_site_search.py` covers it. **`sql` and `web` roles run in their own
  executables**: their skill's `runnable` must be `bootagents.sql_worker:SQLWorker` / `bootagents.web_worker:WebWorker`
  (`skills.KIND_RUNNABLE`, enforced by the parser), `Worker.kinds` says which kinds a runnable hosts and `Worker.agent_class`
  imports the classes lazily, so the main build never imports `core.web_agent`/`core.sql_agent` (a test checks it). A new type
  is a new `Agent` subclass in its own module there, plus an entry in `Worker.agent_class` and `skills.KINDS`.
- **What an agent returns** (`functions.results`; README "What an agent returns"): always a text with its media type, plus
  `job.attachments` (files that only the human needs; a model never sees their content, only name, type and size). The text is
  what another agent works on. `Agent.finish` sends one artifact: a text part and a `raw` part per file (`results.parts`,
  never `data` parts); `serve.consume` reads them back (`r["attachments"]`, `r["media_type"]`), `LoopAgent` adds its
  sub-agents' files to its own (`RepeatAgent` keeps the accepted attempt's only), `Session.finish(attachments=)` writes them to
  `<sessions>/<name>.files/` and the monitor serves them **only as downloads** (nosniff, sandbox CSP): keep it so. A tool or
  handler attaches with `results.attach` (collected by `tools.run`; dropped when the call fails); LLM agents have `attach_file`
  (`handlers/files.py`, `can_attach`); API/folder answers that are not text are attached. `results.make` removes a held
  credential from a text file and refuses a binary one that holds it; the limits refuse, never shorten.
  **No result text is ever cut** (the user's decision, ahead of saving tokens): sub-agent texts go up whole, `{{result:name}}`
  inserts one into the answer, a model turn that stops at `llm.ANSWER_TOKENS` fails the task (`Turn.cut`). Don't add a cap
  that silently or partly drops result text (still shortened and marked, not changed yet: `api.py`'s answers and the
  earlier results in `context.brief`). A skill's `returns: json` is checked in `Agent.result_text`.
  **Results are kept small by the model, not by cutting**: `max_result_tokens` (model kinds) puts a compress instruction into
  `llm.system_prompt`, `LLMAgent.work` asks once more when an answer is over it (`Job.shortened`) and passes a longer one on
  whole; a loop agent's prompt tells it to compress sub-agent results.
  `work()` returns `Done(text)` or `Pause(text, who)`; a Pause is how a question to the human suspends the task, and
  `deliver_answer` resumes it (the job keeps the whole LLM message history, queue of pending calls, and spawn state).
- **Connectors** (`functions.core.connector_agent.ConnectorAgent(PlainAgent)`; README "Connectors"): no model; the task is
  `{"operation", "params"}` and the role's configuration says where it goes. `api_agent.APIAgent` (`kind: api`, `functions.api`)
  and `file_agent.FileStoreAgent` (`kind: files`, `functions.stores`: `FileStore` is the abstract class, `FolderStore` the only
  one). **Read only; keep it so** (GET only; writing would be a separate role with a human's approval). The address, the key and
  the operations are configuration, never from a task or a model. An API call goes through `web.Fetcher(exact=True)` and
  `get()` (no redirects, public addresses only), the key to that host alone, redacted in every form (`api.forms`); never put an
  address with a query into an error or a log. A folder is `@name` only, every path resolves inside it (junctions too), the
  program's folder, `works/` and `.env` are never a root, key-like and hidden files are never given. Results carry
  `connectors.UNTRUSTED`. A standard connector without an address is left out of the planner and of `blocked_roles`
  (`skills.configured`), and `skills.effective` returns the same object when nothing applies (the cached built-in catalog).
- `bootagents.worker.Worker` is a factory, not an agent: its `from_argv` reads the role's `kind` and returns the matching
  class (`agent_class`; a loop agent is just `LoopAgent`, it starts sub-agents by the role's `runnable`). `Lead` is a `Worker` with default role `lead` and port 9300. Do not add agent logic to those two;
  change the classes in `functions.core`. Roles differ only by skill file.
- `functions.tools` is the registry of Python functions (`@tool(name, description, schema)`), used both as a plain
  agent's `handler` and as an LLM `tools:` entry. Put your functions in `src/handlers/` (every module there is imported
  automatically). Inputs are validated against the schema and calls time out; the LLM can only name registered tools.
  Write handlers as specific, parameterised operations (never "run this SQL"), because their input comes from an LLM.
- `functions.task` holds the `Task` contract and the limits (`MAX_DEPTH`, `MAX_CHILDREN`, `MAX_AGENTS`). The caller's task
  id travels in message metadata (`with_parent`/`parent_id_of`); process context (role, depth, budget, parent port)
  travels on the command line.
- Every runnable subclasses `functions.core.runnable.Runnable`: call `super().__init__()`, implement `run()`, override
  `from_argv()` if it takes CLI args, and expose `main = MyClass.main` at module level (the console-script entry point).
  Start one from another with `MyClass.popen(*args)`, which runs `python -m <its module> <args>`.
- The generic process basics live in `Runnable`, not in `Agent`: context (`port`, `depth`, `budget`, `parent_port` and
  `context_parser()` for their CLI flags), the log buffer (`log`/`record`, shown by the monitor), child processes
  (`spawn_child`, `stop`, `free_port`, `wait_for_http`) and the parent watch (`main` starts it when `parent_port` is set).
  Put anything not specific to A2A there; `Agent` keeps only tasks, status updates, questions and results.
- `src/functions/` holds the shared libraries. The core classes sit under `functions/core/`: `runnable` (`Runnable`),
  `agent` (`Agent`), `plain_agent`, `llm_agent` and `loop_agent`. The helpers they use stay at the top level: `llm`, `tools`,
  `serve`, `task`, `registry`. New base classes go in `core`, new helpers beside `llm`. Runnables import from here;
  nothing in `functions` imports from `bootagents`, and it is never started directly.
  `functions.tools` imports the sibling `handlers` package lazily (`ensure_loaded`), which is the only upward import.
- Each worker implementation (the six agent classes) explains itself: `Agent.about` is a text the class sets from
  `functions.agents.IMPLEMENTATIONS` (one entry per kind: class, what it extends, build, text; nothing imported there, so the
  monitor can list the sql/web classes without importing them), every agent puts it in its registry entry and the monitor shows it.
  `tests/test_agents_list.py` checks each entry against the class it names. A new agent type adds its entry and `about = agents.about(kind)`.
- **Values, parameters and the setup** (`functions.env`, `refs`, `params`, `setup`; README "Values and properties",
  "Parameters"): **`.env` is the only store of values** (`env.values()/value()/set_values()`; `BOOTAGENTS_ENV` names another
  file). Only the program's own settings (`env.RESERVED`: `BOOTAGENTS_`, `A2A_`, `LLM_CORE_`) are put into `os.environ`;
  nothing may refer to them. A property gets `@name` or a literal at a level, the highest wins: class default
  (`properties.py`), skill file, the skillset's `values` (`params.use_layer`), a skillset role (`overlays`). A **secret**
  property (`llm_key`, `connection`, `auth_token`, tool `credentials`, a parameter of type `secret`) takes only `@name`;
  `functions.refs` is the guard (model key names are `llm_key...` and only `llm_key` refers to one; a plain property never
  refers to a secret's name or one ending in `_key`/`_token`/`_secret`/`_password`). **Every new path that reads or saves
  property values must go through `refs` and never echo a refused value.** A skill declares `param.<name>: <type>; ...` lines
  (`Skill.params`; `params.TYPES`); every agent resolves its own role's at intake (`Agent.load_params` -> `job.params`,
  `params.use` for the task; `self.param(job, name)`, `params.get` in a handler, `params.prompt_block()` in
  `llm.system_prompt`), so values never travel in messages: keep it that way, a value or a slot's target must never come from
  a task or a model. A required one missing refuses the task and `requirements.blocked_roles` drops the role from the planner.
  **Slots**: every declared credential is a slot; `params.target` gives the `.env` name; `skills.own_credentials`/
  `credentials_of` are slots, `skills.stored_credentials`/`credentials_needed` are `.env` names (what is loaded, granted,
  checked against a skillset's `credentials` list); `vault.use_aliases` maps slot -> name for the task, so tools keep reading
  their declared name. Don't cache anything built from a value or a credential on the agent instance. `llm.live(role)`/
  `model(role)` follow the role's `llm_key`/`llm_model`; clients are cached per key hash. The page `/setup` (`webui/setup.js`,
  `GET/POST /api/setup`, behind `local_only`) edits `.env`, all or nothing, never returns a secret and hides reserved names.
  Tests: `tests/test_params.py`, `tests/test_setup.py`, `tests/test_skillset_values.py`, `tests/test_env.py`.
- **Skillsets** (`functions.skillset`; README "Skillsets"): stored as JSON in `works/skillsets/<name>.json` (`dump_json`/`parse_json`/
  `to_document`; the older `<name>.md` is still read and replaced on the next save; `parse_any` reads either form, a document shown or
  downloaded is the same as the stored one, since it holds `@name`s and no secret). Its `values` (shared property values) are
  checked by `skillset.check_values`; only `value_names` travels, each agent reads the values from the file
  (`skillset.task_values`, floor included) and fails the task if one it names is gone; an old file with `secrets` or `params`
  is refused. A shared value never widens a role (`max_result_tokens` is a size, not a permission: a skillset may raise it). Routes:
  `/api/skillsets/{name}/json|md` (`?download=1`), `/api/skillset-export`, `/api/skillset-preview`, `/api/skillset-import` (none saves; all behind
  `local_only`). `functions.skillset_draft` drafts one from a description with the role `skillset_designer` (spawnable no; offline stand-in
  when there is no model): the model only gets the catalog text and answers by calling `propose_skillset`, whose answer is cleaned
  (unknown names dropped, numbers clamped, a free name) and validated, never saved, never given a secret. A skillset (built-in read-only `default` = everything)
  only narrows the catalog: allow/deny lists of roles, tools and credentials
  plus `max_depth/max_agents/max_children/max_tokens` and a text for the planner. A `Session` has one (`settings["skillset"]` =
  `skillset.snapshot`, the policy itself, so the session survives edits of the file; `set_skillset` only while it has no steps,
  `new(name, skillset)`), `Runs.drive` passes `session.rules()` to `send_task(skillset=)`, and it travels in message metadata
  (`task.with_skillset/skillset_of`, `Task.skillset`; an open skillset is not stamped; a value that does not parse must fail the task,
  never run it open). It is enforced in layers and each must stay: `llm.spawn_tool(roles)`/`system_prompt`/`catalog_text(allowed)`
  (planner view), `LoopAgent.refusal` (no `generalist` fallback for a name outside the list), `Agent.admit` at intake (every agent
  checks, messages are unauthenticated; `spawnable: no` roles such as lead/context are exempt), `LLMAgent.tool_specs/refuse_tool/check_tokens`,
  `LoopAgent.start_round` (credentials handed down, the skillset stamped on child tasks) and the monitor's 403 for a top-level target
  the skillset does not allow. `BOOTAGENTS_SKILLSET` is a floor every agent combines with the task's (`skillset.combine`: both must
  allow; an unusable name fails closed). A new agent type that adds tools or starts agents must go through those checks. The
  Skillsets page and `/api/skillsets*`, `/api/skillset-options`, `/api/session/skillset` are the editor; names go through `clean_name`.
- **Properties and credentials** (`functions.properties`; `PROPERTIES.md`): one hierarchy of declarations that mirrors the agent
  classes (`Agent` > `Plain` > `Connector` > `API`, `FileStore`; `LLM` > `Loop` > `Repeat`, `SQL`, `Web`), each with `needs`, `accepts`, `one_of`, `drops` and
  hardcoded defaults; a `Property` has a group (skill / setting / credential) and what a skillset role may do with it (describe /
  narrow / point / fixed). It is the single source: `skills.parse` refuses any other key, `skills.overlay` only lets a skillset set
  what is not fixed, `requirements.KINDS` and the forms are built from it, each agent class sets `declares` and
  `Agent.check_properties` refuses a role that sets more. It imports nothing, so the main build can read all of it. A new property
  or kind is declared there first, gets an overlay rule in `skills.overlay` when settable, then
  `python -m skills --properties PROPERTIES.md` (a test fails while it is stale) and the tables in `tests/test_properties.py`.
- **Roles in a skillset** (`Skillset.embedded` / `embedded_names`; README "Roles in a skillset"): **overlays** of standard roles
  (`overlays` in the JSON, `=== overlay ===` blocks in the Markdown), each `{"name", "role", <properties>, "notes", "params"}`
  checked by `skills.normalize_def` / `overlay` / `embedded_skills`. An overlay is a subset: it may narrow, point and describe,
  never change kind, code or instructions, or add a tool or site; never an overlay of an overlay or of a root role. Keep it so.
  **Definitions never travel**: the wire form (`to_dict`/`to_wire`/`snapshot`) has `embedded_names` only, `from_dict(files=False)`
  refuses `overlays` (a message cannot add a role), and only a top-level agent reads them from the file
  (`skillset.embedded_defs(named)`, in `Agent.execute`, filtered to the names the message carries; a missing one fails the task).
  They are held per task with `skills.use_embedded` (a ContextVar; `skills.load()`/`get()` see
  them, and still return the cached built-in dict when there are none) and handed to each sub-agent as a second stdin line, **only
  the roles it can need** (`skills.embedded_wire(role)` / `embedded_needed`) (`Runnable.popen(embedded=)`, `--skills-stdin`,
  `skills.adopt` in `Runnable.main` before the agent is built). A role the skillset defines is allowed by it (`allows_role`),
  `deny_roles` still refuses it. A parameter value an overlay sets is that role's own (`Param.own`): a skillset's shared value
  does not override it. A new place that serialises a skillset must not add `overlays` to a message or a session.
  `web_researcher` no longer searches: no built-in role uses a search token (tests that need one use the `brave_role` fixture; a
  role per engine is on `TODO.md`). Tests: `tests/test_properties.py`, `tests/test_embedded.py`, `tests/test_endpoint.py`.
- **Minimum requirements per kind** (`functions.requirements`): `KINDS` is the table of what a skill of each kind must have (a test
  keeps it equal to `skills.KINDS`/`agents.IMPLEMENTATIONS`: a new agent type adds its entry). `static_problems(fields, instructions)`
  returns *all* problems (used by `skills.save_user`, and `check(skill)` by `_check_user`; every built-in skill must pass `check`);
  `skills.parse` keeps its own first-error messages. `runtime_problems(skill)` (errors block, warnings only inform) is what
  `Agent.problems` shows in the registry entry (`ready`, `problems`) and `Agent.check_ready` enforces at intake. A loop/repeat agent
  combines the task's skillset with `not_ready_rules` (denies roles with errors, or whose required credential the skillset refuses;
  the reasons go into the skillset text the planner reads), so the planner view, the spawn refusal and the children all follow.
  A sql skill has `database` XOR `connection` (the NAME of a credential holding `sqlite:///<file>`; `sql.database_file`; never put
  the value or the string in a skill, a log or an error). `required_credentials` (the connection) blocks a role; other credentials
  only warn. `skillset.warnings` tells what a skillset takes from roles; the monitor returns it with a skillset.
- **User skills** (`skills.load()` = built-in + `works/skills/*.md`; `skills.builtin()` / `read_builtin()` are the built-in ones only and what
  `SKILLS.md` and the `AGENTS` test use): a user file cannot shadow a built-in name, must use a `runnable` some built-in role uses, a
  plain `handler` from `handlers.*` and `tools` that are registered (no code of its own), and a name that does not end in `_<digits>`
  (it would read as a `role_N` copy). A bad file is skipped and shown by `skills.load_errors()`; the folder is re-read after a change (`skills.refresh()`).
  Keep `load()` returning the cached built-in dict itself when there are no user skills (tests patch it). Routes `/api/skills` (GET/POST),
  `/api/skills/{name}/source|delete`, `/api/skills/errors`, `/api/skill-options`.
- `functions.agents.AGENTS` is the hardcoded list of every agent role by name with its executable (the runnable,
  `module:Class`); `agents.table()` prints it. `tests/test_agents_list.py` keeps it equal to the skill catalog, so a new
  role goes in both.
- `src/skills/` is the skill catalog: one `<role>.md` per agent role (frontmatter: name, description, use_when,
  avoid_when, asks_user (one of `requirements.ASKS_USER`, a fixed choice: never / only if essential information is missing / only if it is unclear which item is meant; the form is a select, `static_problems` refuses other text), `runnable: module.path:Class`, `input` and `output` (the formats the role takes and returns; shown
  to the planner, and `output` is added to an LLM agent's own prompt; a test checks that a plain skill's declared
  `output` names every field its handler returns); optional `kind: plain|llm|loop|repeat|sql|web|api|files`, `database` (sql), `handler` (plain), `tools`
  (llm/loop), `worker`/`check`/`max_rounds` (repeat; `skills.load` checks both roles exist and are not repeat roles), `spawnable: no`; body: the agent's instructions). `runnable` is the code a loop agent starts for the role
  (`LoopAgent.runnable_for` -> `core.runnable.resolve_runnable`, a lazy import by name, so `functions` still has no
  hard import of `bootagents`); most roles use `bootagents.worker:Worker`, `lead`, `dummy` and `context` have their own. A loop
  agent's prompt lists only the spawnable roles, with their kinds and runnables. Add a role by adding
  a file; the file name must match `name`, and `generalist` must stay (it is the fallback, and a loop agent so unknown
  roles can still delegate). `lead` is root-only. `SKILLS.md` at the project root is the generated planning document
  (`skills.catalog_markdown()`, written for an LLM to plan with; plain agents' input formats come from their handler's
  schema). After changing a skill file, a handler's schema or the limits in `functions.task`, run
  `python -m skills --write SKILLS.md`; a test fails while it is stale. Never edit it by hand.
- **Credentials** (`functions.vault`; README "Credentials"): values are in the git-ignored `.env`, never in `os.environ`
  (children inherit that) and never in a model query. A skill (`credentials:`) or `@tool(..., credentials=[...])` declares
  names; `skills.credentials_needed(role, root)` is what an agent holds (the root loop agent also holds every spawnable
  role's, so it can hand them down). `Runnable.main` and `Agent.task_secrets` load them (top-level: from `.env`, again each
  intake; a child: from its stdin, when `Runnable.popen(credentials=...)` added `--secrets-stdin`), `LoopAgent.start_round`
  passes each child `vault.grant(its role's names)`, a tool reads one with `vault.get` (only inside `tools.run`'s
  `vault.scope`), and `vault.scrub` runs on tool results, errors, `Runnable.record`, `Agent.send`, results, failures and
  questions. Do not log, return or print a value, put one in a task, or ask for one with `ask_user` (the answer goes into the
  conversation). Never read or print the user's `.env` (or an old `secrets.env`), or create one holding their real values;
  `tests/conftest.py` points `BOOTAGENTS_ENV` at a missing file so tests never see it (the `dotenv` fixture makes one), and
  `tests/test_vault.py` checks with a canary value that nothing leaks (model messages, logs, results, registry, command
  line). The `credential_check` role and `handlers/credentials.py` are the diagnostic and the template.
- **Standalone exe** (README "Standalone exe"): `pyinstaller bootagents.spec --noconfirm` builds three folders side by side in `dist/`: `bootagents/` (everything else), `bootagents-web/` and `bootagents-sql/` (the web
  and sql roles; the web one will hold Playwright, which is very large, hence its own build). A `Runnable` with
  `executable = "bootagents-web"` is started by `Runnable.popen` (when frozen) from `<dist>/bootagents-web/bootagents-web.exe`
  with `BOOTAGENTS_HOME` = the main folder so `.env` and `works/` stay there; a missing exe is a `RuntimeError`
  naming it. Each is one-folder (on
  purpose: one-file would unpack per agent process and `terminate()` would only end the stub). `bootagents.__main__`
  (`bootagents <command>` or `-m <module>`; also the `bootagents` console script and `python -m bootagents`) is the exe's
  entry point and is not a runnable. It exists because a frozen exe has no `python -m`: `Runnable.popen` still builds
  `<sys.executable> -m <module> ...`, and in the exe that re-runs itself, which runs the module with `runpy` as `__main__`.
  When frozen, `env.ROOT` is the exe's folder (`.env`, `works/`). A module that is only named by a string
  (skill `runnable:`, `handlers/` auto-import) is invisible to PyInstaller, so the spec collects whole packages; a new
  top-level package or data file needs a line in `bootagents.spec`. `build/` and `dist/` are git-ignored.
  **Linux** (`packaging/linux/`, README "Standalone exe" > "Linux"): PyInstaller cannot cross-compile, so `build.ps1`/`build.sh` run the same spec in a
  Debian container (`Dockerfile`: build, then unpack on a clean image and run `smoke.sh`, then export only a `tar.gz` of the three
  folders to `dist-linux/`, git-ignored). Launch code must stay platform-neutral: `Runnable.launcher` builds the sibling exe name from
  `sys.executable`'s own suffix (`.exe` or none), never a literal `.exe`. `.dockerignore` must keep `.env`, `secrets.env`, `apikeys.txt` and
  `works` out of the build context (a test checks it). A new top-level package needs a line in the spec as before, and the smoke test
  is where a missing module on Linux shows up.
- `AGENT_INTERFACES.md` documents the agent interfaces (wire protocol, start-up arguments, the plain/llm/loop types, writing a
  new agent, reusing the code in another project). Written by hand: update it when you change `functions.core`, `serve`,
  the skill fields or the task/limits contract.
- `tests/` holds the pytest suite.
- `evals/` is the eval rig (`python -m evals`, run by hand with the real model; dev tooling, nothing in `src/` imports it):
  one `evals/cases/<role>.toml` per role, check types in `evals/checks.py`, each run a sandbox with the role's real process.
  A new built-in role needs a case file (`tests/test_eval_cases.py` fails without one); `skillset_designer` is driven by
  `evals/draft.py` because the page calls it instead of sending a task.
  A model judge (`evals/judge.py`, default `claude-opus-5-5`; test rubrics with `--check-judge`) and approved results in
  `evals/baselines/` (`--approve`, the user's call). `functions.trace` writes model turns and tool calls when
  `BOOTAGENTS_TRACE` names a folder (the rig sets it): a new agent type that calls a model or runs a tool must call it, and
  everything in it goes through `vault.scrub`. The rig reads the `model call:` log line (`LLMAgent.token_line`); keep its form.
  `EVALUATION.md` holds the pattern, the per-role coverage table and the roadmap; keep the table up to date. Do not start a
  live eval unless asked (it costs tokens). Skills: `add-eval-cases`, `review-eval-run` in `.claude/skills/`.

- **Guardrails** (`functions.guards`, declared in `functions.properties`; README "Guardrails"; `tests/test_guardrails.py`):
  limits built into the agent classes, at four levels, **each only tighter**: class (`fixed`, in code), role (skill file:
  `guards.ROLE_GUARDS`, and `asks_user: never` = no `ask_user` tool), skillset, task request. Every class declares `guards`
  (it enforces them) or `cannot` (why it can't be concerned); a test keeps each guardrail on one side for every kind, so a new
  kind or guardrail must say. `Agent.execute` combines them into `job.guards`; `Agent.check_guards` (each class calls the one
  above) refuses a task, `check_deadline` runs before each step, `LLMAgent.tool_specs`/`refuse_tool` hide and refuse tools
  (both: a model can name a hidden one), `LoopAgent` limits and hides roles (`blocked`, `prompt_rules`), the connector, sql and
  web agents narrow what they build per task. `Tool.writes`/`Tool.network` (`@tool(..., writes=True, network=True)`) are what
  `read_only`/`no_network` go by: **mark every new tool**. `combine` can never loosen; keep it so, and keep the parent's
  `job.guards` going down to sub-agents (`LoopAgent.run_child`). A role written against its own guardrails is refused
  (`requirements.guard_problems`).
- **The task request** (`functions.request`, `task.with_request/request_of`, metadata `request`; README "The task request"):
  a fixed list of fields (`debug`, `guardrails`, `deadline`) set by the sender and passed down; a new field is declared there.
  A model never sets it, it never holds parameters, values or credentials, and one that does not parse fails the task.
- **Debug records** (`functions.trace`; README "Debug records"): with `debug`, `trace.write` also collects records for the task
  (`trace.use`), and `Agent.flush/note` send them as `WORKING` updates marked `debug`; parents forward them unchanged
  (`LoopAgent.collect`), `serve.consume` hands them to `on_debug` only, `serve.TaskStore` drops them from the history. The
  session keeps them in a `debug` step (counted, not sent, in `snapshot`; `/api/session/debug/{id}`, `webui/debug.js`), saves at
  most once a second while there are records and stops storing before the file would be too large to open. They are never part
  of a context summary or brief. A new step an agent takes calls `self.note(...)`; a model call records its input first
  (`LLMAgent.record_input`: only what is new). Values are whole, credentials scrubbed.
- **Asking the caller** (README "Asking the agent above"; `tests/test_debug_and_ask.py`): a sub-agent's `ask_caller` pauses
  with `Pause(q, ("caller", None))`, the question is marked `ask: caller` and no parent passes it up. The parent loop agent gets
  it as the result of the waiting call and answers with `answer_subagent` (`Job.open_question`, `caller_waiting`); no new
  round meanwhile; a model that won't answer is reminded once, then `between_steps` collects with "nothing"
  (`llm.NOTHING`). A repeat agent forwards it (`child_caller`). A web role with `sites: *` is never offered `ask_caller`: keep it so.
  The four asking and delegating tools are `llm.ALWAYS` (not role tools) and `history.EXEMPT` keeps the answers.
- **MCP tools of a role** (`functions.mcp_tools`; README "MCP servers"; the plan and what is left: `MCP_PLAN.md`): an llm or
  loop skill has `mcp.<server>: tool, tool` lines (`Skill.mcp`; property `mcp`, which sql, web and repeat drop). The agent
  builds them as ordinary `tools.Tool`s named `<server>__<tool>` from the saved definition (`LLMAgent.remote_tools`) and calls
  the server in its own process (`mcp_client.call`), never through a sub-agent. Keep: only the pinned texts reach the model;
  only tools marked `read` or `write`; **a `write` tool runs only after the human said yes to that exact call**
  (`Tool.approval` -> `LLMAgent.approval`: the question is made by code from the server, tool and whole arguments, an answer
  counts for the call that was shown, `Job.approving`, and the monitor refuses an answer to an earlier question,
  `Run.asked`; an agent with `can_ask = False` cannot write; keep all of it); the server's key is a slot of each role
  that attaches it, always meaning the `.env` name in the definition (`params.target` and `skillset.check_values` refuse to
  repoint a `..._mcp_key`); results carry `connectors.UNTRUSTED`; a skillset narrows with `tools`/`deny_tools`.
  Tests: `tests/test_mcp_tools.py`.
- **MCP servers we make go in `src/mcpservers/`** (the user's rule), every one of them, including bootagents' own (MCP_PLAN.md
  step 5). It does not exist yet: the first one adds it as a package, with its lines in `pyproject.toml` and `bootagents.spec`.
  Each has its own startup so it can be run and tested alone (`python -m mcpservers.<name>`, a `Runnable`): no monitor, lead or
  other agent needed, on 127.0.0.1, with a key. The saved definitions of the servers we call are
  `functions/mcp_definitions.py`.

Call the contents of `src/bootagents/` "runnables" in docs.

## Commands

```powershell
pip install -e ".[dev]"      # after adding or moving packages, reinstall so the editable install sees them
pytest                       # offline tests, no API key or network
bootagents-demo "request"    # end-to-end run; monitor at http://127.0.0.1:9000
```

**Do not run the test suite after every change.** Make the change, then wait for the user to tell you to run the tests. The
full suite takes several minutes and starts real processes. Until asked, run nothing more than a quick import check or
the one test you need to understand a failure you are looking at. When asked, say what you ran and what it showed.

## Conventions and gotchas

- Runnables launch each other via `Runnable.popen` (`python -m`), never by file path, so they work from any directory.
- `llm.py` uses Claude when the role's `llm_key` (default `@llm_key`) has a value, otherwise an offline stand-in. Default
  model is `claude-sonnet-5-5` (`llm_model`, default `@llm_model`). Keep the offline path working; the tests rely on it.
- Do not force `tool_choice` to `{"type": "tool"}`: current models reject it with a 400. Use `auto` and say so in the
  system prompt.
- Offline stand-in rules (see `llm.py` docstring): the lead splits on "and"/commas/`;`; any other agent offered the spawn
  tool does so for a `[delegate: a | role -> b]` marker in its task, and an agent calls a tool it has for `[use: tool {json}]`.
  Tests and demos use these to exercise nesting, plain agents and tools without an API key.
- `llm.chat` talks the Anthropic tool-use protocol (assistant `tool_use` blocks, then a user message of `tool_result`
  blocks answering every one). `LLMAgent.work` keeps that history in the `Job`; keep every tool call answered. The live
  path has not been exercised against the real API since it was written, so check it with one small live run when changing it.
- On Windows a connection to a closed local port takes ~2s to fail, so never retry-loop on connects without also checking
  the process is alive (`wait_for_card` does). A failing agent reports `up.failed(...)` and does not re-raise.
- Never block an agent's event loop: while it is blocked it cannot answer `/status`. `import anthropic` takes ~3s cold, so
  `llm._client()` does it in a thread and caches the client (the first live task used to freeze the lead, and the monitor
  then deleted its registry entry). For the same reason the monitor (`monitor.one`) shows a silent agent as down and only
  removes its registry entry after `GRACE` seconds of silence, never on one missed answer: an agent registers itself once.
- Inside a `python -m pkg.mod` process a class's `__module__` is `__main__`; `Runnable.popen` resolves the real name so
  agents can start agents. Run runnables with `-m`, never as plain scripts.
- The agent registry lives in the temp dir (`%TEMP%\bootagents-registry`, override with `A2A_REGISTRY`). On Windows,
  `terminate()` skips cleanup hooks, so stale entries can remain; whoever reads the registry drops entries whose pid is gone,
  and the monitor also removes ones that stay silent for `GRACE` seconds.
- Values and credentials go in `.env` (git-ignored, template `.env.example`), see the Values and Credentials bullets above.
  The user's API key is in `apikeys.txt` (git-ignored). Never print it, commit it, or write it to another file; pass it
  to a process through the environment only. `.env` is loaded by `functions.env.load()` from `functions/__init__.py` (only
  the `BOOTAGENTS_`/`A2A_` lines reach the environment; real environment variables win), values are never printed, and I must
  not create a `.env` containing the user's key. `tests/conftest.py` sets `BOOTAGENTS_NO_ENV_FILE=1` so the suite stays
  offline whatever `.env` holds; a new test that needs the file must clear that variable (see `tests/test_env.py`).
- Dependencies are declared in `pyproject.toml` (there is no requirements.txt). The a2a-sdk must be 1.x.
- Shell is PowerShell on Windows. **Ports are never picked for an agent** (no port table, no authority): `Runnable.listen()` binds
  the wanted port (9000 monitor, 9300 lead, 9400 dummy, 9500 context are only preferences, `ports.preferred(name)`, overridable with
  `BOOTAGENTS_MONITOR_PORT`/`_LEAD_PORT`/`_DUMMY_PORT`/`_CONTEXT_PORT`/`_WEB_PORT` (9600)/`_SQL_PORT` (9700) in `.env`; sub-agents ask for `0`) and falls back
  to any port the OS gives, keeps that exclusive socket open and hands it to uvicorn (`serve(..., sock=)`, so there is no
  chosen-then-taken race), and writes the real port to the `--announce` file its parent gave it (`ports.take_option` in
  `Runnable.main`). A parent uses `spawn_child(cls, *args, budget=)` then `await child_port(proc)`; launchers use
  `ports.new_announce`/`popen(announce=)`/`ports.wait_announced`. Never `free_port()` in production code (racy; it is for
  tests). Anything that needs an agent's address reads the registry (`functions.registry.entries()/find(role)`), never a
  hardcoded port; `bootagents-send` takes a role. Registry entries carry the pid and are pruned when the pid is gone
  (`ports.pid_alive`, which must never signal: `os.kill` terminates on Windows). `monitor.HOSTS` follows the real port.
  A test that starts the real server must not assume 9000/9300/9500.
- **Service id** (`BOOTAGENTS_SERVICE_ID`, `task.service_id()`; README "Settings"): `Task.service_id` is the incoming message's
  (`service_of`), else the process's environment. `Agent.message(up, text)` is how an agent sends anything about a task (it
  scrubs and stamps the id; use it, not a bare `new_text_message`), `finish`/the failure path/`requires_input` stamp it, and
  `LoopAgent.run_child` stamps the tasks and answers sent down (`with_service`). `send_task(service=)` stamps the first task
  and the human's answers, `consume` returns `service_id`. `Runs` sends under `session.settings["service_id"]`, and
  `Session.to_json()` is `{"name", "settings": {"service_id"}, "steps"}` (`settings` is re-read on `new()`). A new message
  type between agents must carry it. `tests/conftest.py` removes the variable so the suite does not depend on it.
- **Tokens** (`functions.tokens`; README "Tokens" and "Spending fewer tokens": `llm.cached_view` marks the prompt for the API cache, `Tokens.cache_read/cache_write` count it, `functions.history.shrink` turns old long tool results into stubs only when 40,000+ characters would go and then all at once (shrinking every step rewrote the cache every step), sub-agent results are never cut (see "What an agent returns"), and every live call logs `LLMAgent.token_line`; keep those when changing the tool loop): `llm.chat` returns `Turn.usage` (the API's counts; offline an estimate marked
  `estimated`), `LLMAgent.work` does `job.ledger.add(self.role, turn.usage)` after each call, `LoopAgent.run_child` merges each
  sub-agent's reported tokens into `job.ledger`, and `Agent.finish`/the failure path attach `job.ledger.to_dict()` as artifact /
  message metadata under `tokens.KEY`; `serve.consume` returns it as `r["tokens"]`. `Runs.drive` keeps it on the run and
  `Session.finish(tokens=)` stores it in the result step (`tokens` field, `### Tokens` in the Markdown); the page shows it
  under the result. A new agent type that calls a model must add its usage to the ledger.
- `bootagents-server --reload` (development) polls the `.py`/`.md` files of `bootagents`, `functions`, `handlers` and `skills` under `src/` (`server.snapshot/changed`, `Server.wait_for_change`), waits until a burst of saves has stopped, stops the three processes and starts them again; a failed start or a dead process waits for the next change instead of ending it. `webui/` is read from disk on every request and user skills are re-scanned, so neither restarts anything. `tests/test_server_reload.py` covers the watcher.
- `bootagents-server` starts children that `terminate()` does not stop on Windows (no cleanup hooks run), so a test that
  starts it must kill the whole tree (`taskkill /PID <pid> /T /F`, see `tests/test_server.py`).
