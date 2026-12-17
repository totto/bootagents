# Agent interfaces

How to talk to an agent, what each agent type does, and how to write a new one, for building agents in another project
from this code. It describes what the code does today; the source is the reference
(`src/functions/core/`, `src/functions/serve.py`, `src/functions/task.py`, `src/functions/tools.py`, `src/skills/`).
[SKILLS.md](SKILLS.md) is a different document: the generated catalog of roles for a planning LLM.

Contents: [1. What an agent is](#1-what-an-agent-is) · [2. Talking to any agent](#2-talking-to-any-agent-the-wire-interface) ·
[3. Starting an agent](#3-starting-an-agent-the-process-interface) · [4. The agent types](#4-the-agent-types) ·
[5. Special agents](#5-special-agents-lead-dummy-context) · [6. Writing a new agent type](#6-writing-a-new-agent-type) ·
[7. Reusing this in another project](#7-reusing-this-in-another-project)

## 1. What an agent is

An agent is one OS process that serves the [A2A protocol](https://a2a-protocol.org) (a2a-sdk 1.x, JSON-RPC over HTTP) on
`127.0.0.1:<port>`. It runs one task at a time per task id through a fixed lifecycle, whatever its type:

1. **Intake**: a caller (the human, or another agent) sends a task as a text message.
2. **Run**: the agent works and streams log lines back. It may stop to ask the human a question, and carries on once it
   has the answer.
3. **Spawn** (loop and repeat agents only): it starts sub-agents, relays their logs and questions upward and waits for
   their results.
4. **Finish**: it returns exactly one result (or one failure), then stops the sub-agents it started.

What an agent *is* (its role) is a skill file, `src/skills/<role>.md`. What it *does* is decided by its **type**
(`kind` in the skill):

| kind | class | uses an LLM | what `work()` does |
|---|---|---|---|
| `plain` | `PlainAgent` | no | runs one registered Python function on the task text and returns its output |
| `llm` | `LLMAgent` | yes | a model conversation with tools until the model answers |
| `loop` | `LoopAgent(LLMAgent)` | yes | the same, plus a `spawn_subagents` tool that starts child agents |
| `repeat` | `RepeatAgent(LoopAgent)` | no | runs a worker role, then a checker role, round after round until the checker says done |
| `sql` | `SQLAgent(LLMAgent)` | yes | the same conversation as `llm`, with six typed tools over the database the skill names (a general SQL interface) |
| `web` | `WebAgent(LLMAgent)` | yes | the same conversation as `llm`, with read-only tools to read web pages and (if the skill allows) search the web |
| `api` | `APIAgent(ConnectorAgent)` | no | one call to one configured HTTP API, read only; the task is the call |
| `files` | `FileStoreAgent(ConnectorAgent)` | no | list, find or read in one configured folder; the task is the call |

`ConnectorAgent` is a `PlainAgent`.

Every agent process runs the same code (`Agent`); the types differ only in `work()`.

## 2. Talking to any agent (the wire interface)

The interface is the same for all types, so a caller does not need to know which type it is talking to.

### Endpoints

| URL | What |
|---|---|
| `GET /.well-known/agent-card.json` | the A2A agent card: `name` = the role, `description` = the skill's description, one skill (id `work`), the JSON-RPC binding (A2A protocol 1.0) at `http://127.0.0.1:<port>/`, `streaming: true`, `text/plain` in and out. It is also how you tell an agent is up. |
| `POST /` | A2A JSON-RPC (`SendMessage` and the other A2A methods) |
| `GET /status` | JSON: `name, pid, port, uptime_s, active, completed, errors, recent[] (id, input, state, secs), logs[]` (the last log lines) |
| `GET /dashboard` | a small HTML page that polls `/status` |

### Sending a task

A task is a text message from the user role. Optional metadata keys on the message:

| metadata key | meaning |
|---|---|
| `parent_task` | the caller's own task id, when the caller is an agent (shown in the agent's first log line) |
| `service_id` | the service this task belongs to (`BOOTAGENTS_SERVICE_ID`: 1 to 64 of letters, digits and `. _ : @ / -`, otherwise ignored). The agent keeps it as `job.task.service_id` (the message's, else its own environment's) and stamps it on **every** message it sends about the task: log lines, questions, the result artifact's metadata and the failure message, and on the tasks and answers it sends to sub-agents. `send_task(..., service=)` sets it; `r["service_id"]` is the one the answer carried. |
| `skillset` | the rules the task runs under: a JSON text (at most 20,000 characters) with `roles`, `deny_roles`, `tools`, `deny_tools`, `credentials` (lists, or `null` for everything), `max_depth`, `max_agents`, `max_children`, `max_tokens`, `text` and `value_names` (names only: the values are read from the skillset's file by each agent, see 4.7 and the README, "Values in a skillset"). Absent means the whole catalog; an open skillset is not sent. An agent combines it with its stack's (`BOOTAGENTS_SKILLSET`: what both allow), keeps it as `job.task.skillset`, refuses to run if it does not allow the agent's role (`Agent.admit`, except for roles that never run as sub-agents), hides and refuses the tools it does not allow (`LLMAgent.tool_specs`/`refuse_tool`), stops once it has used `max_tokens` (`check_tokens`), and a loop agent passes it down with each sub-agent's task after checking the roles, depth and children (`LoopAgent.refusal`, `max_depth`). A value that does not parse fails the task. `send_task(..., skillset=)` sets it. |
| `brief` | what came before this task: earlier tasks and their results as one text. An `llm`/`loop` agent adds it to its system prompt; a `plain` agent ignores it. Never sent to sub-agents (the parent writes their tasks). |
| `request` | the **task request**: what the sender asks of every agent of the task, as a JSON text: `{"debug": true, "guardrails": {...}, "deadline": <seconds since 1970>}`, every field optional (`functions.request`). Absent means nothing is asked. It is kept as `job.task.request`. A loop agent stamps each sub-agent task with its `debug`, with **everything that holds it** (its role's guardrails and the request's) and with its deadline, so a sub-agent is never looser than its parent. A request with an unknown field or a wrong value fails the task. A model cannot set it. `send_task(..., request=Request(...))` sets it and counts `max_seconds` from then. |

The agent itself is started with the rest of the task's context (role, depth, budget); see section 3.

### What comes back

The response is a stream. Only the states below are used:

| state | when | `text` |
|---|---|---|
| `WORKING` | many times | one log line, `"  " * depth + "[role] message"`, for example `[word_counter] running handlers.text:word_stats` |
| `INPUT_REQUIRED` | the agent (or one of its sub-agents) needs an answer | the question; for a sub-agent's question it starts `[role] asks: `. With the status message's metadata `ask: "caller"` it is a question for the caller, not for the human (`r["ask"]`). |
| `COMPLETED` | finished | no status text: the result is an **artifact** named `"<role> result"` with a text part and one `raw` part per attachment (below). The last `WORKING` line before it is `[role] finished`. |
| `FAILED` | any exception, a bad input, a step cap, a sub-agent failure | `"<role> failed: <repr of the error>"` |

**Debug records.** With `debug` in the request, a `WORKING` update whose message has the metadata key `debug` is not a log
line but one **record**: its text is a JSON object `{"time", "role", "task", "event", ...}`. Events: `task` (text, parent, depth,
brief, parameters, credential names, guardrails, skillset), `model_input` (step, model, the messages added since the call before,
and `system` and `tools` when they changed), `model` (the answer's blocks, usage, seconds), `tool` (name, input, output, error),
`shrunk`, `round` and `verdict` (repeat), `question` (to, text), `answer`, `result` (text, tokens, files by name, type and size)
and `failed`. A parent passes its sub-agents' records on unchanged, so the caller gets the whole tree's, as they are made.
`consume(..., on_debug=)` gets each record's text, `send_task(..., on_debug=)` the parsed object; they never reach `on_status`.
Credential values are replaced; nothing else is cut. An agent keeps no records in its task history.

**The result.** The text part is the whole answer, never shortened; its `media_type` is `application/json` when it is a JSON
object or array (or the role says `returns: json`, which is checked), else `text/plain`. Each **attachment** is a part with
`raw` (the bytes; the library encodes them for transport), `filename` and `media_type`. A caller must use the text for further
work and only pass attachments on: an agent adds its sub-agents' attachments to its own result. `functions.results` has the
type (`Attachment(name, media_type, data)`), the limits (10 MB each; 20 and 25 MB per task) and `read(artifact)`, which checks
what another process sent. A2A's `get_artifact_text` reads only text parts, so a client that ignores `raw` parts still works.
`data` parts are not used: they turn integers into floating point numbers.

**Tokens.** Every terminal answer says what the task cost: the artifact's `metadata` (COMPLETED) or the failure message's
`metadata` (FAILED) holds `{"tokens": {"input", "output", "total", "calls", "by_role": {role: {input, output, total, calls}},
"estimated"?}}`. It is the whole tree: an agent's own model calls plus what each sub-agent reported (which already includes
its own sub-agents), so a loop agent's answer is the cost of the request. A plain agent reports zeros. `estimated` is present
and true when any call was counted by the offline stand-in (about 4 characters a token) rather than by the API. Live input
counts include prompt-cache writes and reads. A new agent type gets this by calling `job.ledger.add(role, turn.usage)` after
each model call; `Agent.finish` and the failure path attach it. `functions.tokens` has the types (`Tokens`, `Ledger`) and
`describe()` for a one-line form. A client reads it as `r["tokens"]` from `send_task()`/`consume()` (None if absent).

To **answer a question**, send a new message with the same `task_id` and `context_id` the question came with. The agent
resumes where it stopped. A task that is cancelled (`cancel`) drops its state and stops its sub-agents.

A result and every log line, question and failure are scrubbed of credential values the process holds (section 4.7).

### As a client in Python

`functions.serve` has the client side. One call sends a task, shows the log, and relays questions to you:

```python
from a2a.types import TaskState
from functions.serve import send_task

async def ask_human(question: str) -> str:
    return input(question + "\n> ")

r = await send_task("http://127.0.0.1:9300", "Compare SQLite and DuckDB",
                    on_status=lambda state, text: text and print(text),
                    ask=ask_human)               # without ask=, a question ends the call (r["state"] is INPUT_REQUIRED)
# r = {"state", "task_id", "context_id", "text", "artifacts": [result text, ...], "tokens": {...} or None,
#      "media_type": "text/plain" | "application/json" | None, "attachments": [Attachment, ...], "service_id"}
if r["state"] == TaskState.TASK_STATE_COMPLETED:
    print("\n".join(r["artifacts"]))
```

From the console: `bootagents-send <port|url> "task"` (result on stdout, logs on stderr, `-o <folder>` saves attachments, exit code 0 completed, 1 failed, 2 no
agent answering). `consume()` turns any A2A response stream into the same summary dict, and `connect(url)` makes a client
with no read timeout.

### The registry entry

While an agent runs it writes `<registry>/<port>.json` (the registry is `%TEMP%\bootagents-registry`, or `A2A_REGISTRY`)
and removes it on exit. The monitor uses these to list agents; you can too.

```json
{"name": "researcher", "port": 51234, "pid": 4321, "role": "researcher", "kind": "llm", "about": "Holds a conversation with the model. ...",
 "depth": 1, "parent_port": 9300, "live": false, "model": null, "credentials": [], "ready": true, "problems": []}
```

The `port` is the one the agent really got from the OS (there is no port table: two entries never share a port), and `pid` lets
a reader drop the entry of a process that is gone (`functions.registry.entries()` does, `registry.find(role)` looks agents up by
role; `bootagents-send lead "task"` uses it). `about` is the text the agent's class uses to explain itself (`Agent.about`, from `functions.agents.IMPLEMENTATIONS`; a new agent type sets its own). `credentials` holds names only, never values. `live` is true when an API key is set (the agent calls the real model).

## 3. Starting an agent (the process interface)

```text
python -m bootagents.worker <role> <port> [--depth N] [--budget N] [--parent-port P]
bootagents.exe worker <role> <port> ...            (the PyInstaller build; see README "Standalone exe")
```

| argument | meaning | default |
|---|---|---|
| `role` | the skill to run under (`skills.get(role)`; an unknown role falls back to `generalist`, `researcher_2` maps to `researcher`) | none, or the class's `default_role` |
| `port` | the port it would like (`0`: any). If it is taken the agent listens on a free one instead, logs it, and announces the real port: see below | none, or the class's `default_port` |
| `--announce` | a file to write the real port into once listening; a parent starts a child with this and waits for the file | none |
| `--depth` | 0 for the root; one more per level | 0 |
| `--budget` | how many more sub-agents this agent and its descendants may start | `MAX_AGENTS` (12) |
| `--parent-port` | the port of the agent that started this one | none |
| `--secrets-stdin` | credentials arrive as JSON on stdin (see 4.7); added by a parent, never by hand | off |

Every runnable is started the same way (`MyClass.popen(*args)` runs `python -m <module> <args>`), so one process can
start another from anywhere.

**Ports.** Nothing chooses a port for an agent. `Runnable.listen()` (called by `Agent.run` and the monitor) opens the
listening socket itself, on the wanted port if it is free and on any free port the OS gives otherwise, keeps it open (it is
handed to the web server already listening, so the port cannot be taken in between) and writes the real number to the
`--announce` file if there is one. A parent starts a child with `spawn_child(cls, *args, budget=...)` (no port), then
`await child_port(proc)` is the number; a child that dies first makes that wait fail at once. A launcher that starts
top-level runnables does the same with `ports.new_announce()`, `Runnable.popen(..., announce=path)` and `ports.wait_announced`.
The fixed ports (9000, 9300, 9400, 9500) are preferences: `ports.preferred(name)` gives the standard one, or the value of
`BOOTAGENTS_MONITOR_PORT` / `_LEAD_PORT` / `_DUMMY_PORT` / `_CONTEXT_PORT` / `_WEB_PORT` (9600) / `_SQL_PORT` (9700) from the environment or `.env`; a runnable's
`default_port` is set from it. See `functions/ports.py`.

**Lifetime.** A top-level agent (no `--parent-port`) stays up until stopped. A child checks its parent's `/status` every
2 seconds and exits after 3 misses, so a crashed parent leaves no orphans. A parent ends its children with
`terminate()` when the round or the task is over.

**Separate executables.** The `sql` and `web` types run in their own PyInstaller builds (`bootagents-sql`, `bootagents-web`; the
web one will hold a browser, which is very large). A runnable opts in with `executable = "bootagents-web"`; when frozen,
`Runnable.popen` then starts `<dist>/bootagents-web/bootagents-web.exe -m <module> <args>` (a sibling of the main build's folder)
instead of itself, with `BOOTAGENTS_HOME` set so `.env` and `works/` are the main build's. A missing exe raises an error
naming it. Credentials still go on the child's stdin. From source the attribute does nothing. A skill whose kind is `sql` or
`web` must name the matching runnable (`skills.KIND_RUNNABLE`), so a loop agent starting the role gets the right exe.
To put another kind in its own build: subclass `Worker` with `kinds` and `executable`, add it to `skills.KIND_RUNNABLE` and a
`build(...)` line in `bootagents.spec`.

**Limits** (`functions.task`): `MAX_DEPTH = 2` (an agent at depth 2 cannot spawn), `MAX_CHILDREN = 4` per spawn call,
`MAX_AGENTS = 12` for a whole request (the budget is split down the tree).

## 4. The agent types

### 4.1 Plain agent (`kind: plain`): no LLM

Runs one Python function on the task text, in a thread with a 30 second timeout (`tools.TIMEOUT`), and returns what it
returns. Use it for a database read or update, a calculation, a call to a service: anything where the work is fixed code
and an LLM would only add risk.

**Input.** The task text is the function's input, in one of two forms:
- a JSON object, used as the function's arguments (checked against its schema);
- any other text, which goes into the function's single required string field. If the function needs several fields,
  the task must be a JSON object, or the task fails with `the task for <tool> must be a JSON object with the fields: ...`.

**Output.** The function's return value: a string as is, anything else as JSON text. The same value is the artifact's text.
A function that has a file to hand over calls `results.attach(name, data)` and returns what `attach` returned (name, type,
size) or its own summary; the files of a call that fails are dropped (`handlers/files.py`).

**To add one**, two files:

```python
# src/handlers/text.py            (every module in src/handlers is imported automatically)
from functions.tools import tool

@tool("word_stats", "Count the words and sentences in a text and find its longest word.",
      {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})
def word_stats(text):
    ...
    return {"words": 12, "sentences": 2, "longest_word": "analytics"}
```

```markdown
<!-- src/skills/word_counter.md -->
---
name: word_counter
runnable: bootagents.worker:Worker
input: the text to analyse.
output: a JSON object {"words", "sentences", "longest_word"}.
kind: plain
handler: handlers.text:word_stats
description: Counts the words and sentences in a text and finds its longest word. A plain Python function, no LLM.
use_when: exact counts for a given text are needed.
avoid_when: the task needs judgement about the text rather than counts.
asks_user: never.
---
Runs handlers.text:word_stats on the task text.
```

Run `python -m skills --write SKILLS.md` afterwards (a test fails while it is stale). A plain skill's `output` must name
every field its handler returns (a test checks this). A plain agent cannot ask the human.

**As a standalone top-level agent** (a fixed port, started by you, not spawned): subclass `PlainAgent`, set the defaults,
and expose `main` (this is `src/bootagents/dummy.py` in full):

```python
from functions.core.plain_agent import PlainAgent

class Dummy(PlainAgent):
    default_role, default_port = "dummy", 9400

main = Dummy.main
if __name__ == "__main__":
    main()
```

Handlers take their arguments from an LLM or a person, so write them as specific, parameterised operations (never "run
this SQL"). Inputs are validated against the schema, with a flat schema of `string`, `integer`, `number`, `boolean`,
`array` and `object` fields.

### 4.2 LLM agent (`kind: llm`)

A model conversation with a fixed set of tools. The skill file's body is the model's instructions; the skill's `output` is
appended to them as "The result you return must be: ...".

**Loop** (`LLMAgent.work`): ask the model; if it calls tools, run each and give all the results back; repeat until it
answers without a tool call (that answer is the result). Capped at `max_steps = 6` model turns, and then the task
fails (`<role> used all 6 steps without finishing`).

**Tools the model sees:**
- every tool named in the skill's `tools:` line (comma-separated names registered with `@tool`);
- every tool of a saved MCP server the skill names (`mcp.<server>: tool, tool`; `llm` and `loop` skills), as
  `<server>__<tool>`: the agent calls the server itself (README "MCP servers"). A tool marked `write` pauses the task
  (`INPUT_REQUIRED`, as `ask_user` does) until the human approves that call; it does not count toward the two questions;
- `attach_file(name, content)`: a text file for the human, added to the result (every LLM agent has it; `can_attach = False`
  takes it away, and a skillset can refuse it);
- `ask_user(question)`: only if the class has `can_ask = True` (the default), the role's `asks_user` is not `never`, the
  task has no `no_questions` guardrail and it has asked fewer than 2 times. This pauses the task with `INPUT_REQUIRED` and
  resumes with the human's answer as the tool result.
- `ask_caller(question)`: only for a **sub-agent** (the task has a `parent_task`), at most 3 times in a task. It pauses the
  task with `INPUT_REQUIRED` marked `ask: "caller"`; the answer, or "the caller has nothing to add", comes back as the tool
  result. A web role that may read any site (`sites: *`) is not given it, so that a page cannot have it send data away.

The model can only name registered tools: an unknown tool name comes back to it as an error result. A tool that raises
comes back as an error result too (with credential values removed), so the model can recover. The same function can be a
plain agent's handler and an LLM tool.

**Minimal role:**

```markdown
---
name: archivist
runnable: bootagents.worker:Worker
input: plain text saying what to find or store.
output: plain text: what was found or stored.
kind: llm
tools: note_finder, note_keeper
description: Looks up and stores notes.
use_when: ...
avoid_when: ...
asks_user: only if it is unclear which note is meant.
---
You are an archivist. Use the notes tools to answer. Do not invent notes.
```

**The size of the result.** An optional `max_result_tokens` (1 to 16,000; model kinds except `repeat`; a skillset may set it lower or higher) replaces the default
"be concise (under 120 words)" in the prompt with an instruction to compress the result to that size. An answer estimated over
it (4 characters a token) is asked for once more, if a step is left; a still longer one is returned whole and logged. A loop
agent's prompt always tells it to compress its sub-agents' results into its answer.

**A whole answer or none.** One model turn is at most `llm.ANSWER_TOKENS` (16,000) output tokens; a turn that stops for
`max_tokens` or a full context window fails the task. With `returns: json` in the skill, an answer that is not JSON is asked
for once more, then the task fails.

**Customising.** Subclass `LLMAgent` to change `max_steps`, `can_ask` or `can_attach`, to offer more tools (`extra_tools(job)` returns
tool specs) and to run them (`run_call(job, up, call)` returns a `Result`, or a `Pause` to wait for the human). See
`bootagents/context.py` (`can_ask = False`).

**Offline.** Without a model key (the role's `llm_key`, by default `LLM_KEY` in `.env`), `llm.chat` answers with a scripted stand-in (rules in the `functions/llm.py`
docstring) so the whole flow runs and is testable with no network. Keep that path working. The role's `llm_model` (by
default `LLM_MODEL` in `.env`, else `claude-sonnet-5-5`) picks the model. Do not force `tool_choice` to a specific tool: current models reject it, so the
prompt tells the model to use the tool and `tool_choice` stays `auto`.

### 4.3 Loop agent (`kind: loop`)

An LLM agent that can also delegate. It has everything in 4.2 (but `max_steps = 8`) plus the tool
`spawn_subagents`:

```json
{"subagents": [{"role": "researcher", "task": "self-contained instruction"},
               {"role": "word_counter", "task": "the text to count"}]}
```

- `role` is one of the skills that are `spawnable` (the model is given the catalog: each role's kind, runnable, input and
  output format, so it can write a task a plain agent accepts). `lead` and `context` are `spawnable: no`.
- Each call is a **round**: the parent starts one process per sub-agent, each on a free port, runs them in parallel,
  forwards their log lines upward verbatim and relays a sub-agent's question as its own (`[role] asks: ...`, answered
  by the same human), and waits for all of them. The results go back to the model as the tool result, one block per role:

  ```text
  ## researcher
  <its result>

  ## word_counter
  {"words": 12, ...}
  ```

  Every block is the sub-agent's whole text (never cut); a line under it names the files that came with it. The model may
  then spawn again or answer. A repeated role in one call becomes `role_2`, `role_3`, and one that was used in an earlier round
  is headed `role#2`. In its answer, `{{result:<block name>}}` is replaced by that block's text, unchanged.
- The tool is offered only while `depth < MAX_DEPTH` and the budget has room. If a round cannot start, the model gets an
  error result.
- If any sub-agent fails, the parent fails too (`<role> failed: ...`).
- **A sub-agent's question for its caller** does not go up: it is the result of the call that was waiting
  (`[role] asks you: ...`), the round stays open, and the parent's model answers with `answer_subagent(role, answer)`
  (no `answer`: nothing to add). That call returns the next question or the round's results. No new sub-agents can be
  started while one waits. A model that finishes without answering is reminded once; then the sub-agent is told there is
  nothing to add and the results are given to the model.
- **Which code runs for a sub-agent** is the `runnable:` line of its skill. The class there is started with
  `<role> <port> --depth <n> --budget <n> --parent-port <port>`, so a custom runnable for a role must accept those
  arguments (subclass `Worker`, or `Agent`, which parses them for you).

A loop agent is the right choice for the root of a request. For a sub-agent, prefer `llm` or `plain`: delegation costs a
process per child and counts against the budget.

### 4.4 Repeat agent (`kind: repeat`): do it until a condition is met

No LLM of its own. It runs the same task again and again, each round as two sub-agents, until a checker says it is done.
The skill names the roles and the limit:

```markdown
---
name: refine
runnable: bootagents.worker:Worker
input: plain text: what to write, and what makes it good enough.
output: plain text: the final version, which the checker accepted.
kind: repeat
worker: writer          # the role that does the task each round
check: done_check       # the role that says whether it is done
max_rounds: 3           # optional: default 3, at most 10 (functions.task.MAX_ROUNDS)
description: ...
use_when: ...
avoid_when: ...
asks_user: only if its writer asks.
---
Notes for people reading the skill; a repeat agent has no model prompt.
```

`worker` and `check` must be roles of the catalog and must not themselves be repeat roles (the catalog fails to load
otherwise).

**One round:**
1. The **worker** is started with the task. From round 2, an `llm` or `loop` worker gets the task text followed by its
   previous result and the checker's feedback ("This is attempt 2. Your previous attempt was: ... It is not done yet: ...
   Improve on it"). A `plain` worker always gets the task text unchanged, so a plain worker can poll something.
2. The **checker** is started with the JSON text `{"task": <the original task>, "result": <the worker's result>,
   "round": <n>}`. A `plain` checker is sent only the fields its handler's schema declares (so `json_valid` takes just
   `result`); an `llm` checker gets all three and its skill says what to do with them.
3. The checker's result is read as a verdict: a JSON object `{"done": true|false, "feedback": "..."}`, or text, where
   text starting with `DONE` (any case, as a whole word) means done and anything else is not done and is itself the
   feedback. Only a real JSON `true` counts.

**Ending.** Done: the result of the whole agent is the worker's latest result. Not done after `max_rounds` rounds: the
task **fails** with `the condition was not met after N rounds; the last result was: ...`. A sub-agent that fails (or
cannot start) fails the task. A question from the worker or checker is relayed to the human like any sub-agent's, and the
task resumes in the same round.

**Cost and limits.** The worker and the checker are leaves: they cannot start sub-agents, and each takes one agent of the
budget (so a round costs two, and a repeat agent cannot run at `MAX_DEPTH`). They are started as processes like a loop
agent's children, one after the other, a fresh process per attempt.

**The condition is a role.** For an exact test write a plain checker:

```python
# src/handlers/checks.py
@tool("json_valid", "Say whether a text is valid JSON; if not, say what is wrong with it.",
      {"type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"]})
def json_valid(result):
    try: json.loads(result)
    except ValueError as e: return {"done": False, "feedback": f"not valid JSON ({e})"}
    return {"done": True, "feedback": ""}
```

with a skill `json_check.md` (`kind: plain`, `handler: handlers.checks:json_valid`). For a judgement write an `llm` role
whose instructions tell the model to return `{"done": ..., "feedback": ...}` and nothing else (`done_check`). A plain
checker must name its schema fields among `task`, `result` and `round`.

The shipped examples are `refine` (writer until done_check approves), `done_check` and `json_check`. Offline, an `llm`
checker never says done, so `refine` fails after its rounds; `json_check` passes as soon as the text is JSON.

**To make one:** a skill file as above, nothing else. To change how rounds work, subclass `RepeatAgent` (`worker_task`,
`check_task`) and return it from `Worker.agent_class`.

### 4.5 SQL agent (`kind: sql`): a general SQL interface

An LLM agent (everything in 4.2: the conversation, `ask_user`, `max_steps = 6`, error results the model can recover from) that
is an interface to **one database**. The skill only names it; the agent offers six typed tools and the model turns the
instruction it was given (words, or a SQL statement) into calls of them. The model never writes SQL.

```markdown
---
name: sql
runnable: bootagents.sql_worker:SQLWorker
input: plain text: what to store, read or change in the database ...
output: plain text: what was done, with the number of rows read, added, skipped or changed ...
kind: sql
database: testdb.db              # a SQLite file name; the file is kept in the work area (works/) and created if missing
                                 # (or `connection: @<name>`, a value in .env that is sqlite:///<file>; exactly one of the two)
description: ...
use_when: ...
avoid_when: ...
asks_user: only if essential information is missing    # one of three fixed texts
---
You are a general SQL interface to one database ... (The instructions the model reads: describe first, ensure the table, pass
the key when one is named.)
```

**The tools** (`functions.sql.make_tools`; `TOOL_NAMES`, and `WRITE_TOOLS` for the ones that change data):

| tool | input | returns |
|---|---|---|
| `sql_describe` | none | `[{"table", "columns": [{"name", "type", "required", "key"}], "rows"}]` |
| `sql_ensure_table` | `table`, `columns` (`name`, `type` text/integer/number, `required`), optional `key` (column names) | `{"table", "created", "added", "mismatches", "columns"}`: it looks in `sqlite_master` first and creates the table only if missing; for an existing one it adds missing columns and reports a different type or key, never changing or dropping anything. Without a key an `id` row number is added |
| `sql_select` | `table`, `where` (list of `{column, op, value}`, ANDed; ops `=`, `!=`, `<`, `<=`, `>`, `>=`, `contains`, `is_null`, `not_null`), `search`, `order_by`, `descending`, `limit` (20, at most 100), `columns` | `{"table", "total", "rows", "truncated"}` |
| `sql_export` | `table`, `format` (`csv` default, `json`), `where`, `search`, `order_by`, `descending`, `columns` | `{"table", "rows": count, "attached"}`: every matching row as a file on the result (at most 100,000 rows and 10 MB, else an error). Read only |
| `sql_insert` | `table`, `rows` (at most 100), optional `key`, `on_exists` (`skip` default, `update`, `error`) | `{"inserted", "skipped", "updated", "key", "results"}`; with a key (given, or the table's declared one) each row is looked up before it is added, and a row that exists is skipped, updated (only the given columns) or an error |
| `sql_update` | `table`, `values`, `where` (required) | `{"changed", "rows"}`; at most 100 rows change per call |

A call on a table that does not exist fails with "create it first with sql_ensure_table"; nothing is created on the way. A failed
call (bad name, wrong type, a duplicate key, too many rows) comes back to the model as an error result with the reason, and
nothing reaches the database before the input has passed the schema check. Every write is one transaction (`BEGIN IMMEDIATE`, so
the look-up and the insert cannot race); a batch that fails is rolled back whole.

**What keeps it safe** (`functions/sql.py`): names are checked against `NAME` and quoted; values are bound parameters and are
checked against the column type; the generic tool runner validates input against each tool's schema and times calls out (30 s);
there is no tool that takes SQL, deletes rows or drops or alters a table. Keep it that way when extending it. SQLite only (the
Python standard library).

**The database.** `database` is a plain file name (no folders) in the work area (`BOOTAGENTS_WORKS`, default `works/`); the built-in
role uses `testdb.db`. Each call opens its own connection, so several agents can share a file.

**Limiting it to tables.** An optional `table: a, b` field names the only tables the role may use: `make_tools(db, only=("a", "b"))` wraps every tool so a call on another table is an error, and `sql_describe` shows just those (the role may still create them with `sql_ensure_table`). Without it any table of the database is usable.

**To make one:** a skill file as above. To use another database, subclass `functions.sql.SqlInterface` (its methods: `exists`, `label`, `describe`,
`ensure_table`, `select`, `export`, `insert`, `update`), pass it to `make_tools`, and subclass `SQLAgent` overriding `sql_tools`.

### 4.5b Roles a skillset defines

A skillset file can hold roles of its own, each an **overlay** of a standard role (README "Roles in a skillset"). For an agent
author: an overlay becomes an ordinary `Skill` (`skills.overlay`: `based_on` names the standard role, `keep_tools` the tools it
keeps), resolved through the same `skills.get/load/names` as the catalog, so nothing else changes; what is new is *where they come
from*. A top-level agent reads them from the skillset file at intake (`skillset.embedded_defs`) and sets them for the task
(`skills.use_embedded`); a sub-agent process receives them on stdin (`Runnable.popen(embedded=skills.embedded_wire(role))`, flag
`--skills-stdin`, one JSON line after the credentials line) and adopts them in `Runnable.main` before `from_argv` builds its
agent, so the class and the credential names are chosen from the right skill. A child is handed only the definitions it can need.
The message metadata carries the names only (`embedded_names`); a message that carries a definition is refused.

A role can differ between tasks, so do not cache anything built from its skill on the agent instance (`WebAgent` builds the tools
of an overlay or an endpoint role per job).

### 4.6 Web agent (`kind: web`): read pages and search the web

An LLM agent (everything in 4.2: the conversation, `ask_user`, error results the model can recover from, but `max_steps = 10`)
whose tools read the web. It is **read-only**: no logins, no forms, no JavaScript, no cookies. The skill sets the limits:

```text
kind: web
runnable: bootagents.web_worker:WebWorker   # required: web roles run in their own executable (see below)
sites: docs.python.org, example.com         # domains it may read (subdomains included), or `*` for any public site
search: brave                               # optional: a search provider; adds web_search and the credential auth_token
endpoint: https://docs.python.org/3/        # optional: the API or site it calls; it then reads that exact host only
auth_header: X-API-Key                      # optional, with endpoint: the header the token goes in
max_requests: 10                            # 1 to 50; searches and page reads in one task (default 10)
```

| tool | arguments | returns |
|---|---|---|
| `web_fetch` | `url`, optional `start`, `max_chars` (default 6000, at most 20000) | `url` (after redirects), `status`, `title`, `text` (a piece), `length`, `next_start` (null at the end), `links` (first piece only) |
| `web_tables` | `url` | the page's tables, each a list of rows of cell text (at most 10 tables of 100 rows) |
| `web_search` | `query` (at most 600 characters), optional `count` (default 5, at most 10) | hits with `title`, `url`, `snippet` (Brave Search API; HTML in snippets is stripped) |

Every result carries a `warning` that the content is untrusted data from the internet. Guarantees that are in the code
(`functions/web.py`), not in the prompt: only http and https; no user name or password in an address; a host is refused
unless **every** address it resolves to is a public internet address, checked again at each of at most 5 redirects (agents here
listen on `127.0.0.1` with no password, so a fetch of `http://127.0.0.1:9000/...` would otherwise let a web page drive them;
DNS rebinding between the lookup and the connection is a known gap); the `sites` list on every request and redirect;
robots.txt obeyed (unreadable because of a server error: the site is not read); 10 s, 2 MB, one request per second per host;
`max_requests` per task. A `web_search` query leaves the machine, so the skill body must tell the model to keep private
information out of it.

**Site search (`search: site`).** The skill gets the tools `site_find_search` (optional `page`), `site_search` (`query`, optional
`page`, `form`) and `site_read` (`url`, optional `start`, `max_chars`) instead of the three above (`functions.web.make_site_tools`,
bound per task by `WebAgent.tools_for` to the first http(s) address in the task text, kept as `job.site_tools`). They read only
the site's own domain, find a `GET` search form (or the OpenSearch description) without running JavaScript, and never submit a
`POST` form. The optional credential `auth_token` (stored as `<role>_auth_token`) is declared (`skills.credentials_of`) only by a role whose `sites` list
names its site, and is sent as a bearer key only to the exact host the task names, over https (`Fetcher.get(auth=(host, header, value))`; not on
robots.txt, not to a redirect's other host). A role with `sites: *` never sends it.

**Endpoint.** With `endpoint`, the fetcher is `Fetcher((host,), exact=True)` (that host only, no subdomains) and `make_tools(...,
endpoint=, auth_header=)` sends the role's `auth_token`, when held, to that host over https. `web_fetch` and `web_tables` declare
the credential only then; a role without an endpoint never sends a token with a page read.

**Its own executable.** The web agent (and, later, a browser) lives in the `bootagents-web` build. A web skill must name
`runnable: bootagents.web_worker:WebWorker` (the parser checks it), and `WebWorker` is `Worker` with `kinds = ("web",)` and
`executable = "bootagents-web"`; see "Separate executables" in 3 for how that is started. The plain `Worker` refuses a web role.

**To make one:** a skill file as above and nothing else. To change the tools, subclass `WebAgent` and override `web_tools`,
or call `functions.web.make_tools(fetcher, search)` from your own code.

### 4.6b Connectors (`kind: api`, `kind: files`): one call to one outside system

`ConnectorAgent(PlainAgent)` (`functions.core.connector_agent`) has no model. Its `work()` parses the task with
`connectors.parse_call` (JSON `{"operation": str, "params": object}`; anything else fails the task and says which operations
there are), runs the call as a `tools.Tool` (so the role's `auth_token` is readable only inside it, with the tool timeout and
scrubbing) and returns the JSON result with a `warning` that it is untrusted data. A subclass gives `offered(skill)` and
`handle(skill, operation, params)`.

| Field | `api` (`APIAgent`, `functions.api`) | `files` (`FileStoreAgent`, `functions.stores`) |
|---|---|---|
| `endpoint` | the https base address | `@name` of a folder in `.env`, never a literal |
| operations | `operation.<name>: GET /path/{x}[; keep=..][; items=n][; text]` lines (at least one) | `operations:` any of `list, find, read` (default all) |
| other | `auth` (none, bearer, header, query, basic), `auth_name`, `auth_user`, `max_bytes` | `files` (names or paths with wildcards), `max_bytes`, `store: folder` |
| task params | those of the operation's template | `list(path?)`, `find(pattern, path?)`, `read(path?, start?, max_chars?)` |
| result | `{operation, status, data or text, note?, warning}`; an answer that is not text is attached and `attached` says name, type and size | `{operation, ...entries/files/text, next_start, warning}`; a file that is not text is attached the same way |

A role of a skillset sets the same things; `operations` there is an object `{name: line}` (only over a role that has a general
`GET /{path+}?*` operation) or a list of names to keep. A standard connector with no address is not offered to a planner and not
reported as blocked. A new store is a `FileStore` subclass (`list`, `find`, `read`) and a name in `stores.STORES`; a new kind of
connector is a `ConnectorAgent` subclass, its declaration under `properties.Connector`, and the usual entries of section 6.

### Properties, parameters and values (all types)

A role's properties are declared per type (below) and set at levels, the highest wins: a role of the skillset's own
(`overlays`), the skillset's `values` (shared by every role that has the property), the skill file, the class default, and
`.env`, which is what `@name` refers to in any of them. A secret property takes only `@name` (`functions.refs`, README
"Values and properties").

A skill may declare `param.<name>: <type>[; required][; default=x][; min=n][; max=n][; choices=a|b]; <what it is>`
(`functions.params`); the types include `secret`, which declares a credential slot. At intake `Agent.load_params` takes each
declared value from the task's skillset (`values`), else the default, and fails the task if a required one is missing or a
value does not fit its type. For the task, `self.param(job, name)` reads one in an agent class, `params.get(name)` in a handler
or tool, and `llm.system_prompt` adds them to the prompt. Each agent reads the files for its own role: values never travel in
a message, and nothing is handed to a sub-agent. A loop agent does not offer a role whose parameters are not satisfied.

`llm_model` and `llm_key` are properties of the model types (LLM, Loop, SQL, Web), by default `@llm_model` and `@llm_key`.
`llm.chat(role=)` uses them, so two roles of one stack can run on different models and keys.

### Guardrails (all types)

Guardrails are part of the classes (`functions.properties`: `fixed`, `guards`, `cannot`; `functions.guards` holds the values).
Four levels, each only tighter: the **class** (code, nothing turns it off), the **role** (`read_only`, `no_network`,
`max_seconds`, `max_tokens`, `max_steps`, `max_depth`, `max_children`, `max_agents` in its skill file, `asks_user: never`,
and what a kind already has: `sites`, `table`, `operations`, `files`, `max_requests`, `max_rounds`), the **skillset** and the
**task request**. An agent combines the role's with the request's at intake (`job.guards`) and enforces them:

| guardrail | classes | effect |
|---|---|---|
| `max_seconds` | all | stops before the next step once the time is over (a running call is not interrupted) |
| `deny_roles` | all | those roles refuse the task and are not offered to a planner |
| `read_only` | all | tools and functions marked `writes` are not offered and not run |
| `no_network` | all | web and api roles refuse; tools marked `network` (MCP, web) are not run |
| `max_tokens`, `max_steps`, `deny_tools`, `no_questions` | llm and below | the task stops, or the call is refused |
| `max_depth`, `max_children`, `max_agents` | loop, repeat | fewer sub-agents |
| `max_rounds` / `table` / `sites`, `max_requests` / `operations`, `files`, `max_bytes` | repeat / sql / web / connectors | narrower than the role |

A refused call comes back to the model as an error that names the guardrail and whether the role or the task set it. A function
says it changes data with `@tool(..., writes=True)` and that it uses the network with `network=True`: **mark new tools**.
A role that lists a tool its own `read_only` or `no_network` forbids is refused when it is saved. [PROPERTIES.md](PROPERTIES.md)
lists what each class has and why it cannot be concerned by the rest; a test keeps that complete.

### 4.7 Credentials (all types)

A secret must never reach a model, a task, a log or a result. Values live in `.env` only (git-ignored; template
`.env.example`), and are not put into the environment (only `BOOTAGENTS_*` and `A2A_*` are).

- A skill (`credentials: github_token`) or `@tool("name", ..., credentials=["github_token"])` **declares names**.
- Each declared name is a **slot**. It means the value of `.env` with the same name, unless a level says `@other`
  (`params.target`). Values are loaded, handed down and scrubbed under the `.env` name; the role's code reads the slot
  (`vault.use_aliases` holds the mapping for the task). An agent class that builds something from a credential builds it per
  task, never once per process.
- A top-level agent reads the names it needs from `.env` at each intake. A loop or repeat agent hands each child only the
  names that child's role declares, on the child's stdin (`--secrets-stdin`), never the command line or environment. A repeat
  role holds what its worker and checker roles declare, so it can pass them on.
- A tool reads a value with `vault.get("github_token")`, which works only inside a tool that declared it.
- Everything an agent sends out (log lines, question, result, failure, the report to the model) is scrubbed of every value
  it holds.
- Do not log, return or print a value, put one in a task, or ask for one with `ask_user`.

`credential_check` (role) and `handlers/credentials.py` are the diagnostic and the template.

**Properties.** What a role of each type may set is declared in `functions/properties.py`, a hierarchy that mirrors the agent
classes: each class there states what it `needs`, what it `accepts` (with defaults) and `one_of` groups, and inherits the rest.
A new agent type adds its class to it, points `declares` at it and regenerates [PROPERTIES.md](PROPERTIES.md); a property that is
not declared cannot be set in a skill file or a skillset, and `Agent.check_properties` refuses it at intake.

## 5. Special agents (lead, dummy, context)

These are not new types; they are three of the types with fixed ports.

| role | runnable | type | port | notes |
|---|---|---|---|---|
| `lead` | `bootagents.lead:Lead` | loop | 9300 | the root agent: `Worker` with default role `lead`. Splits a request and delegates; `spawnable: no`. |
| `dummy` | `bootagents.dummy:Dummy` | plain | 9400 | echoes its task; the template for a standalone plain agent. It is spawnable. |
| `context` | `bootagents.context:Context` | llm, `can_ask = False` | 9500 | writes the running summary of a task for the monitor page; `spawnable: no`. |

`bootagents.worker.Worker` is a factory, not an agent: its `from_argv` reads the role's `kind` and returns a `PlainAgent`,
`LLMAgent`, `LoopAgent`, `RepeatAgent`, `APIAgent`, `FileStoreAgent`, `SQLAgent` or `WebAgent` (the last two only in `SQLWorker` and `WebWorker`, which are `Worker` with a
narrower `kinds`). To fix a role and port, subclass `Worker` and set `default_role` and `default_port`
(`Lead` is five lines). To fix the class too, override `agent_class(kind)` (as `Context` does). Do not add agent logic to
`Worker`; put it in a class in `functions/core`.

## 6. Writing a new agent type

A new type is a subclass of `Agent` with a `work()` method, in its own module in `functions/core/`. This is the whole
contract:

```python
from functions.core.agent import Agent, Done, Pause

class MyAgent(Agent):
    async def work(self, job, up):
        # job.task: Task(id, text, role, depth, budget, parent_id, brief, service_id, skillset, request)
        # job.guards: what holds this task (check_deadline(job) before each step; job.guards.low("max_x", standard))
        # up: where status updates go; use `await self.say(up, "doing X")` to log a line to the caller
        ...
        return Done("the result")                        # finish
        # or: return Pause("a question for the human", ("self", None))   # wait for the answer
```

What you get for free from `Agent`: the A2A lifecycle (`execute` → `drive` → `work` → `finish`), the server, `/status`,
the registry entry, log lines, failure reporting (any exception becomes `FAILED`), credentials, the parent watch and
cleanup.

Rules for `work()`:
- It is called again after a `Pause`, once the human has answered; the answer arrives in `job.pending_answer`
  (when `Pause.who` is `("self", None)`). Keep what you need to resume in the `Job` (its fields persist between calls),
  because the process holds no other per-task state.
- It must not block the event loop (an agent that blocks cannot answer `/status` and the monitor shows it as down). Run
  blocking work in a thread (`asyncio.to_thread`).
- Return one `Done` or `Pause`. To fail, raise. Files that go with the result are in `job.attachments` (`results.attach`
  inside a tool puts them there; `results.add(job.attachments, [results.make(name, data)])` elsewhere); `finish` sends them.
- Every tool call a model makes must be answered with a tool result, or the next model call is rejected.
- An agent type that calls a model or runs a tool records it with `await self.note(job, up, event, ...)` (a no-op unless the
  task asked for debug or `BOOTAGENTS_TRACE` names a folder), as `LLMAgent` and `PlainAgent` do.
- A new type declares its guardrails in `functions.properties` (`guards`, or `cannot` with the reason), enforces them, and
  overrides `check_guards(job)` to refuse a task it cannot do under them.

Then wire it in: a subclass of `Worker` whose `agent_class` returns it for a `kind`, a `kind` value the skill parser
accepts (`skills.KINDS`), an entry in `functions.requirements.KINDS` saying what a skill of that kind must contain (the
required and optional fields, and what only that kind may have; `runtime_problems` adds what must exist where it runs, such as a
credential or a file, as an error or a warning), and a skill file. Add a test next to the existing ones in `tests/`.

## 7. Reusing this in another project

The agent code is a library, `src/functions/`, with no import from `src/bootagents/`. To start an agent project from it:

1. **Copy** `src/functions/` (all of it, because `llm` imports `functions.context`), `src/skills/` (the catalog loader,
   plus whichever `.md` roles you keep; `generalist` must stay, it is the fallback) and `src/handlers/` (your functions).
   Keep them as top-level packages: `functions` imports `skills` and, lazily, `handlers` by those names.
2. **Copy** the entry points you need from `src/bootagents/`: `worker.py` (the factory), plus `lead.py` /
   `dummy.py` as 10-line templates for a fixed role and port. `monitor`, `server`, `demo` and `send` are optional tools.
3. **Dependencies** (`pyproject.toml`): `a2a-sdk[http-server]>=1.0` (it must be 1.x), `anthropic`, `httpx`, `uvicorn`,
   `starlette`, Python 3.10+. `pip install -e .` again whenever you add or move a package.
4. **Settings**: one `.env`. `LLM_KEY`, `LLM_MODEL` and every credential are values that roles refer to as `@name`; the
   `BOOTAGENTS_*` and `A2A_*` lines are loaded into the environment by `functions.env` (real environment variables win).
5. **Then**: write handlers, write skill files, run `python -m skills --write SKILLS.md`, start an agent with
   `python -m <your module> <role> <port>`, and send it a task with `functions.serve.send_task`.

Calling an agent from a project that does **not** use this code needs nothing but an A2A client: section 2 is the whole
contract, so any A2A 1.x client can send tasks and answer questions.

Things to know when starting out:
- Run runnables with `-m` (`python -m pkg.mod`), never as plain scripts; `Runnable.popen` depends on that.
- Local ports are slow to fail on Windows (about 2 seconds a connect), so wait for an agent with `wait_for_card`, which
  also checks the process is still alive, not with a bare retry loop.
- Agents bind `127.0.0.1` only and have no authentication. Do not expose them on a network as they are.
