# Task request, debug logging, asking the caller and guardrails: plan

Status: **built** (every step below). The behaviour is described in README.md and AGENT_INTERFACES.md; this file
stays as the design it was built from.

## Goal

1. **Task request**: a set of parameters given with a task, which every agent started because of that task receives
   unchanged, however deep.
2. **Debug logging**, the first of those parameters: for every agent, what goes in, each step in between with what it got
   and what it produced, and what comes out.
3. **Asking the caller**: a sub-agent can ask its parent agent a follow-up question, and the parent answers with more
   information or says it has nothing.
4. **Guardrails**: limits built into the core of the agent classes and the roles, which a task can only tighten.

## 1. Task request

### Rules

- **A fixed, declared list** in `functions/request.py`: name, type, default, help text: `debug` (true/false, default
  false) and `guardrails` (section 4). A new parameter is one new entry, read by the code that needs it.
- **Set once, by whoever sends the task** (the monitor, `bootagents-send`, `send_task`). Agents pass it down and cannot
  change it. A model cannot set it; it is only told which guardrails apply, so that it plans within them.
- **It may narrow what is allowed, never widen it or point a role elsewhere.** Role parameters, values and credentials
  never go in it (they are configuration, and stay out of messages).
- **A request that does not parse fails the task** (unknown name, wrong type). Running it without what was asked for
  could be wrong for a later parameter that restricts.

### How it travels

- Message metadata key `request`: `{"debug": true}`. Nothing is added when everything is default.
- `send_task(..., request=)` stamps the first task; `LoopAgent.run_child` stamps every sub-agent task with the same
  request (this covers repeat agents' workers and checkers). Answers to questions need nothing: the job holds it.
- `Task.request` holds it, and a context variable gives it to code that has no `Task` (`request.current()`), set for a new
  task and again when a paused one is resumed.
- The context summary the monitor asks for after each step is not part of the request.

### Guardrails in the request

`{"guardrails": {"read_only": true, "max_requests": 3}}` tightens, for one task, the guardrails the agents already have
(section 4). It is one of the levels there, not where they come from.

## 2. Debug logging

### What is recorded

It extends `functions/trace.py`, which already records tasks, model answers, tool calls, results and failures when
`BOOTAGENTS_TRACE` names a folder. That setting keeps working.

| Record | Gets | Produces | Today |
|---|---|---|---|
| Agent task | task text, caller, brief, role parameters, skillset name, credential **names** | result or failure, files (name, type, size), tokens | task text, caller, result, failure |
| Model call | system prompt, offered tools, messages | text, tool calls, tokens, seconds | the output side only |
| Tool, MCP, connector, handler | arguments | result or error | yes |
| Sub-agent round | the spawn call, or the repeat agent's round | each result, the checker's verdict | the spawn call; no rounds |
| Question or approval | the question | the answer | no |

- A sub-agent writes its own task and result, so the tree is built from the caller's task id.
- **The model's input is recorded as what is new** since the previous call: the system prompt and tools when they change,
  and the added messages. A record says when old tool results were replaced by stubs (`history.shrink`). Writing the whole
  history on every step would grow with the square of the steps.
- `llm.Turn` gets the system prompt (also built for the offline stand-in, which does not send it).
- Values are whole, never cut. Held credentials are replaced (`vault.scrub`), as today.

### How it travels back

The same way as the log lines: status updates to the caller, passed on by each agent above until they reach whoever sent
the task. An agent asked to debug writes no file of its own.

- One record is one status update: the record as JSON text, marked with the metadata key `debug`. It names its role, task
  id and caller's task id, which is what builds the tree.
- **The mark keeps records apart from log lines.** A parent forwards a record unchanged and does not add it to its log.
  `serve.consume` gives records to their own callback (`on_debug`), never to `on_status` or the status text. So they stay
  out of the agent's log, the card's log lines and the context summary, and have their own place in the session.
- They arrive as the steps happen, also while a sub-agent is still running. What a failing agent sent before it failed is
  passed on before the parent fails.
- The A2A server keeps earlier status messages in the task's history. `serve.TaskStore` must drop the marked ones, or a
  long-running agent would hold every record in memory.
- `BOOTAGENTS_TRACE` still writes local files as today (the eval rig uses it).

### Stored in the session document

This is the main store: what comes back is kept with the task it belongs to. Log lines, questions and answers are in the
session already; debug records join them.

- A new step type, `{"type": "debug", "task_id", "role", "records": [...]}`, added by `Session.start` for a task sent with
  debug. `Session.read` accepts it.
- Records are kept whole. The 300-line limit of the log does not apply to them.
- `markdown()` gets a `Debug` section per task, so both downloads hold them, also for a saved session.
- **Saving:** the session file is rewritten whole after each change. That is too slow for many large records, so records
  are written at most once a second, and always at a question and at the result.
- **Size:** a session over 20 MB (`MAX_FILE`) cannot be opened, and debug runs can pass that. Raise it to 100 MB. A record
  that would pass the limit is not stored, and the task's log says so.
- The context summary and the brief for later tasks never include them.
- Only the top-level caller stores. `bootagents-send --debug` has no session, so it writes a file and prints its path.

### Reading it

- Monitor: a **Debug** checkbox on the send form (off by default, remembered like the other send options) and
  `POST /api/tasks` `{"debug": bool}`.
- The task's card gets a "debug" link to a `/debug?id=` page showing agents and their sub-agents as a tree with each step
  to expand, filled while the task runs. It reads the session, also a saved one. Route behind `local_only`.
- `GET /api/session`, which the page asks for again and again, leaves the records out and only counts them.

## 3. Asking the caller

Today a sub-agent's only question is `ask_user`: every parent passes it up, unchanged, until it reaches the human. That
stays. New is a question that stops at the parent agent.

### The sub-agent

- A tool `ask_caller(question)`, offered to sub-agents that have a model. The top agent does not get it (its caller is the
  human). At most 3 questions per task.
- The prompt says: ask the caller for what the caller may know, `ask_user` for what only the human knows.
- The answer comes back as the tool's result. "Nothing" comes back as "the caller has nothing to add": the agent goes on
  with what it has, asks the user if its role does that, or says in its result what is missing.

### On the wire

The same pause as `ask_user` (input required), marked with the metadata key `ask: "caller"`. `serve.consume` returns the
mark, and a parent does not pass a marked question up. An unmarked one goes to the human as today.

### The parent

- A loop agent stops waiting and gives the question to its model **as the result of the spawn call**: who asks, what, and
  who is still working. The round stays open.
- The model answers with a new tool, `answer_subagent(role, answer)`; without an answer it means "nothing". The result of
  that call is the round's results, or the next question.
- So the parent answers with its whole history, and may first use its own tools, ask the user, or ask its own caller. A
  question goes further up only when a parent chooses to.
- It cannot start new sub-agents while a question is open. If it tries to finish with one open, it is told once; after that
  the sub-agent gets "nothing" and the round is collected.
- A repeat agent has no model: it passes the question to its own caller, and answers "nothing" when that is the human.

### Seen and counted

- Each question and answer is a log line, so it is on the task card and in the session; debug records hold them whole.
- No new agents are started, so budgets do not change. Each question costs model calls in both agents, counted in the
  tokens and against `max_steps`. The answers are never shrunk from the history (`history.EXEMPT`).

## 4. Guardrails

**Built into the core of the agent classes and the roles**: in force for every task, also one that asks for nothing. Code
enforces them, never a prompt alone.

### Four levels, each only tighter

| Level | Where | Can it be turned off by a level below? |
|---|---|---|
| 1. Class | fixed in the agent class | no, by nothing |
| 2. Role | its skill file (`read_only: yes`, `max_tokens: 50000`) | no |
| 3. Skillset | narrows its roles | no |
| 4. Task | the task request | |

The tightest wins. Nothing loosens a guardrail: not a level below, not a model, not a sub-agent.

### By class

A class has everything of the class above it.

| Class | Always on (level 1) | A role, skillset or task may tighten |
|---|---|---|
| Agent | only a catalog role the skillset allows; credentials removed from all it sends | `max_seconds` |
| Plain | input checked against the schema; calls time out | `read_only` |
| Connector | address and key from configuration only | `max_bytes` |
| API | GET only, no redirects, public addresses | `operations`, `no_network` |
| FileStore | reads only, inside its folder, never key-like files | `operations`, `files` |
| LLM | only registered tools; step limit; at most 2 questions to you; an MCP write needs your yes; a cut answer fails | `max_tokens`, `max_steps`, `no_questions`, `deny_tools`, `read_only`, `no_network` |
| Loop | depth 2, 4 children, 12 agents | `max_depth`, `max_children`, `max_agents` |
| Repeat | at most 10 rounds | `max_rounds` |
| SQL | no delete, drop or raw SQL; values bound; each write one transaction | `read_only`, `table` |
| Web | public addresses only; robots.txt; size, time and rate limits | `sites`, `max_requests`, `no_network` |

### In the code

- Each class in `functions/core` enforces its own and calls the one above. Their names, and what a level may set, are
  declared in the hierarchy of `functions/properties.py`, so the main build reads them without the sql and web classes.
- Most level 1 limits exist today but are spread over the code. Declaring them with the class lets the Workers and Roles
  pages show what holds each agent.
- **A role cannot be written against its guardrails**: `skills.parse` refuses, for example, a `read_only` role that lists a
  tool that writes. A tool says that it writes with a `writes` mark (`sql.WRITE_TOOLS`, `note_add`, `note_update`, MCP
  `write`).
- **A gap to close:** a role's `asks_user` "never" is only information today, and `ask_user` is offered anyway. By
  construction, such a role is not given the tool.
- **No silent gap:** a test lists every agent type against every guardrail, and each must either enforce it or say why it
  cannot do what is guarded.
- `sites`, `table`, `files` and `operations` give what is in every level's list.
- A stopped or refused action says which guardrail and level did it, in the log.
- `max_tokens` is counted per agent (its own calls and the finished sub-agents'), so agents running at the same time can
  together pass it. `max_seconds` does not interrupt a call that is running, and waiting for your answer counts.
- `no_questions` does not stop a sub-agent asking its parent (section 3).
- Levels 1 to 3 hold also for a task sent by another program on this computer, which can leave level 4 out.
- The send form has level 4 folded away under "Guardrails", `bootagents-send` has options for it, and the session keeps
  what was used with the task's input.
- Later: `approve_writes` (every change asks you first; today only MCP tools do) and `check_results` (a checker role reads
  each result against a rule you wrote).

## Risks

- A sub-agent that reads web pages could be led by a page to ask its caller for data and then send it out in a web
  address. A web role gets `ask_caller` only when its `sites` list limits where it can read (not `*`).
- The records hold prompts, task data and tool results, and each passes through every agent above the one that made it.
  Off by default; `works/` is git-ignored. A downloaded session holds them too.
- Model input makes large messages. They are not cut.

## Steps

- [x] 1. Task request: `functions/request.py`, metadata, `Task.request`, `send_task`, sub-agents, tests.
- [x] 1b. Guardrails in the core (levels 1 to 3): declared per class, the `writes` mark, the role properties, the
  `asks_user` gap, the test of every type against every guardrail. It needs none of the other steps.
- [x] 1c. Guardrails in the task request (level 4), the deadline from sending, the send form, and that a sub-agent cannot
  get past them.
- [x] 2. Debug records: sent up as status updates and passed on, kept out of the log and the task history, the missing
  records (model input, task details, questions, rounds), tests including that no credential value is sent.
- [x] 3. Session and monitor: the debug step, delayed saving, the size limit, checkbox, route, debug page.
- [x] 4. Asking the caller: `ask_caller`, the mark on the wire, `answer_subagent`, the repeat agent, the offline stand-in,
  tests. It needs none of the steps above.
- [x] 5. Console option, `AGENT_INTERFACES.md`, the Interfaces page's metadata keys, README, CLAUDE.md.
