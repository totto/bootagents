# bootagents

**A team of AI agents, where every agent is its own process.** You give one task to a lead agent. It splits the task up,
starts the specialists it needs, waits for them and returns one answer. You watch every step, answer the questions the
agents ask, and see what it cost in tokens.

Built in Python on the [A2A (Agent2Agent) protocol](https://a2a-protocol.org), with Claude as the model. It runs without
an API key too: an offline stand-in gives canned replies, so you can try the whole system for free.

> This is a demo and learning project. The agents listen on `127.0.0.1` only, and every call to an agent (except its public
> agent card) must carry a token: a random value in the file `.token` in the registry folder (`A2A_REGISTRY`, or `bootagents-registry`
> in the temp folder), readable by you only. The agents, `bootagents-send` and the monitor read it themselves; a web page cannot.
> It keeps other local users and web pages out, not other processes of your own user. Run it on your own machine and do not
> expose its ports to a network (that needs TLS and a per-peer credential; see `functions/auth.py`). To open an agent's
> `/dashboard` page in a browser, add the token: `/dashboard#<token>`.

**Contents:** [The agentic idea](#the-agentic-idea) · [How the system works](#how-the-system-works) ·
[Quick start](#quick-start) · [Check that it works](#check-that-it-works) · [Reference](#reference)

## The agentic idea

A chat model answers once. An **agent** works in a loop: it decides what to do next, does it with a tool, looks at what
came back and decides again, until the task is done.

```mermaid
flowchart LR
    task(["Task"]) --> think["Model decides<br/>the next step"]
    think -->|"tool call"| act["Code checks it<br/>and runs it"]
    act -->|"result"| think
    think -->|"needs information"| ask["Ask the human"]
    ask -->|"answer"| think
    think -->|"done"| result(["Result"])
```

bootagents makes one more tool available to some agents: **start other agents**. A loop agent can hand independent parts
of its task to sub-agents, each with its own role, instructions and tools, and then combine what they report. The same
loop then works at every level of the tree.

The ideas the system is built on:

| Idea | What it means here |
|---|---|
| **One lifecycle for every agent** | Lead or sub-agent, with a model or without: take a task, work and log, maybe start sub-agents, return one result. So agents compose. |
| **One process per agent** | An agent has its own memory, instructions, tools and credentials. The agents talk only through A2A messages, and one can be run and tested on its own. |
| **Roles are text files** | A role is a Markdown file in `src/skills/`: what it is for, when to use it, what it may use. Adding a role needs no new agent code. |
| **The model proposes, the code decides** | A model can only pick roles from the catalog and tools that are registered, with inputs checked against a schema. It never runs code or writes SQL. |
| **A model only where judgement is needed** | Counting words, reading a database row over an API or checking JSON is done by plain code: cheaper, faster, the same answer every time. |
| **Bounded autonomy** | At most 4 sub-agents per agent, 2 levels below the lead, 12 sub-agents per request, and a cap on the model turns of each. |
| **Text for agents, files for people** | What an agent must work on is in the answer's text. A file meant for you is attached and passed up untouched; no model reads it. |
| **Human in the loop** | Any agent that is missing essential information asks. The question travels up to you and your answer travels back down. |
| **Least privilege** | A *skillset* narrows which roles and tools a session may use. Secrets are never sent to a model. Text from the web or an API is treated as untrusted data. |
| **Observable** | Logs flow up the tree, every answer carries its token count, sessions are saved, and an eval rig measures how well each role does its job. |

## How the system works

### The overall picture

The five boxes under the lead are sub-agents: started only when needed, one process each. Logs, questions and results
travel back up the same way the tasks went down.

```mermaid
flowchart TB
    you(["You"]) --> front["<b>Web page</b> http://127.0.0.1:9000<br/>or <b>console</b> bootagents-demo / -send"]
    front -->|"task"| lead["<b>lead</b><br/>plans, delegates, combines"]

    lead --> llm["<b>llm</b><br/>researcher, writer,<br/>critic, coder"]
    lead --> loop["<b>loop / repeat</b><br/>generalist, refine"]
    lead --> plain["<b>plain</b><br/>word_counter,<br/>note_keeper"]
    lead --> data["<b>sql / web</b><br/>database,<br/>web pages"]
    lead --> conn["<b>api / files</b><br/>read-only<br/>connectors"]

    catalog[("Skill catalog<br/>one .md per role")] -.->|"who can do what"| lead
    env[(".env<br/>keys and values")] -.->|"credentials"| lead
    lead <-.-> model{{"Claude API<br/>or offline stand-in"}}
    front -.-> context["context agent<br/>summarizes each task"]
    front -.-> works[("works/<br/>sessions, skillsets")]
```

Every running agent also writes itself into a small **registry** in the temp folder. That is how the web page lists the
agents and how `bootagents-send lead "..."` finds the lead: no ports are wired together by hand.

### One request, step by step

Which code handles each hop is in [The path of a sent task](#the-path-of-a-sent-task).

```mermaid
sequenceDiagram
    actor You
    participant Page as Web page
    participant Lead as lead
    participant R as researcher
    participant C as critic

    You->>Page: "Compare SQLite and Postgres, pick one"
    Page->>Lead: task
    Lead->>Lead: plan: which roles, which sub-tasks?
    par each in its own process
        Lead->>R: find the facts
    and
        Lead->>C: list the risks
    end
    R-->>Page: log lines (via the lead)
    C->>Lead: question: "Any constraints?"
    Lead->>Page: question
    Page->>You: question
    You->>Page: "It must be free"
    Page->>Lead: answer
    Lead->>C: answer
    R->>Lead: result
    C->>Lead: result
    Lead->>Lead: combine the reports
    Lead->>Page: one answer (+ any files) + tokens used
    Page->>You: result
```

### What comes back

Every agent returns **a text**, and it may add **files**. The two travel differently:

```mermaid
flowchart LR
    writer["sub-agent<br/>writes a summary"] -->|"text"| lead["<b>lead</b><br/>reads the texts,<br/>writes one answer"]
    data["sub-agent<br/>exports the orders"] -->|"text: how many rows"| lead
    data -.->|"file: orders.csv"| lead
    lead -->|"text"| you(["You"])
    lead -.->|"file: orders.csv, unchanged"| you
```

| | Text (solid arrows) | Attachments (dotted arrows) |
|---|---|---|
| **For** | the next agent to work on, and you | you only |
| **A model sees** | all of it: a result text is not cut | only the name, type and size, never the content |
| **On the way up** | each parent reads it and writes its own answer | passed on unchanged, added to the parent's result |
| **Type** | `text/plain`, or `application/json` | any file: CSV, Markdown, PDF, image, zip, ... |
| **You get it** | on the page and on stdout | as download links on the page, or with `bootagents-send -o <folder>` |

So a large table or a PDF reaches you whole without filling any model's context. A role can also promise JSON
(`returns: json`), which is then checked. Limits, safety and the few exceptions are in
[What an agent returns](#what-an-agent-returns).

### The life of an agent

```mermaid
stateDiagram-v2
    [*] --> Intake: task arrives
    Intake --> Running: role allowed and ready
    Intake --> Failed: refused
    Running --> WaitingForHuman: asks a question
    WaitingForHuman --> Running: answer
    Running --> WaitingForSubAgents: starts sub-agents
    WaitingForSubAgents --> Running: all results are in
    WaitingForSubAgents --> Failed: a sub-agent fails
    Running --> Completed: one result
    Running --> Failed
    Completed --> [*]
    Failed --> [*]
```

### The kinds of agent

All agents share one base class. A kind differs only in *how it does the work*.

```mermaid
flowchart TD
    agent["<b>Agent</b><br/>the A2A lifecycle"]
    agent --> plain["<b>PlainAgent</b><br/>runs a Python function"]
    agent --> llm["<b>LLMAgent</b><br/>model + tools"]
    plain --> connector["<b>ConnectorAgent</b><br/>one outside system"]
    connector --> api["<b>APIAgent</b><br/>one HTTP API"]
    connector --> files["<b>FileStoreAgent</b><br/>one folder"]
    llm --> loop["<b>LoopAgent</b><br/>can start sub-agents"]
    llm --> sql["<b>SQLAgent</b><br/>typed database tools"]
    llm --> webagent["<b>WebAgent</b><br/>reads web pages"]
    loop --> repeat["<b>RepeatAgent</b><br/>worker + checker until done"]
```

### What keeps it in bounds

The rules are enforced in code, not only written in a prompt.

```mermaid
flowchart LR
    cat["<b>Catalog</b><br/>the roles and tools<br/>that exist"] --> set["<b>Skillset</b><br/>the ones this session<br/>may use"]
    set --> intake["<b>Agent intake</b><br/>each agent checks<br/>the rules again"]
    intake --> toolcall["<b>Tool call</b><br/>allowed, schema-valid,<br/>within limits"]
    toolcall --> scrub["<b>Output</b><br/>secrets replaced,<br/>outside text flagged"]
```

Four more things hold for every task, described under Reference: **guardrails** built into the agent classes, the **task
request** that carries what you ask of all agents of one task, **debug records** of what every agent was given, did and
answered, and a sub-agent's way to **ask the agent that started it**.

## Quick start

You need **Python 3.10 or newer** (3.11 for the eval rig) and git. The commands are for PowerShell on Windows; on Linux or
macOS activate the environment with `source .venv/bin/activate` instead.

### 1. Install

```powershell
git clone https://github.com/AukeConsult/bootagents.git
```

```powershell
cd bootagents
```

```powershell
python -m venv .venv
```

```powershell
.venv\Scripts\Activate.ps1
```

```powershell
pip install -e ".[dev]"
```

### 2. Run the demo (no API key needed)

```powershell
bootagents-demo "Review the notes and then record one [delegate: note_keeper -> call the dentist | word_counter -> One two three. Four five!]"
```

It starts the page and the lead, sends the request, prints the log and the answer, and stops them again. The indentation
shows the agent tree (shortened here):

```
mode: OFFLINE stand-in
[lead] spawning 2 sub-agent(s): worker1, worker2
  [worker1] finished
  [worker2] spawning 2 sub-agent(s): note_keeper, word_counter
    [note_keeper] running handlers.notes:note_add
    [word_counter] running handlers.text:word_stats
  [worker2] finished
[lead] finished

=== FINAL ANSWER ===
...
## word_counter
{"words": 5, "sentences": 2, "longest_word": "three"}
```

Offline, the replies of model agents are canned and the `[delegate: ...]` marker stands in for the planning. The plain
agents (here the note and the word count) do their real work.

### 3. Start the web page

```powershell
bootagents-server
```

Open http://127.0.0.1:9000, write a task and press **Send**. The agent tree, the live log, the questions and the result
are all on the page. Ctrl+C stops everything.

### 4. Get a file back

With the server still running, start a `writer` agent in a second terminal (activate `.venv` there too):

```powershell
bootagents-worker writer 9450
```

In a third terminal, send it a task that attaches a file, and save the file in the folder `out`:

```powershell
'[use: attach_file {"name": "cities.csv", "content": "city\nOslo\nBergen"}]' | bootagents-send 9450 -o out
```

The text of the result is printed, and `out\cities.csv` holds the file. The `[use: ...]` marker makes the offline stand-in
call a tool; with a real model you just ask, for example "list five Norwegian cities as a CSV file".

### 5. Use a real model

```powershell
Copy-Item .env.example .env
```

Put your Anthropic key on the `LLM_KEY=` line of `.env`, then restart the server. The banner on the page turns from
yellow **OFFLINE stand-in** to green **LIVE Claude**. `.env` is git-ignored. A live run costs tokens.

## Check that it works

Run these in a second terminal (activate `.venv` there too) while `bootagents-server` is running.

**Are the agents up and ready?**

```powershell
(Invoke-RestMethod http://127.0.0.1:9000/api/agents) | Format-Table name, port, kind, live, ready
```

You should see `lead` and `context` with `ready` = `True`. `live` says whether they use the real model.

**Does a task go through the whole chain?**

```powershell
bootagents-send lead "say hello and count to three"
```

Offline this prints the combined reports of two sub-agents and a token line. The exit code is 0 for a completed task, 1
for a failed one and 2 when no agent answers.

**Does the code work?** The tests run offline, start real processes and take several minutes.

```powershell
pytest
```

**Does the AI do each job well?** The eval rig runs each role against example inputs. Listing the cases runs nothing; a
real run needs a key and costs tokens ([evals/README.md](evals/README.md)).

```powershell
python -m evals --list
```

**If something is off:**

| Symptom | Look at |
|---|---|
| The banner says OFFLINE although you set a key | `LLM_KEY` in `.env`; restart the server after editing it |
| The page is not on port 9000 | The port was busy: use the address printed at start-up (and in the check above) |
| An agent shows *not ready* | The reason is on the **Agents** page, usually a missing value: add it on the **Setup** page |
| `bootagents-send` exits with 2 | No such agent is running: start the server first |

## Reference

The rest of this page is the detail. Other documents: [SKILLS.md](SKILLS.md) (every role),
[PROPERTIES.md](PROPERTIES.md) (every setting a role can have), [AGENT_INTERFACES.md](AGENT_INTERFACES.md) (the protocol
between agents), [EVALUATION.md](EVALUATION.md) (how the roles are evaluated).

## The agent lifecycle

Each agent (`functions.core.agent.Agent`) works the same way, whether it is the lead or a sub-agent:

1. **Intake.** Its caller (another agent, or the human through the demo) hands it a task: the A2A task id, the
   instruction text, and, for a sub-agent, the caller's own task id in the message metadata. Its role's skill supplies
   its standing instructions.
2. **Run.** It works on the task, sending log lines back to its caller as status updates. How it works depends on its
   type (below). It may ask the human a question: the task pauses with `INPUT_REQUIRED` and resumes with the answer.
3. **Spawn.** A loop agent whose task has independent parts gives them to sub-agents (processes lent by the lead, roles
   chosen from the skill catalog; for each role the runnable that role's skill names is started), forwards their log lines and questions
   upward, and waits for all their results.
4. **Finish.** It sends one result back to its caller (a text, and possibly files: see "What an agent returns"). The
   sub-agent processes it used are kept for later tasks (see [Concurrency](#concurrency)).

Log lines are forwarded verbatim up the tree, indented by depth, so the root sees the whole run, for example
`    [generalist] finished` under `  [worker2] spawning 2 sub-agent(s)`. A sub-agent's question for the human travels up
through every parent, and the answer travels back down (one for its parent stays there: see
[Asking the agent above](#asking-the-agent-above)). If a sub-agent fails, its parent fails too, and the
failure reaches the caller as a `FAILED` task.

**Limits** (in `functions/task.py`): at most 4 sub-agents per agent, a depth of 2 below the root, and 12 sub-agents
for the whole request (each agent hands a share of its budget only to children that can start agents themselves, a loop agent
or a repeat agent; a web, sql, llm or plain sub-agent takes one agent and nothing more, so the rest is left for a later round). A sub-agent whose lead stops
answering exits on its own. These process basics (context, logging, child processes, the parent watch) belong to
`Runnable`, so any runnable has them; `Agent` adds only the A2A parts (tasks, status updates, questions, results).

## Concurrency

Several things happen at the same time, and this section says which, and what waits for what.

| situation | what happens |
|---|---|
| Two tasks sent to one agent | they run side by side |
| A second request **for a task that is still running** (the same task id) | it waits for the preceding one, then runs |
| Several sub-agents of one round | they run side by side |
| Two tasks that need the same sub-agent | one process serves both, at the same time |

### Tasks run side by side

An agent is one process with one `asyncio` event loop. Each task is a coroutine of its own with its own state: the
conversation, the tool calls still to run, the sub-agents, the credentials, parameters, rules and token count. While one
task waits for a model, a tool or a human, the others go on. There is no thread per task and no queue between tasks. (Tool
functions do run in threads, so that a slow one does not stop the loop.)

There is no limit on how many tasks run at once. Each may start its own sub-agents up to its budget, and each makes its own
model calls.

### One task, one request at a time

A message that names a running task is either an **answer** or a **request**:

- An answer names the question it answers (message metadata `answers` = the `question` id that came on the question). It goes
  straight to the agent.
- Anything else is a new request. It waits in line, in the order of arrival, until the preceding request has its result.

```mermaid
sequenceDiagram
    participant A as Caller 1
    participant B as Caller 2
    participant X as Agent
    A->>X: request (new task)
    B->>X: request for the same task
    Note over B,X: waits in line
    X->>A: question (question id q1)
    A->>X: answer (answers q1)
    X->>A: result of request 1, the task stays open
    X->>B: result of request 2, the task is completed
```

- Each caller gets only its own request's log lines, result and token count.
- A model agent takes the next request as the next turn of the same conversation. Other agents run it as new input.
- A later request is held by the task's skillset and guardrails **and** its own, so it can only be tighter.
- The task is completed when nothing waits. After that it takes no more requests: send a new task.
- If the preceding request fails or is cancelled, the waiting ones are refused and never run.
- Nothing waits for ever: at most 10 requests wait for one task, and one that has waited `BOOTAGENTS_QUEUE_SECONDS`
  (default 600) is refused. A refusal is an error that says why.

From Python: `send_task(url, "and make it shorter", task=task_id)`, with the id from `on_task=`. The web page always sends
new tasks. An A2A client that is not this program's must send the `answers` metadata when it answers a question, or its
message is taken as the next request and waits.

### One lead keeps the sub-agent processes

Starting a process takes seconds (more with a real model, whose library has to load). The agent at the top of the tree,
normally the lead, is the **organizer** (`functions.core.organizer`): it alone starts, lends and stops sub-agent
processes, and every agent below it borrows from it. It keeps the book in memory; there is no process file to get stuck.

```mermaid
sequenceDiagram
    participant L as Lead (organizer)
    participant P as Parent agent
    participant S as Sub-agent process
    P->>L: lend me a "researcher"
    alt none for this parameter set
        L->>S: start
    end
    L->>P: address and lease
    P->>S: the sub-task, with the lead's hook
    S->>L: status: accepted, running, waiting
    S->>P: log lines and result
    S->>L: status: finished
    P->>L: release the lease
```

- A process is used again only for the same **parameter set**: the role and its definition, the skillset's own roles it
  needs, the skillset's values, the parameters, the model and the credential values. Change any of them and another process
  is started. (The task text, the skillset's allow and deny lists, guardrails, depth and budget travel with each task.)
- So two different parents share one process, and a parent that ends does not take its sub-agents with it.
- A process with no lease and no running task for `BOOTAGENTS_IDLE_SECONDS` (default 300; 0 = at once) is stopped. A
  sub-agent that waits for an answer is not idle. The lead keeps at most 12 unused processes.
- **Cancelling cascades to tasks, never to processes.** When a task is cancelled, fails or ends, every task below it is
  stopped. A tool that is already running in its thread still finishes, including a write, unless it asks
  `tools.cancelled()`.
- A sub-agent that stops reporting for `BOOTAGENTS_LOST_SECONDS` (default 15) and does not answer is killed; whoever
  waits for it gets an error. When the lead ends, every sub-agent ends.

**The hook.** Every message from an agent to a sub-agent carries `organizer`: the lead's port and a ticket for that one
request. The sub-agent reports each task straight to the lead, at every change and every few seconds: state, what it is
doing, step and tokens. Never task text, results or values. `GET http://127.0.0.1:<lead>/organizer/tasks` shows the whole
tree as it runs.

Messages between agents have no login, so only a port travels (always this computer), a sub-agent takes tasks only with
the hook of the lead that started it, and a top agent takes none. A ticket is worth nothing once its request has ended.
An unused sub-agent holds its credentials until it is stopped; a shorter idle time shortens that.

The log says `started sub-agent researcher (pid 4321)` or `reusing sub-agent …`; the lead prints a stop with its
reason. `python -m evals.pool_live` tests all of this with real processes (see [Test](#test)).

## What an agent returns

A result is **always a text**, with its media type (`text/plain` or `application/json`), and **possibly attachments**: files
and other binary objects that nobody works on any further. The rule is simple:

- What another agent has to work on goes in the **text**.
- What only the human needs is an **attachment**. A model never sees an attachment's content, only its name, type and size.

Each agent adds its sub-agents' attachments to its own result, so they arrive with the result of the task (a repeat agent
keeps only those of the attempt it returns; a failed task returns none).

| who | how it attaches |
|---|---|
| LLM, loop, SQL and web agents | the tool `attach_file` (text files: CSV, Markdown, JSON, HTML, a script, ...). A skillset can refuse it (`deny_tools`) |
| SQL agents | `sql_export`: every matching row as CSV or JSON |
| `api_reader` | an answer that is not text (a PDF, an image, a zip) |
| `file_reader` | a file that is not text (the role's `files` must name it, for example `*.pdf`) |
| your handlers and tools | `results.attach(name, data)` (`functions.results`; `handlers/files.py` is the example) |

**Where they go.** On the wire each is a `raw` part of the A2A result artifact (the library does the base64 for transport;
the code handles plain bytes). The page saves them as ordinary files in the session's folder, `works/sessions/<name>.files/`,
and the result step lists each one's name, type, size and SHA-256 (no content in the session's JSON). Under the result they
are download links. `bootagents-send -o <folder>` saves them without overwriting anything.

**Limits.** 10 MB for one attachment, 20 attachments and 25 MB for a task (`functions/results.py`); a connector also stops at
its role's `max_bytes` (2 MB). Going over is an error, never a shortened file. An agent keeps the files of its last 3 such
tasks in memory.

**Safety.** The page only ever offers an attachment as a download (it is never shown on the page's own address). A credential
the agent holds is removed from a text file, and a binary file that contains one is refused; one packed inside a zip, PDF or
office file cannot be seen. An exported CSV holds the database's values as they are: a spreadsheet program may read a value
that starts with `=` as a formula, so treat data that came from outside accordingly.

**No result text is cut.** A sub-agent's whole text goes to its caller, however long. A loop agent can put it into its own
answer unchanged by writing `{{result:researcher}}` (the name of the block), which also saves it from retyping it. A model
answer is at most 16,000 tokens; one that hits the limit **fails the task** and says so, instead of being passed on half done.
(Two things are still shortened, and marked where they are: an API's answer (a text over 20,000 characters, or a list longer
than the operation's `items`), and the earlier results that go along with a new task of a session.)

**Compressed, not cut: `max_result_tokens`.** A loop agent is told that its sub-agents' results are its input, not its
answer: it merges them into what the task asks for. A role that calls a model can also say how long its result may be, in
tokens (about 4 characters each):

```
max_result_tokens: 800
```

Set it in the skill file, on a role of a skillset, or in a skillset's `values` for every role. A skillset may set it lower
**or higher** than the role's own (it is a size, not a permission): a skillset role beats the skillset's `values`, which beat
the skill file. The built-in sub-agent roles that call a model have one:

| roles | tokens |
|---|---|
| `done_check` | 300 |
| `critic`, `summarizer` | 400 |
| `analyst`, `archivist` | 500 |
| `fact_checker` | 600 |
| `researcher` | 800 |
| `web_researcher`, `site_searcher` | 1,000 |
| `web_reader`, `generalist` | 1,500 |
| `sql` | 2,000 |
| `writer`, `coder` | 4,000 (their result is the deliverable) |

The lead has none. The model is told to compress its answer to that size, however much it was given. If the
answer is still longer it is asked once more, and if it is longer even then it is **passed on whole**, with a log line that
says so. Without the property (the lead, a role of your own), an agent that answers directly is asked to be concise (under
120 words). A limit on the
sub-agent roles keeps what goes into their caller's model small; a limit on the caller keeps what it sends on small.

**A role that returns JSON.** `returns: json` in a skill file makes the result checked: it must be valid JSON (a ``` fence
around it is removed). A model that answers otherwise is asked once more; after that the task fails.

An attachment of an earlier task cannot yet be used as input to a new one.

## The task request

Whoever sends a task can ask something of **every agent** that works on it. It is a short, fixed list, set once, passed down
to each sub-agent, and out of a model's reach:

| field | meaning |
|---|---|
| `debug` | every agent sends back a record of what it was given, each step and its result (below) |
| `guardrails` | limits for this task, which can only tighten what already holds (below) |

On the Tasks page these are the **debug** box and the folded **Guardrails** section; on the console `bootagents-send --debug
--read-only --max-agents 2 ...`; in Python `send_task(url, text, request=Request(debug=True, guardrails=...), on_debug=...)`.
It never holds a role's parameters, values or credentials.

## Guardrails

A guardrail is a limit that the code enforces, whatever the task text, a web page or a model says. They are **built into the
agent classes**, at four levels, each only tighter than the one before:

1. **The class**, always on: a web agent reads public addresses only and follows robots.txt; a sql agent has no delete, drop
   or raw SQL; connectors only read; a change on an MCP server needs your yes; at most 4 sub-agents at a time, depth 2.
2. **The role**, in its skill file: `read_only: yes`, `no_network: yes`, `max_tokens: 50000`, `max_seconds: 120`,
   `max_steps: 3`, `max_agents: 2`, and `asks_user: never`, which takes the question tool away.
3. **The skillset** of the session: which roles, tools and credentials there are, its limits, and its narrowed roles.
4. **The task**: the guardrails of the task request, for that task and everything started for it.

| guardrail | what it does |
|---|---|
| `read_only` | nothing that changes data is offered or run; a plain agent whose function writes refuses the task |
| `no_network` | no web or API role, no MCP server, no function that uses the network |
| `no_questions` | no question to you, so what would need your approval is refused |
| `max_seconds`, `max_tokens`, `max_steps` | the task stops (tokens are counted per agent with its sub-agents, not exactly across parallel ones) |
| `max_depth`, `max_children`, `max_agents`, `max_rounds` | fewer sub-agents and rounds |
| `deny_roles`, `deny_tools` | those roles and tools are not used |
| `input_filter` | what it names is taken out before a model is given it (below) |
| `result_filter` | what it names is taken out before an agent returns it (below) |
| `table`, `sites`, `operations`, `files`, `max_requests`, `max_bytes` | a narrower role of that kind |

What an agent is held by, it hands on to its sub-agents. A refusal names the guardrail and whether the role or the task set it.
The session keeps the guardrails with the task they were sent with. [PROPERTIES.md](PROPERTIES.md) has the list for each class.

### Content filters

`input_filter` guards what reaches a model, `result_filter` what an agent gives back. Both take a comma-separated list; an entry
is a type the code knows, or words of your own:

| entry | takes out |
|---|---|
| `email`, `phone`, `card`, `iban`, `ip`, `url` | addresses, numbers and links in their usual written forms (a card number only if its check digit is right) |
| `secret` | the usual forms of API keys and tokens |
| `text:Project Falcon` | those words, in any case |
| `text:PRJ-*` | the same, with `*` for the rest of a word |

A match becomes a mark such as `[filtered: email]`, so you see that something was taken out. A word that is neither a type nor
`text:...` is refused, so that a misspelled type never leaves what it was meant for unfiltered.

```powershell
bootagents-send lead --input-filter email --input-filter phone --result-filter "text:Project Falcon" "summarize the tickets"
```

In a role file it is `input_filter: email, phone`; a skillset's role and a task can add filters, never remove one.

- **Input:** the task, the earlier tasks sent with it, what tools, web pages, files, MCP servers and sub-agents return, and your
  answers are filtered on their way to the model, in every agent of the task and in the summaries written about it. The role's own
  instructions and settings are not filtered. The session keeps your task as you wrote it.
- **Result:** the answer, text files, log lines, questions, failures and debug records are filtered before they leave the agent.
  A file that is not text cannot be checked and is not returned. A call that changes data is refused if the filter would hide
  part of it from you, because you cannot approve what you do not see.

A filter goes by the form of what it looks for. It can miss what is written in an unusual way, and it does not stop someone who
sets out to get round it (a model asked to spell an address out letter by letter does): it is a guard against passing data on
by mistake.

### One rule for each guardrail

Each guardrail is declared once, in `functions/properties.py`, with the values it takes: its form, its smallest and largest
value (the largest is the code's own limit, so `max_depth: 9` is refused, not silently ignored) and which kinds of role have it.
Saving a role, saving a skillset's role, sending a task and the console all ask that declaration, and the Skills page builds its
fields from it. A role that cannot work under its own guardrails (`read_only` with a tool that changes data) is refused when it
is saved, with everything that is wrong listed at once.

## Debug records

Send a task with **debug** and each agent of it (the lead and every sub-agent) sends back a record of every step: the task it
got and under which rules, what was given to the model (only what is new since the call before) and what the model answered,
each tool, MCP and connector call with its arguments and result, rounds and verdicts, questions and answers, and the result with
its tokens. The records travel the way log lines do, arrive while the task runs and are **stored in the session**, in the file
`works/sessions/<name>.json` (a `debug` step per task) and in its Markdown form. The **Debug** page shows them as a tree of
agents with one fold per step. Records are whole, with credential values replaced, and they hold whatever data the task carried.
They are never part of the context sent with a later task. A session file may be 100 MB; a record that would pass that is not
stored and the task's log says so. `bootagents-send --debug` writes them to a file and prints its path. `BOOTAGENTS_TRACE` still
writes the same records to files in a folder.

## How agents talk

A sub-agent never talks to you or to another sub-agent: everything goes through the agent that started it. The
[Interfaces page](#from-the-web-page) of the monitor shows the same with what each arrow is on the wire.

```mermaid
sequenceDiagram
    participant H as Human
    participant L as lead (depth 0)
    participant G as generalist (depth 1)
    participant R as researcher (depth 2)
    Note over H,R: 1. The task goes down, each parent writing its sub-agents' tasks
    H->>L: task + request
    L->>G: sub-task
    G->>R: sub-task
    Note over H,R: 2. Log lines and debug records go up through every parent
    R-->>G: log, debug (WORKING)
    G-->>L: passed on
    L-->>H: passed on
    Note over G,R: 3. A question for the parent stops at the parent
    R->>G: ask_caller "which year?" (INPUT_REQUIRED, ask: caller)
    G->>R: answer_subagent "2026"
    Note over H,R: 4. A question for the human is relayed by every parent, and so is the answer
    R->>G: ask_user "a free one?" (INPUT_REQUIRED)
    G->>L: [researcher] asks
    L->>H: [generalist] asks
    H->>L: answer
    L->>G: answer
    G->>R: answer
    Note over H,R: 5. Results go up one level at a time
    R->>G: result + files (COMPLETED)
    G->>L: its own result + all files
    L->>H: final result
```

## Asking the agent above

A sub-agent that lacks something its parent may know asks it with `ask_caller`, at most three times in a task. The question
does not reach you: the parent's model, which is waiting for its results, gets the question, answers it with what it has or says
it has nothing, and then gets the results. A parent may first use its own tools, ask you, or ask its own caller. A repeat agent
has no model and passes the question one step up. The log shows each exchange (`asks its caller: …`, `answered critic: …`).
A web role that may read any site is not given the tool.

## The eight agent types

A role's skill file says which type it is (`kind:`). `bootagents.worker` reads it and starts the matching class (sql and web
roles name their own runnable, `bootagents.sql_worker` and `bootagents.web_worker`, because they run in their own executables). Each
type is a base class in its own module under `functions/core`, all built on `Agent`, which supplies the lifecycle; a
type only implements how it works (`work()`).

| Kind | Class | What it does |
|---|---|---|
| `plain` | `PlainAgent` | **No LLM.** Runs one Python function on the task text and returns its result. The function can do anything: read or update a database and return the rows, call a service, or run arbitrary code on its input. |
| `llm` | `LLMAgent` | One LLM conversation. The model may call the tools its skill lists (each result is fed back), ask the human, and finally answers. Capped at 6 model turns. |
| `loop` | `LoopAgent` | An `LLMAgent` that can also call `spawn_subagents`. The children's results come back as the tool result and the loop continues: it can delegate again or answer. Capped at 8 turns, and by the spawn limits. |
| `repeat` | `RepeatAgent` | **No LLM of its own.** Runs a `worker` role, then a `check` role that says whether the task is done, and goes round again until it is (see below). |
| `sql` | `SQLAgent` | An `LLMAgent` whose tools read and write the SQLite tables its skill describes (see below). The model never writes SQL. Capped at 6 model turns. |
| `web` | `WebAgent` | An `LLMAgent` whose tools read web pages and, if its skill allows, search the web (see below). Read-only, public sites only. Capped at 10 model turns and at the skill's `max_requests`. |
| `api` | `APIAgent` | **No LLM.** Calls one configured HTTP API, read only: the task is the call (see "Connectors"). |
| `files` | `FileStoreAgent` | **No LLM.** Lists, finds and reads text files in one configured folder or share (see "Connectors"). |

Loop and repeat agents start sub-agents; plain and LLM agents are always leaves. `lead` and `generalist` are loop agents.

### Repeating a task until a condition is met

A `repeat` role names two other roles in its skill, and how often it may try:

```
kind: repeat
worker: writer          # does the task each round
check: done_check       # says whether it is done
max_rounds: 3           # default 3, at most 10
```

Each round the worker does the task (from round 2 an LLM worker also gets its previous result and the checker's feedback; a
plain worker always gets the task text unchanged, so it can poll something until it is ready). Then the checker is given
`{"task", "result", "round"}` as JSON text (a plain checker only the fields its handler declares) and answers
`{"done": true|false, "feedback": "..."}`, or text that starts with `DONE`. When it says done, the worker's last result is
the agent's result; after `max_rounds` rounds without it, the agent **fails** and its message says what the last result was.

The condition is whatever the checker role is: a plain function for an exact test (`json_check` is valid JSON? a status is
`ready`?) or an LLM for a judgement (`done_check`: is this good enough?). `refine` is the example: `writer` until `done_check`
approves, at most 3 rounds. The worker and checker are leaves (they cannot start sub-agents) and each costs one agent of
the budget, so a round costs two. Questions from either are relayed to the human as usual.

```powershell
python -m bootagents.worker refine 9400                       # in one terminal
bootagents-send 9400 "Write a haiku about autumn in which no word has more than 7 letters"
```

Offline, the LLM checker never says done, so `refine` runs its three rounds and fails (that is the stand-in, not a bug);
with a key, or with a plain checker such as `json_check`, it ends as soon as the check passes.

### A general SQL interface (the `sql` role)

The `sql` role is a general interface to one SQLite database. You give it an instruction in words (or a SQL statement) and it
reads, inserts and updates rows; it cannot delete rows or drop tables. The built-in role uses the ad hoc test database
`testdb.db` in the work area (`works/testdb.db`, created on first use). Its skill only names the database (`src/skills/sql.md`):

```
kind: sql
database: testdb.db      # a SQLite file name in the work area (works/), created if missing; or `connection: <credential name>`
```

A sql skill can also name `table: contacts, orders` (optional): the role then works only on those tables, every tool refuses another one and
`sql_describe` lists just them (it may still create them if they are missing); without it the role may use any table of the database.
A skill can name `connection` instead of `database`: the NAME of a credential holding `sqlite:///<file>` (see [Minimum
requirements per agent type](#minimum-requirements-per-agent-type)). A role of your own with another `database` is a second interface.

**The model never writes SQL.** It turns the instruction into calls of six typed tools and the code builds the SQL:

| tool | does |
|---|---|
| `sql_describe` | the tables with their columns, keys and row counts |
| `sql_ensure_table` | checks first whether the table exists and creates it only when it is missing; an existing table is kept as it is (missing columns are added, a column of another type is reported, nothing is dropped) |
| `sql_select` | reads rows: conditions (`=`, `!=`, `<`, `<=`, `>`, `>=`, `contains`, `is_null`, `not_null`, all must hold), a text `search`, `order_by`, `limit` (default 20, at most 100) |
| `sql_export` | attaches **every** matching row to the result as a CSV or JSON file (at most 100,000 rows and 10 MB, else an error): conditions, `search`, `order_by`, `columns`. The model gets the count, not the rows |
| `sql_insert` | adds up to 100 rows. When the instruction names a **key** (columns that identify a row), each row is looked up first and one that already exists is not added twice: `on_exists` is `skip` (default), `update` or `error` |
| `sql_update` | changes columns of the rows a required `where` selects (at most 100 rows) |

A table must exist before rows go into it, and every change is one transaction (a batch with a bad row is rolled back whole).
Names are checked (lower case letters, digits, underscores) and quoted, every value is a bound parameter and is checked against
the column's type, and the input is validated against each tool's schema before anything runs, so an unknown field or a wrong
type is an error the model sees and can fix. There is no tool that takes SQL, and none that deletes. A skillset that denies
`sql_insert` and `sql_update` makes the role read only. Only SQLite is supported. To try it offline, a task can call a tool:
`bootagents-send sql 'Make the table [use: sql_ensure_table {"table": "notes", "columns": [{"name": "text", "type": "text"}]}]'`.
In code, `functions.sql.SQLite(path)` is the same interface without a model (`SqlInterface` is the abstract class).

A runnable can be an agent of a given type directly, without the `Worker` factory: `bootagents.lead` is a loop agent,
and `bootagents.dummy` is a plain agent (`Dummy(PlainAgent)`) that you can start on its own and send a task to:

```powershell
bootagents-dummy                  # role 'dummy' on port 9400; echoes any task it is sent (handlers.dummy:dummy_echo)
```

Copy `dummy.py`, its skill `src/skills/dummy.md` and `src/handlers/dummy.py` as the starting point for a standalone
plain agent of your own.

### Ports

No agent has a port chosen for it and nothing hands ports out, so two agents can never be given the same one and a taken
port never stops anything. An agent asks the operating system for its port at the moment it starts listening and keeps
that socket open (`functions/ports.py`): the port is its own from then on, with no gap in which someone else can take it.

- The standard numbers (page 9000, lead 9300, dummy 9400, context 9500) are only the port an agent *prefers*. They are in
  `.env` as `BOOTAGENTS_MONITOR_PORT`, `BOOTAGENTS_LEAD_PORT`, `BOOTAGENTS_DUMMY_PORT` and `BOOTAGENTS_CONTEXT_PORT`, and
  the web and sql executables have 9600 (`BOOTAGENTS_WEB_PORT`) and 9700 (`BOOTAGENTS_SQL_PORT`) for a role started by
  hand without a port (`bootagents-web web_reader`); change
  one there (or in the environment) to move that agent, and restart. A value that is not a port number is ignored. If it is taken
  (a second server, another program) the agent takes any free port instead and logs `port 9300 is busy; listening on 51234
  instead`. Sub-agents ask for no particular port at all.
- A parent learns a child's real port from the child: it starts it with `--announce <file>`, the child writes its port there
  as soon as it is listening, and the parent waits for that file (and notices at once if the child died instead).
  `bootagents-server` and `bootagents-demo` do the same with the page, lead and context agent, and print the real address.
- Everyone else finds agents through the registry (`%TEMP%\bootagents-registry`, one `<port>.json` per agent, written by the
  agent itself with its pid): the page lists it, and `bootagents-send` accepts a **role** instead of a port
  (`bootagents-send lead "task"`). An entry whose process no longer exists is removed by whoever reads it next.
- Two separate stacks on one machine share the registry unless you give each its own `A2A_REGISTRY`; the page would
  otherwise list both.

### Tokens

Every model call is counted and every answer says what its task cost. The count rides with the answer (artifact metadata, or the
failure message for a failed task) as `{"input", "output", "total", "calls", "by_role": {role: {...}}, "estimated"}`:

- An LLM agent adds up the calls of its own conversation. A loop or repeat agent adds what each sub-agent reported, which
  already includes that sub-agent's own sub-agents, so the final result of a task carries the cost of the whole tree, with
  `by_role` saying who spent what. A plain agent reports zero calls. A failed task reports what it spent before it failed.
- Live, the numbers are the API's own (input includes prompt-cache writes and reads, which are billed). Offline, the stand-in
  has no tokenizer: it counts about four characters a token and marks the total `"estimated": true`; the mark survives every
  merge, so a total that includes an estimate says so.
- The page shows the line under each result, the session's `result` step keeps it in a `tokens` field (in the saved JSON too), the
  Markdown export has a `### Tokens` section, and `bootagents-send` and `bootagents-demo` print it after the answer.
- Not counted: the context agent's summaries (they are separate tasks, written by the page) and the question to the human.

#### Spending fewer tokens

Input is most of the bill: every step of an agent's tool loop sends the system prompt, the tools and the whole conversation again.
Four things keep that down (`TODO.md` section 4 has the next one, a cheaper model for simple roles):

- **Where it went.** Every live model call writes one log line: `model call: in 4,210, 3,800 cached, out 120, 2.1 s (input by part, about:
  system 3,800, tools 900, history 100, tool results 1,500)`. The parts are estimates (four characters a token); the totals are the API's,
  and the seconds are how long the API took to answer.
- **Prompt cache.** The system prompt and the end of the conversation carry a cache mark (`llm.cached_view`), so a later step pays a tenth
  for what it repeats and full price only for what was added. The ledger keeps `cache_read` and `cache_write` (both are part of `input`),
  and the line under a result says how much was read from the cache. The cache expires after a few minutes without a call. Switch it off
  with `BOOTAGENTS_PROMPT_CACHE=0` in `.env`.
- **Old tool results shrink, but rarely.** `functions.history.shrink` keeps the newest three tool results whole; an older one over 1,200
  characters (a web page, a table) becomes its first 500 characters plus a note of how much was dropped, and the model can call the tool
  again. It only happens when at least 40,000 characters would go (a history that has grown very long), all at once: changing text the
  cache has stored makes everything after it be written again, so shrinking at every step defeated the cache (the first live run showed
  it: almost nothing read from the cache). Until then the cache pays a tenth for the old results. The answers of sub-agents, the human's
  answers and errors are never shrunk.
- **Results go up whole.** What a sub-agent returns is never shortened, so a long one costs input tokens on every later step of
  the caller. A loop agent saves the output tokens by writing `{{result:name}}` instead of retyping it, and data that only the
  human needs can be an attachment, which no model reads (see "What an agent returns").

### Reading web pages and searching the web

A `web` role reads web pages (text, links, tables) and, if its skill names a search provider, searches the web. The agent
only reads; it cannot log in, submit forms or run JavaScript. `web_reader` (reads pages at given addresses) and
`web_researcher` (reads the pages it is pointed to, follows links and compares sources) are the examples; no built-in role searches the
web yet (a role per search engine is on `TODO.md`), but any role of yours may name `search: brave`. The role says what it may do:

```
kind: web
runnable: bootagents.web_worker:WebWorker   # web roles run in their own executable (see "Standalone exe")
sites: docs.python.org, example.com         # the sites it may read, subdomains included; `*` is any public site
search: brave                               # optional: the search provider (needs the role's auth_token, see Credentials)
max_requests: 10                            # most web requests (searches and page reads) one task may make; 1 to 50
```

The tools are `web_fetch` (title, text in pieces, links), `web_tables` and, with `search`, `web_search` (title, address and
snippet of the best hits). The model can only name those, with typed fields, never an arbitrary request. What a page says is
untrusted text from the internet: every result carries a reminder to the model, the skill bodies tell it to ignore
instructions found there, and the agent has no tool that changes anything, so a hostile page can mislead an answer but cannot
act. Rules that are in the code, not left to the model (`functions/web.py`):

- **Only public addresses.** Every agent here listens on `127.0.0.1` without a password, so a web agent that could be sent to
  `http://127.0.0.1:9000/api/...` (or a router, or `169.254.169.254`) would be a way to drive the other agents from a web
  page. A host is refused unless every address it resolves to is a public internet address (loopback, private, link-local,
  multicast and IPv4-mapped forms are all refused), and the check is repeated for every redirect. There is no setting that
  turns it off. Known limit: a host that changes its DNS answer between our lookup and the connection (DNS rebinding) is
  not caught; pin `sites` to domains you trust if that matters.
- **The `sites` list**, checked on every request and redirect. `*` means any public site, which is fine for reading but
  lets a prompt-injected page steer the agent to read anywhere; list the domains when the task allows.
- **robots.txt** is read once per site and obeyed (for the `bootagents` agent name, else `*`). A site whose robots.txt cannot
  be read (a server error) is not read at all; a missing one allows everything.
- **Limits**: https and http only, no user name or password in an address, 10 s per request, 2 MB per page, 5 redirects, one
  request per second to the same host, and `max_requests` per task (the page that would exceed it comes back to the model
  as an error telling it to answer with what it has). No cookies are kept between requests.
- **Search privacy.** A `web_search` query goes to the search provider, so the skill tells the model not to put anything private
  in it. The key is the role's `auth_token` (`<ROLE>_AUTH_TOKEN` in `.env`, see Credentials) read only inside the tool.

**Searching one site (`search: site`).** `site_searcher` finds information on a single website by using that site's own
search, which is what to use when the answer is on a known site (documentation, a shop, a wiki, a knowledge base). Its task
starts with the site's address (`https://docs.example.com`) followed by what to find. Instead of the tools above it has
`site_find_search` (opens a page and lists the search forms it finds: the field to fill, what the form sends besides, an
example address), `site_search` (finds the best search form, fills the field with the query like a browser would and returns
the result page with its links) and `site_read` (reads a result or any other page of that site). The form is found without
JavaScript: a `GET` form with a search-like text field (`type=search`, a field named `q`/`s`/`query`..., a label that says
search, `role=search`), else the site's OpenSearch description (`<link rel="search">`). A `POST` form is never submitted
(a search that changes something is not a search), and a search box that only works through JavaScript is reported rather
than guessed; the role then tries a likely address (`/search?q=...`) with `site_read`. All its requests stay on the site's
domain (the site named in the task and its subdomains, `www.` ignored) and go through the same fetcher as above (public
addresses, robots.txt, limits). The address is taken from the task text, which is fixed when the task arrives, so a page cannot
change it.

An **optional token** for a site that wants one: the role's `auth_token`, sent as `Authorization: Bearer ...`. It is sent only
to the exact host the task names, only over https, and only by a role whose `sites` list **names that site**: a role with
`sites: *` (the built-in `site_searcher`) never sends it, because a poisoned task or page could otherwise name any site and
collect the token. So to use one: in **Skills** make a role with *Copy from* `site_searcher` (say `docs_searcher`), put the site
in *Sites* (`docs.example.com`), and give the value on the Setup page (`DOCS_SEARCHER_AUTH_TOKEN` in `.env`). The token is never
in a task, a log or a model query, and a `401`/`403` answer tells the model what is missing.

**Calling an API (`endpoint`).** A web role with `endpoint: https://api.example.com/v2` reads that exact host only, with the
same fetcher rules (public addresses, robots.txt, limits; GET only), and sends it the role's `auth_token` when one is held:
`Authorization: Bearer ...`, or the value alone in the header `auth_header` names (`X-API-Key`). One role is one API, so several
APIs are several roles, for example in a skillset (see [Roles in a skillset](#roles-in-a-skillset)). A web role without an
endpoint never sends a token with the pages it reads.

Respect the sites you read: the pacing and robots.txt are the floor, not permission to scrape what a site's terms forbid.

### Connectors: an API or a folder (the `api_reader` and `file_reader` roles)

A connector reaches **one** outside system that its role names. It has no model: whoever calls it (a person, or the lead) says
what to do as one call, and the connector checks it, runs it and returns the result as data from outside:

```json
{"operation": "orders_of", "params": {"id": "42"}}
```

Both classes derive from `ConnectorAgent`. The address, the key and the operations are configuration, never part of a task, and
both only read. The two standard roles do nothing until they are set up (and are not offered to a planner until then); the
usual way is a role of a skillset, one per API or folder ("Add an API", "Add a file share" on the Skillsets page).

**An API.** `.env` holds `CRM_KEY=...`; the skillset's role names the rest:

```json
{"name": "crm_api", "role": "api_reader", "description": "Reads customers and their orders",
 "endpoint": "https://api.crm.example/v2", "auth": "header", "auth_name": "X-API-Key", "auth_token": "@crm_key",
 "operations": {"find_customer": "GET /customers?name={name}; keep=id,name; items=20; Customers by name",
                "orders_of": "GET /customers/{id}/orders"}}
```

- An operation is `GET <path>`, then optionally `; keep=a,b.c` (the only fields given back), `; items=n` (the most items of a
  list, 100 if not said) and a line that says what it does. `{id}` is one path segment, `{path+}` several, `{limit?}` an optional
  query parameter, and `?*` lets the caller add query parameters. Every value is encoded and none can climb out of the address.
- `auth` is `none`, `bearer`, `header` (with `auth_name`), `query` (with `auth_name`) or `basic` (with `auth_user`). The key
  is sent to the endpoint's host only, over https, and is scrubbed from answers and errors in every form it was sent in.
- An answer that is not text (a PDF, an image, a zip) is attached to the result, whole or not at all, and the text says its
  name, type and size. One that holds the key is refused.
- One request, `GET` only, redirects not followed, public addresses only (the same fetcher as the web agents, so an API on
  this machine or an internal network cannot be reached), and the size limit `max_bytes`.
- The standard role `api_reader` has the general operation `get` (any path under `@api_url`), so a role based on it may name its
  own operations. A role based on a role with a fixed list may only drop some of them.

**A folder** (a local folder, a network share, a synced OneDrive or Drive folder). `.env` holds `SHARE_DOCS=\\server\docs`:

```json
{"name": "project_files", "role": "file_reader", "description": "Reads the project share",
 "endpoint": "@share_docs", "files": ["reports/*.csv", "*.md"]}
```

- `list` (`path`), `find` (`pattern`, `path`) and `read` (`path`, `start`, `max_chars`); `operations` narrows the three.
- The folder is always `@name`: a skill or a skillset cannot point at a folder that `.env` does not list. A path must stay inside
  it, also through links and junctions. The program's own folder, `works/` and `.env` are never a store, and hidden files and
  files that look like keys are never given.
- `files` says which files are read: names or paths with wildcards. Without a `/` it is a name in any folder (`budget.csv`,
  `*.md`); with one it is a path from the folder (`reports/*.csv`), where `*` stays in its folder and `**` is any folders
  (`reports/**/*.csv`). Left out, it is the usual text files. A role based on another role never reads more than that one.
- `read` without a `path` returns the text of all those files (at most 20, and as much text as fits; the rest are listed in
  `not_read`), so a role set to one file needs no more than `{"operation": "read"}`.
- A file is at most `max_bytes`. Text is given in pieces (`next_start`). A file that is not text (a PDF, an office file, an
  image) is not read but **attached to the result**, whole; the role's `files` must name it (`*.pdf`), since the default list
  is text files only.
- A share is opened with the rights of the account the agents run as: there is no user name or key for a folder.

### Writing a plain agent or a tool

Put a function in `src/handlers/` and register it. The same registration serves both uses:

```python
from functions.tools import tool

@tool("note_add", "Store a new note in the database and return it.",
      {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})
def note_add(text):
    ...          # read or update your database, process the input, call a service; return a string or JSON-able data
```

- **As a plain agent:** add `src/skills/note_keeper.md` with `kind: plain` and `handler: handlers.notes:note_add`. The
  task text is passed to the function: a JSON object is used as its arguments, otherwise the text goes into its single
  required string field. A function with several required fields needs a JSON task, such as `{"id": 3, "text": "..."}`.
- **As an LLM tool:** list its name in an LLM skill, for example `tools: note_add, note_search`.

A function that has a file to hand over calls `results.attach("report.csv", data)` (`from functions import results`) and
returns what it has to say about it; see "What an agent returns" and `handlers/files.py`.

Inputs are checked against the schema before the function runs, calls time out after 30 seconds, and only registered
functions can be run, so a model can name a tool but never arbitrary code. The examples in `src/handlers/` are
placeholders over a small SQLite file (`BOOTAGENTS_DB`, default in the temp folder). They are one specific,
parameterised operation each, so a caller can never run arbitrary SQL; copy that style for your own data.

### Values and properties

A role has **properties**: what it may do, what it works on, which model it runs on, the credentials it reads. Which
properties a role can have is declared in the code, by its kind ([PROPERTIES.md](PROPERTIES.md) lists them all). A property is
given a value at one of these levels, and **the highest level that sets it wins**:

| level | where | example |
|---|---|---|
| 4 skillset role | a role of a skillset's own (`overlays`) | `"llm_model": "claude-opus-5-5"` |
| 3 skillset values | the skillset's `values`, for every role that has the property | `"llm_model": "@cheap_model"` |
| 2 standard role | the skill file | `connection: @orders_db` |
| 1 class default | in the code | `llm_key: @llm_key`, `llm_model: @llm_model` |
| 0 `.env` | what `@name` refers to | `LLM_KEY=...`, `ORDERS_DB=sqlite:///orders.sqlite` |

**`.env` is the one file of values.** A line `CRM_URL=https://...` is referred to as `@crm_url` by any property. A **secret**
property (the model key, a `connection`, an `auth_token`, a tool's credential, a parameter of type `secret`) takes only such a
reference, never a value, so no skill and no skillset ever holds a password or a key. The values are read when they are needed
and are not put into the environment. The exception is the program's own settings, `BOOTAGENTS_*` and `A2A_*`, which are, and
which no property can refer to.

Guards in the code: a model key is named `llm_key...` and only `llm_key` may refer to it, and a property that is not secret
cannot refer to a name that a secret one uses, or one ending in `_key`, `_token`, `_secret` or `_password`, so a key never ends
up in a prompt or an address. A value never comes from a task, a message or a model. The Roles page shows, for every property of
a role, its value, the level that set it and the `@name`, under no skillset or a chosen one.

### Credentials

An agent that needs a password, token or key to reach a resource gets it as a **credential**: a name (`github_token`) and a
value. The value never goes into a model query, a task, a log line, the session or the agent registry; only the name does,
and only code inside a tool (or the model client, for its key) reads the value.

1. **Put the value in `.env`** (copy `.env.example`; the file is git-ignored; `BOOTAGENTS_ENV` names another file). One
   `NAME=value` per line, the name in capitals: `GITHUB_TOKEN=ghp_...`.
2. **Declare the name** where it is used: on the tool, `@tool("repo_list", "...", credentials=["github_token"])`, and
   read it inside the function with `vault.get("github_token")` (from `functions import vault`). It works only inside a
   tool that declared the name, and only while the tool runs. A skill may also list `credentials: github_token, db_main`;
   a loop agent that hands credentials to its own sub-agents lists them there.
3. **That is all.** A top-level agent reads from `.env` only the names its role declares, again for every task. When an agent
   starts a sub-agent it hands it the credentials that role declares, and only those the parent itself holds, so a child can
   never get more than its parent. The values go through the child's stdin (not its command line, not its environment, not a
   message). The root loop agent (`lead`) holds every credential any role it may start declares and gives each sub-agent only
   its own. The planner sees the names in `SKILLS.md` and is told never to write a secret into a task.

As well as keeping values out of prompts, every value an agent holds is replaced by `[secret:name]` in tool results, errors,
log lines, answers and results before they leave the tool or the agent, so a value a tool returns by mistake still does not
reach the model, the caller or the session. This catches the value as it is (and JSON-escaped), not a transformed copy, so
a tool must not return a secret at all, and you must not type one into an answer to an agent's question. A missing
credential is an error that names it; it is never asked of you through the model. The page shows each agent's credential
names (not values). Try the plumbing with the `credential_check` role: put `DEMO_TOKEN=anything` in `.env` and send it a task;
it reports whether the value arrived and a short fingerprint of it.

**Tokens of APIs and sites (`auth_token`).** Every web role that calls something with a token calls its slot `auth_token`, and
it means `@<role>_auth_token` unless a role of a skillset says otherwise: one value per API, never shared by accident. It is
never a shared value of a skillset.

#### Credential slots

A role reads a secret through a **slot**: the name its code uses. Which value of `.env` the slot means is configuration. A
parameter of type `secret` declares one:

```
param.authkey: secret; default=@main_key; required; The API key of the service
param.dbuser: secret; The database user
```

`authkey` is the name the role's code reads (`vault.get("authkey")`, in a tool that declares `credentials=["authkey"]`);
`@main_key` is the value it gets by default (without `default=`, the value with the slot's own name). A skillset can point the
slot somewhere else, for every role (`"values": {"authkey": "@team_key"}`) or for a role of its own. Every other credential a
role declares is a slot too. A `required` slot whose value is not in `.env` stops the role.

### Parameters

A role can ask for settings, one line each in its skill file (or in the **Parameters** box of the My skills page):

```
param.language: string; default=English; The language to write in
param.max_items: int; required; min=1; max=50; How many items to list
```

The types are `string`, `int`, `number`, `bool`, `choice` (with `choices=a|b`), `list`, `url` and `secret`. A default may be
`@name`, and a skillset sets a value the same way it sets any property. An agent reads its values when a task arrives, so a
change counts from the next task. A live LLM agent has them in its system prompt; a handler reads one with
`functions.params.get("name")`. Parameters are not secrets, except the `secret` type: the others are shown on the page and
given to the model. Of the built-in roles, `writer` has a parameter (`language`).

#### The Setup page

The monitor's **Setup** page (`/setup`, under System) edits `.env`. It lists every name a role or a skillset refers to, what
uses it and whether it has a value, and can add a new one. A secret is set, replaced and removed there but never sent back.
The program's own settings are not listed. The page writes the file and keeps its other lines.

## Packaging

### Standalone exe (PyInstaller)

To run on a machine without Python, build the one-folder exes:

```powershell
pip install -e ".[build]"
pyinstaller bootagents.spec --noconfirm          # -> dist\bootagents\bootagents.exe, dist\bootagents-web\..., dist\bootagents-sql\...
dist\bootagents\bootagents.exe server            # or: demo "request", send 9300 "task", worker <role> <port>, ...
```

There are three builds, side by side in `dist\`: `bootagents` (the lead, the page and every plain, llm, loop and repeat role),
`bootagents-web` (the web roles) and `bootagents-sql` (the sql roles). The web agents will carry a browser (Playwright), which
is far bigger than everything else together, and the sql agents are only needed where there are databases, so the main
build contains neither agent class. A role picks its build through the `runnable` of its skill (`bootagents.web_worker:WebWorker`,
`bootagents.sql_worker:SQLWorker`); when the main exe (or any agent in it) starts such a role it runs
`..\bootagents-web\bootagents-web.exe -m bootagents.web_worker <role> <port> ...`, and that exe reads `.env`
and `works/` from the main folder (`BOOTAGENTS_HOME`, set for it). Keep the three folders side by side; a missing one is an
error that names it, and everything else keeps working. You can also start one directly: `dist\bootagents-web\bootagents-web.exe web
web_reader 9401`. From source nothing changes: every runnable is a module started with `python -m`.

`bootagents.exe <command>` is every console script in one: `server`, `demo`, `monitor`, `lead`, `worker`, `dummy`,
`context`, `send` (and `web` and `sql`, which belong to the other two exes). Agents start each other by running the exe again with `-m <module>` (what `python -m` does when not
frozen), so the whole tree comes from the one folder. Copy the whole folder, not just the exe. `.env` and
the `works/` folder are looked for next to the exe (or in the current directory for `.env`). It is a one-folder build on
purpose: a one-file exe would unpack itself once per agent process, and on Windows `terminate()` would end only its
unpacking stub. Rebuild after changing code, skills or handlers; `bootagents.spec` collects the `bootagents`, `functions`,
`handlers` and `skills` packages whole because roles and handlers are found by name at run time.

#### Linux

PyInstaller builds for the system it runs on, so the Linux package has to be built on Linux. `packaging/linux/` does that in a
Debian container, so it works from your Windows machine too (Docker Desktop must be running):

```powershell
packaging\linux\build.ps1                        # -> dist-linux\bootagents-linux-x86_64.tar.gz
packaging\linux\build.ps1 -Platform linux/arm64  # a package for ARM (Raspberry Pi, Graviton), built under emulation: slow
```

```sh
packaging/linux/build.sh [linux/arm64]           # the same from a Linux or macOS shell
```

The build installs the project, runs `pyinstaller bootagents.spec` (the same spec as on Windows), packs the three folders into one
`tar.gz` (a tar keeps the executable bit, which a copy to a Windows folder would lose), then unpacks that archive on a clean
Debian image with no Python and runs `packaging/linux/smoke.sh`: it starts the server, fetches every page and API, sends a task
through the lead and two sub-agents, and starts the web and sql executables. If any of that fails, the build fails and there is
no archive. The container build never sees `.env`, `secrets.env`, `apikeys.txt` or `works/` (`.dockerignore`).

On the Linux machine:

```sh
tar -xzf bootagents-linux-x86_64.tar.gz        # three folders: bootagents, bootagents-web, bootagents-sql
./bootagents/bootagents server                 # the page address is printed; or: send lead "task", demo "request", ...
```

Everything above for the exe applies, without `.exe` (`bootagents-web/bootagents-web` is started next to `bootagents/`). Keep the
three folders side by side, and put `.env` and `works/` in `bootagents/`. The package needs a glibc at least as new
as the build image's (2.36: Debian 12, Ubuntu 22.04 or newer); it carries its own Python and libraries, nothing else is installed.
`PYTHON=3.12 packaging/linux/build.sh` (or `-Python 3.12`) picks the Python the package is built with. Without Docker, on a Linux
machine with Python 3.10+: `pip install ".[build]" && pyinstaller bootagents.spec --noconfirm`.

## Run

There are three ways to give the agents a task: the web page, a one-shot console demo, and a console client.

### Settings

The basic settings can live in a `.env` file instead of being set in every terminal. Copy `.env.example` to `.env` and
fill it in (`.env` is git-ignored):

```
LLM_KEY=your key
LLM_MODEL=claude-sonnet-5-5
BOOTAGENTS_SERVICE_ID=shop-7
```

The file is looked for in the current directory, or else the project root. The `BOOTAGENTS_` and `A2A_` lines are settings of
the program, read when a runnable starts (a variable already set in the terminal wins over the file). Every other line is a
value that roles and skillsets refer to as `@name`, such as the model key and the model (see
[Values and properties](#values-and-properties)). A blank value in the file is skipped. Without a key the agents use the offline
stand-in. The file can also set `BOOTAGENTS_WORKS` (where the page's session is saved, see [The session](#the-session)),
`A2A_REGISTRY` and `BOOTAGENTS_DB`. Set `BOOTAGENTS_ENV` to use a file elsewhere. Changes
apply to agents started afterwards, so restart the server after editing it.

**`BOOTAGENTS_WEB_CONTACT`** (optional) is what the web roles tell the sites they read about who runs them: a page address or an email, no
brackets, at most 120 characters. Some sites, Wikipedia for one, answer `403 Please respect our robot policy` to a client that gives no
contact (checked: the same request with a contact in the User-Agent is answered with the page). Nothing is sent unless you set it, and
it is only ever sent as part of the User-Agent of web requests. A site that asks the visitor to prove they are not a robot (Michelin
Guide, Visit Oslo, anything behind a "Just a moment..." page) cannot be read by these roles at all, and they do not try to get round it.

**`BOOTAGENTS_IDLE_SECONDS`** (default 300), **`BOOTAGENTS_QUEUE_SECONDS`** (default 600) and
**`BOOTAGENTS_LOST_SECONDS`** (default 15) are how long an unused sub-agent process is kept, how long a request may wait
for its task and how long a silent sub-agent is given before it is looked into (see [Concurrency](#concurrency)).

**`BOOTAGENTS_SERVICE_ID`** names the service this stack runs for (letters, digits and `. _ : @ / -`, at most 64
characters; anything else is ignored). It follows a task through every message between the agents: the task going down
(also to each sub-agent, and the human's answers), and the log lines, questions, result and failure coming back all carry
it in their metadata. A task is handled under the id of the message that brought it, else the id of the agent's own
environment, so one agent can serve callers of several services and each gets its own id back. The page's session
stores it under a top-level `settings` tag (see [The session](#the-session)).

### From the web page

```powershell
bootagents-server
```

While you are changing the code, start it with `--reload`: it watches the `.py` and `.md` files under `src/` (`bootagents`, `client`, `functions`,
`handlers`, `skills`) and, a moment after you save, stops everything it started and starts it again on the same ports. A start that fails
(a syntax error, say) or a process that dies is reported and the server starts again on the next save. A running task is lost on a restart
(the session file keeps what had happened). Changes to the page itself (`src/client/webui`) need no restart, only a reload of the browser tab, and
your own skills (`works/skills`) are picked up without one. It is for development, not for the packaged exe.

```powershell
bootagents-server --reload
```

By default the agents use the offline stand-in. To use real Claude, put the key and model in a `.env` file (see
[Settings](#settings)). This starts the page, the lead agent and the context agent and keeps running (Ctrl+C stops
everything it started). Open http://127.0.0.1:9000, then:

1. Pick an agent in the list (the lead by default; any other top-level agent you start, such as `bootagents-dummy` or
   `bootagents-worker <role> <port>`, appears there too). The line beside the list shows the input it takes and the
   output it returns.
2. Write the task and press **Send**.
3. The task appears in the **Session** section as one card, newest first: the input you sent, the log of the run (the
   agent's log lines stream in as it works, sub-agents included) and, when it ends, the result or the reason it failed.
   If an agent asks a question, it is in the log with an answer box (press Enter or **Answer**), and your answer is
   logged too. Between the input and the log the card shows the task's **context**: a short summary of where it stands,
   rewritten after each step (see below).

A banner at the top of the page says which mode the agents you can send to are in: yellow "OFFLINE stand-in" (they reply
with canned text, because there was no `LLM_KEY` in `.env` when they started) or green "LIVE Claude" with the model.

Below that is the agent tree, with each agent's status and recent log lines.

#### The session

The session is JSON with a `settings` tag (what it was made under: `service_id`, the `BOOTAGENTS_SERVICE_ID` of the
stack, or `null`, and the `skillset`: a snapshot of the rules, see [Skillsets](#skillsets)) and an array of steps. Every task adds an input, a log and a result step that share one
`task_id`, so a task is always a group, plus a `context` step for each step that was summarized:

```json
{"name": "Weekly review", "settings": {"service_id": "shop-7", "skillset": {"name": "default", "policy": {"...": "..."}, "user_skills": {}}}, "steps": [
  {"type": "input",  "task_id": "059b546b497a", "role": "critic", "at": 1765800000.1, "text": "suggest which database to pick"},
  {"type": "log",    "task_id": "059b546b497a", "role": "critic", "lines": [
      {"at": 1765800000.4, "kind": "log",      "text": "[critic] started task d16afed6: ..."},
      {"at": 1765800001.0, "kind": "question", "text": "Any constraints or preferences ...?"},
      {"at": 1765800009.2, "kind": "answer",   "text": "it must be free"}]},
  {"type": "context", "task_id": "059b546b497a", "role": "context", "at": 1765800009.9, "after": "answer",
   "text": "Goal: suggest which database to pick. Latest: the human answered: it must be free"},
  {"type": "result", "task_id": "059b546b497a", "role": "critic", "at": 1765800011.5, "ok": true, "secs": 11.4,
   "text": "...", "agent_task_id": "d16afed6..."}
]}
```

The input and an empty log are added when you press Send, log lines, questions and answers are appended as the run goes
on, and the result is added when it ends (a failure is a result with `"ok": false` and the reason as its text). The array
is in time order, so tasks that run at the same time are mixed: group by `task_id`. `task_id` is the page's id for the
task; `agent_task_id` is the id the agent gave it.

A task sent with **debug** also has a step `{"type": "debug", "task_id", "role", "records": [...]}` (see
[Debug records](#debug-records); the page is given only how many there are, and asks for them on the Debug page), and one sent
with guardrails keeps them on its input step.

**Context.** After each step of a task, that is when it is sent, when the agent asks a question, when you answer and
when the run ends, the page asks the **context agent** (`bootagents-context`, port 9500, started by `bootagents-server`)
for a summary and adds it as a `context` step; `after` says which step it follows (`input`, `question`, `answer` or
`result`). The agent is given the goal (your task), the context it wrote last, the log lines since then and what just
happened, so each summary updates the one before. With Claude it is a real summary of under 120 words; offline it is the
goal plus the latest event. Summaries are written in the background, one at a time per task, so they can arrive a moment
after the step (even after the result). If the context agent is not running no summaries are added and nothing else
changes; the page says whether it is. The context agent never asks you a question.

**Follow-up tasks.** Everything in the session is one conversation. When you send a task, the agent is also told what
came before: the newest context summary and the last five completed tasks with their results (long results are cut, the
oldest are dropped first). So after "list five cities", the task "give it as CSV" arrives with the list. This reaches
agents that use Claude (the lead, workers); plain agents and the offline stand-in work from the task text only, and the
session still shows just what you typed. A lead's sub-agents get only the task the lead writes for them. **new session**
starts a new conversation with nothing before it. Under the task box, **send with context** turns this off for one
task (untick it and the agent gets the task alone), and **earlier tasks** is how many completed tasks go along, 0 to 20 (default 5;
0 sends only the summary). Both are remembered in the browser. The same two options are `context` and `history` in the body of
`POST /api/tasks`.

The session has a name and is saved as `<name>.json` in the `sessions` folder of the **work area**, after every change. The
work area is the folder in `BOOTAGENTS_WORKS` (in `.env`; a relative path is from the project root; default `works`), so
by default `works/sessions/<name>.json`; the folder is created when the first task is saved. (The sql roles' databases
are in the work area itself, `works/`.) A new session is named from the time (`session-2026-12-15-153045`). A restarted server
goes on in the session that was written last, with its skillset, and the **Sessions** page opens any other saved one.
Change the name in the box above the cards (the saved file is renamed; a name that is already saved is refused), and
**new session** starts an empty one while the saved one stays in `works/sessions` (a task still running when you press it
finishes into the old session). Names are letters, digits, spaces, `.`, `-` and `_`, up to 80 characters. **.md** and
**.json** download the session (the Markdown quotes every entry, so an agent's text cannot break its structure). Files
that came with results are beside it, in the folder `<name>.files` (renamed with the session); the downloads of the session
list them but do not contain them.
The page shows where the file is saved.

The run state (the answer box, the agent tree) lives in memory in the monitor process and is gone when the server stops,
and only the last 20 runs are kept; the saved session is what stays.

The page can make agents do work, so it only serves itself: requests must be addressed to `127.0.0.1:9000` or
`localhost:9000`, a request from another web site's page is refused, and a task can only be sent to a running
top-level agent, never to a sub-agent or an arbitrary port.

### MCP servers

**System > MCP** (`/mcp`) asks an MCP server what it offers: its name, instructions and tools with their arguments. It calls no
tool. **Save server** keeps the definition in `works/mcp/<name>.json`: the address, the key's `@name`, the mode (`client`, or
`api` with read tools only) and the tool texts as you saw them, each marked by you as `read`, `write` or not offered. Opening a
saved server and reading it again shows which tools are new, changed (their mark is cleared) or gone. A server that takes
no key is saved without one.
A server on the
internet needs an `https` address. Because the agent makes the call itself, a server on this computer or your network works
too, also over plain `http` (there a key travels unencrypted). Link-local addresses are refused. `api` mode, where the Claude
API makes the call, needs a public address. A key goes in `.env` under a name ending in `_mcp_key` (such as `github_mcp_key=...`) and is written on the page as
`@github_mcp_key`; it is sent to that host only, as `Authorization: Bearer` or in the header you name. Current (2026-07-28)
and older Streamable HTTP servers are read; OAuth and the older HTTP+SSE transport are not supported.

**Letting a role use a server.** An `llm` or `loop` skill names the server and the tools, one line per server:

```
mcp.github: search_issues, get_issue
```

or tick them under **MCP tools** on the Skills page. The model then has the tools `github__search_issues` and
`github__get_issue`, with the descriptions as you saved them, and its agent makes the call itself (no sub-agent). Only tools
marked `read` or `write` can be named (see below for `write`). A role that names a server with a key needs that key and
refuses its tasks without it. A skillset can refuse the tools by name, or give a role of its own fewer of them with `tools`, but cannot point the key at
another value. What a server returns is marked as outside data; files are attached, links are not fetched. `api` mode is not
built yet. Some public servers refuse a call that carries a key: save those without one.

**Tools that change data** (marked `write`). Before each call the agent stops and asks you, showing the server, the tool and
every argument as it will be sent (characters you cannot see are written as codes). The question comes up wherever you sent
the task: on the monitor's task card, or in the console. Only `yes` (or `y`) makes the call; any other answer stops it and is
given to the model, so you can say what to change and it will ask again. One approval covers one call. A call whose arguments
are too long to show whole (over 8,000 characters) is refused. If a call fails after you approved it, the change may or may
not have been made. As with every question, the answer is only as trustworthy as your computer: the agents listen on
`127.0.0.1` without a password.

### From the console

```powershell
bootagents-demo "Compare SQLite, Postgres and DuckDB, and suggest which to pick."
```

`bootagents-demo` starts the monitor and the lead, sends one request, prints the log and the answer, and stops them
again. The individual runnables can also be started with `bootagents-lead`, `bootagents-dummy`, `bootagents-monitor` and
`bootagents-worker <role> <port>`, and a task sent to a running one with `bootagents-send` (below).

Without an API key the demo uses an offline stand-in. To see nested sub-agents offline, put a delegation marker in the
request; any loop agent will start one generalist per part, and `role -> task` picks a catalog role, including plain
agents that need no LLM at all:

```powershell
bootagents-demo "Review the draft and then polish it [delegate: check facts | check tone]"
bootagents-demo "Review the notes and then record one [delegate: note_keeper -> call the dentist | word_counter -> One two three. Four five!]"
```

An LLM agent can be made to call a tool offline with `[use: tool_name {"json": "args"}]` in its task.

### Talking to a single agent

`bootagents-send` sends one task to an agent that is already running and prints its result, so you can try any agent on
its own. Start the agent in one terminal and send to its port from another:

```powershell
bootagents-dummy                                   # terminal 1: the dummy agent, port 9400
```

```powershell
bootagents-send 9400 "hello from the console"      # terminal 2
```

```powershell
bootagents-worker note_keeper 9450                 # any role, on a port you choose (terminal 1)
bootagents-send 9450 "call the dentist"            # terminal 2
bootagents-send 9450 -q "buy milk"                 # -q hides the agent's log lines
bootagents-send lead -o out "the cities as a CSV file"   # -o saves the attached files in a folder
"some text" | bootagents-send 9400                 # the task can come from stdin
bootagents-send http://127.0.0.1:9400 "hi"         # or give a full URL
bootagents-send lead --debug "compare two databases"      # writes what every agent did to debug-<time>.jsonl
bootagents-send lead --read-only --max-agents 2 --deny-tool web_fetch "tidy the notes"    # guardrails for this task
```

The agent's log lines go to stderr and only the result goes to stdout, so the output can be piped. If the agent asks a
question, it is shown and your answer is read from the terminal. The exit code is 0 when the task completed, 1 when it
failed and 2 when no agent is answering on that port. A plain agent needs its exact input format (see `SKILLS.md`),
for example `bootagents-send note_editor '{"id": 1, "text": "new text"}'` for a running `note_editor`.

### The path of a sent task

A task goes from the browser to the **page process**, and from there to the agent you picked (the lead is preselected).
The browser never talks to an agent itself.

```mermaid
flowchart LR
    browser["<b>Browser</b><br/>app.js, api.js"] -->|"POST /api/tasks"| api["<b>Page process</b><br/>clientapi.py, runs.py"]
    api -->|"A2A, serve.send_task"| agent["<b>The agent</b><br/>serve.py, agent.py"]
    agent -->|"A2A, one per sub-task"| subs["<b>Sub-agents</b>"]
    api -.->|"summary of each step"| context["<b>context agent</b>"]
```

1. **The browser** ([api.js](src/client/webui/api.js), `sendTask`) posts the agent's port and your text to
   `POST /api/tasks`, with the send options: `context`, `history`, `debug` and `guardrails`.
2. **The API** ([clientapi.py](src/client/clientapi.py), `start_task`) refuses the request unless it comes from this page,
   the text and options are valid, the port belongs to a running top-level agent and the session's skillset allows its
   role. It then answers with the run's id at once, without waiting for the agent.
3. **The run** ([runs.py](src/client/runs.py), `Runs.start`) adds the task to the session and, in the background, calls
   `send_task` ([serve.py](src/functions/serve.py)) for the agent at `http://127.0.0.1:<port>`. The message is your text.
   What came before in the session, the service id, the skillset and the task request travel beside it, in the message
   metadata.
4. **The agent** receives it on its A2A server (`serve` in `serve.py`). A new task goes straight on; a later message for
   a task that is still running waits its turn, unless it answers the open question. `Agent.execute`
   ([agent.py](src/functions/core/agent.py)) checks that it may run the task, `work()` does it (the lead may start
   sub-agents and send them tasks of their own) and `finish` returns one result.
5. **On the way back** the agent streams its log lines, and `Runs.drive` puts them in the run and the session. Nothing is
   pushed to the browser: the Tasks page reads `GET /api/session` and `GET /api/tasks` every second.
6. **A question** pauses the task. The run waits in the state `asking`, the page shows an answer box and
   `POST /api/tasks/<id>/answer` sends your reply to the same task, naming the question it answers.

The console takes a shorter way: `bootagents-send` and `bootagents-demo` call `send_task` themselves, so there is no
session, no earlier context and no skillset from the page. What the messages hold is described in
[AGENT_INTERFACES.md](AGENT_INTERFACES.md).

## Agent skill catalog

`src/skills/` describes the general function of each role. A loop agent sees the catalog (what each role does, its
kind, **which runnable it starts**, when to use it, when to avoid it) and may only pick roles from it, so its
suggestions for which sub-agents to run stay within what exists. The planner is told which roles are plain Python
functions with no LLM, so it can use them for data work. Each LLM agent then runs under its own skill file's
instructions.

Every skill names the code to run for its role in `runnable: module.path:Class`, for example
`bootagents.worker:Worker` (the standard agent, which then builds a plain, LLM or loop agent from the role's `kind`),
`bootagents.lead:Lead` or `bootagents.dummy:Dummy`. When a loop agent spawns a role it resolves that class
(`LoopAgent.runnable_for`) and starts it as `python -m <module> <role> <port> ...`, so a role can be backed by any
runnable that takes the standard arguments. Unknown roles fall back to `generalist`, and so to its runnable.

Built-in roles:

| kind | roles |
|---|---|
| loop | `lead` (the root agent, never a sub-agent), `generalist` (the fallback for unknown roles) |
| repeat | `refine` |
| llm | `researcher`, `analyst`, `critic`, `summarizer`, `writer`, `coder`, `fact_checker`, `done_check`, `archivist` (uses the notes tools), `context` and `skillset_designer` (used by the web page, never sub-agents) |
| plain | `word_counter`, `json_check`, `note_finder`, `note_keeper`, `note_editor`, `credential_check`, `dummy` (echoes its task) |
| sql | `sql` |
| web | `web_reader`, `web_researcher`, `site_searcher` |
| api, files | `api_reader`, `file_reader` (offered only once they are set up) |

To add a role, drop a new `<name>.md` into `src/skills/`: frontmatter with `name` (same as the file name),
`description`, `use_when`, `avoid_when`, `asks_user` (one of three fixed texts: `never`, `only if essential information is
missing`, `only if it is unclear which item is meant`), `runnable`, `input` and `output`, plus optionally `kind`,
`handler` (plain agents), `tools` (llm and loop agents) and `worker`, `check` and `max_rounds` (repeat agents), then the
agent's instructions as the body.

`input` and `output` say what format the role takes and returns, for example `output: a JSON object {"words",
"sentences", "longest_word"}.` The planner reads them to write the right task and to know how to use the result. A plain
agent's exact input format is also derived from its handler's schema and shown beside `input`, and an LLM agent is told
its `output` format in its own prompt so its answer follows it. A test runs each plain skill's handler and checks that
every field it returns is named in `output`.
### Properties and credentials

Every agent class declares which **skill**, **setting** and **credential** properties it needs and accepts, with the defaults, in
one hierarchy that mirrors the classes (`src/functions/properties.py`). Nothing outside it can be set: a skill file with another
key is rejected, an overlay may only narrow or point what its kind allows, and a running agent refuses a role its class does not
support. [PROPERTIES.md](PROPERTIES.md) is the generated description (`python -m skills --properties PROPERTIES.md`); the
Workers page shows the same per class.

### Minimum requirements per agent type

Each kind of agent has a minimum a skill must say (`functions/requirements.py`, one table per kind), and the form on the Skills
page marks it:

| kind | a skill of this kind must also have |
|---|---|
| all | `name`, `description`, `use_when`, `avoid_when`, `asks_user`, `runnable`, `input`, `output`, and instructions |
| plain | `handler`: a function registered with `@tool` (and no `tools`) |
| llm, loop | nothing more (`tools` and `credentials` are optional; the tools must exist) |
| repeat | `worker` and `check`: roles that exist and are not repeat roles |
| web | `sites` (`*` or domains); `search` and `max_requests` are optional |
| sql | exactly one of `database` (a SQLite file in the work area) or `connection` (see below) |

A skill that lacks them is refused with **all** the missing pieces in one message. A `sql` skill does not carry a connection
string, which has a password in it: `connection: @orders_db` refers to a value, and the string `sqlite:///orders.sqlite` (a relative
file is in the work area) is `ORDERS_DB` in `.env`. Only SQLite is supported for now; any other scheme is
refused, without echoing the value.

What an agent needs where it runs is checked again when it starts. A problem is an **error** if the role cannot do its job (a
sql role without its connection credential, a handler that does not import, a repeat role whose worker is gone) or a
**warning** if one call will fail (the brave key of a web search). An agent with an error shows *not ready* with the reason on the
Agents page (`ready` and `problems` in its registry entry) and refuses tasks with that reason. A loop agent does not offer such
roles to the planner (it is told they cannot be used and why) and refuses to start them. A skillset can also starve a role: when it
refuses the credential a role cannot work without, the role is unusable under it, and the Skillsets page says so when you save
(and which tools it takes from the roles it allows).

### Skills of your own

Besides the skills in `src/skills/`, the catalog takes roles you add yourself, as files in `works/skills/<name>.md` (the same
format; the **Skills** page has a form that writes them, and a file dropped into the folder is used within a second, no restart).
A skill of yours cannot bring code, so it can only combine what exists: its `runnable` is one a built-in role uses, a plain
skill's `handler` and a skill's `tools` are functions already registered with `@tool` in `src/handlers/`, a `web` or `sql` skill
runs in the executable of its kind, and the name must be lowercase letters, digits and `_`, not a built-in role's (a file cannot
replace `lead` or `researcher`) and not ending in `_` and a number. A file that breaks a rule is skipped and listed, with the
reason, at the top of the Skills page, and never stops an agent from starting. `SKILLS.md` stays about the built-in roles.
The form also takes the role's [guardrails](#guardrails): read only, no network, and its own limits of time, tokens, steps and
sub-agents.

### Skillsets

A **skillset** is a document that follows a session and says which roles, tools and credentials its agents may use, and some limits.
It only narrows what the catalog offers; it grants nothing. It is stored as a **JSON file** in `works/skillsets/<name>.json` (the
**Skillsets** page writes them; the built-in `default` allows everything and cannot be changed) and can be shown and exchanged in two
forms, JSON and Markdown (below). Files in the older form, `works/skillsets/<name>.md`, are still read (the list marks them) and are
replaced by a `.json` file the next time they are saved. The **Markdown** form, which is also what you can write by hand and import:

```
---
name: readonly-research
description: Reads and researches, never writes.
roles: researcher, critic, generalist
deny_roles: coder
deny_tools: note_add, note_edit
credentials: none
max_depth: 1
max_agents: 6
max_children: 3
max_tokens: 50000
---
Research only. Cite a source for every claim.
```

`roles`, `tools` and `credentials` say what is allowed (`*` or no line: everything the catalog has; `none`: nothing), the `deny_`
lists refuse even what is allowed. `max_depth` is the levels of sub-agents below the root (0: none), `max_agents` the sub-agents
for the whole request, `max_children` the sub-agents of one spawn call and `max_tokens` what one agent may spend, its sub-agents
counted as they report. The text after the frontmatter is added to the planner's prompt. A line is `key: value`, there are no comments.

A session has one skillset, chosen with the select beside "new session" (or `POST /api/session/new {"skillset": ...}`) and
changeable only until its first task. The session keeps a **snapshot** of the rules (`settings.skillset`), so editing or deleting
the file later never changes a session that already ran. The rules are enforced, not suggested, in four places:

1. **What the planner sees:** the `spawn_subagents` tool only offers the allowed roles, the prompt lists only those, and the
   skillset's text is added to it.
2. **Spawning:** a request for a role that is not allowed is refused (an unknown role name, which would fall back to
   `generalist`, counts as that role), and `max_depth`, `max_children` and `max_agents` cap the tree.
3. **Every agent checks for itself:** the rules travel with each task in the `skillset` message metadata and on to every
   sub-agent's task, and the agent that receives them refuses a role they do not allow (messages are not authenticated on
   127.0.0.1, so a sender is not trusted to have checked). Roles that never run as sub-agents (`lead`, `context`) are entry
   points you pick yourself and are not governed by the roles lists.
4. **Tools, credentials and tokens:** a tool that is not allowed is neither offered to the model nor run if the model names it, a
   credential that is not allowed is not handed down, and an agent stops before a model call once it has used `max_tokens`.

A skillset that does not parse fails the task; it never means "everything". To apply one to the whole stack, set
`BOOTAGENTS_SKILLSET` in `.env` (new sessions start under it and every agent applies it besides the task's own: what both allow).

#### The Skillsets pages: suggest, edit, run, saved list

The pages are grouped in four menu sections (Work, Skillsets, Roles, System) with the pages of a section as tabs. **Skillsets** (`/skillsets`) is the
clean working page: *1. Suggest* (draft from a description), *2. Edit* (`?name=<skillset>` opens a saved one) and *3. Use*, a link to the **Tasks** page
with the skillset picked. The Tasks page has the session on top (its id, the skillset it stores, **new session**), the send form, the live status of
the agents and the tasks; **Sessions** (`/sessions`) lists the saved sessions to open and go on in (refused while a task of the current session
is running). Clicking a role name in a log line or the agent list shows that role's rules; "view session" shows the session as Markdown or JSON, to copy or download. The monitor goes on in the session that was last open (with its skillset) when it is restarted; **Saved skillsets** (`/saved-skillsets`) lists the skillsets there are, with a filter, links to edit or run each and the downloads;
**Run** (`/run?id=<task id>`, without an id the newest run of the session) is where a run opens: live log, an agent's question to answer,
the result and its tokens, and the session's `.md`/`.json`.

- **Three views of one skillset.** The editor has tabs: the **Form**, the **JSON** document (what is stored: `format`, `name`,
  `description`, the `roles`/`tools`/`credentials` lists with `null` for "everything", the `deny_` lists, the limits and `text`) and the
  **Markdown** document (the frontmatter form above). The JSON and Markdown views show what a save would write, rendered by the
  server from the form; edit one, press **Apply to form** (the server reads it, nothing is saved) and review it, **Undo my edits**,
  **Copy** or **Download**. **Save** is held back while a view has edits that were not applied.
- **Downloads.** Every skillset in the list has a `JSON` and a `.md` link (`GET /api/skillsets/<name>/json` and `/md`, with
  `?download=1` for a file), and **Download all (JSON)** gives `{"format": 1, "skillsets": [...]}` (`GET /api/skillset-export`).
- **Import.** **Import a file...** reads a JSON or a Markdown document into the form (`POST /api/skillset-import`); nothing is saved
  until you press Save.
- **No secret is in any of them**: a secret property holds `@name`, the name of a value in `.env`, never a value.
- **Draft from a description.** Describe what sessions are for ("a read-only research assistant that looks things up on the web and
  summarizes, and never changes any data") and **Suggest a skillset** asks the `skillset_designer` role (`POST /api/skillset-draft`).
  It is given the whole catalog (every role with what it is for, whether it can **change data**, its tools, credentials and the sites
  it reads), the tools, credentials and limits, and proposes the few roles the purpose needs (least privilege: no role that can change
  data unless asked, no credential no allowed role uses), the limits, rules for the planner and an explanation. What it answers is
  cleaned (names that do not exist are dropped and said so, numbers are clamped, the name is made a free one) and checked like a
  hand-made file; the page puts it in the form, unsaved, with what it can change and what to check. The description and the catalog of
  roles go to the model, never a secret value; without an API key a rule-based stand-in drafts from the words of the description.

#### Roles in a skillset

A skillset can hold **roles of its own**, each an **overlay** of a standard role: the name of the role it is based on and only
what differs. An overlay is a *subset* of its standard role. It can be given its own name and texts, keep fewer of its tools,
read fewer sites or tables, have lower limits, and be **pointed** at its own database, API address or token. It can never change
the kind, the code or the instructions, and never do more than the standard role. So one skillset can hold several roles based on
the same one: two databases, five APIs.

```json
"overlays": [
  {"name": "crm_api", "role": "web_reader", "description": "Reads the CRM",
   "endpoint": "https://api.crm.example/v2", "notes": "GET /users lists the users."},
  {"name": "shop_api", "role": "web_reader", "description": "Reads the stock",
   "endpoint": "https://api.shop.example/", "auth_header": "X-API-Key"},
  {"name": "orders_db", "role": "sql", "description": "Reads the orders",
   "database": "orders.db", "table": ["orders"], "tools": ["sql_describe", "sql_select"]}
]
```

In the Markdown form each is a `=== overlay ===` line followed by the same properties as a `---` block, and the notes as its
body. On the Skillsets page: **Add an API**, **Add a database**, or the **+ own** button on a ticked role.

What an overlay may set depends on the kind of its standard role; [PROPERTIES.md](PROPERTIES.md) is the full table (generated
from the code). In short:

| standard role | may set |
|---|---|
| any | `name`, `description` (required), `use_when`, `avoid_when`, `notes`, `credentials` (fewer), `params` |
| llm, loop | `tools` (fewer), `llm_model`, `llm_key` |
| repeat | `max_rounds` (fewer) |
| sql | `tools` (fewer), `database` or `connection`, `table` (fewer), `llm_model`, `llm_key` |
| web | `tools`, `sites`, `max_requests` (fewer), `endpoint`, `auth_header`, `auth_token`, `llm_model`, `llm_key` |

An empty property means "as the standard role". `notes` are added after the standard instructions. A role a skillset defines is
**allowed by it** (`deny_roles` still refuses it), may be started by the planner like any role, and is not a top-level target of
the Tasks form (those are running processes). At most 25 per skillset.

**The token of an API.** A role with an `endpoint` reads that exact host only, and sends it the role's `auth_token` when one is
held. Each role has its own: `CRM_API_AUTH_TOKEN` in `.env` for a role `crm_api`, unless the role names another value
(`"auth_token": "@crm_key"`). Type the value on the Setup page; it is never in the role.

**Importing a skillset** lists what each of its roles reaches (address, database, the values it uses), so check that before saving
one somebody else wrote.

**Definitions never travel in a message** (messages on 127.0.0.1 are unauthenticated: a sender could otherwise point a role at
an address of its choice). A task carries the policy with `embedded_names` only; the top-level agent reads the definitions from
the skillset's file at intake and holds them for that task (`skills.use_embedded`, a per-task view like the vault's), and each
sub-agent is handed, by its parent, only the ones it can need (its own; a loop role gets all of them) as one more line on its
stdin (`--skills-stdin`, after the credentials) before it builds its agent. A session's snapshot keeps a hash of each role, so a
later edit shows. A skillset whose roles are not valid cannot be saved, and a task under one that no longer defines a role it
names fails instead of running without it.

A skillset saved with the earlier full role copies (`skills`, `=== skill ===`) is refused with a message saying to define
overlays instead.

#### Values in a skillset

A skillset's `values` set a property **for every role that has it**, over the role's own: the model and its key, limits, what a
role works on and the parameters of roles. In the JSON document and in the Markdown form:

```json
"values": {"llm_model": "@cheap_model", "llm_key": "@llm_key_sales", "max_requests": 5, "authkey": "@team_key"}
```

```
value.llm_model: @cheap_model
```

On the Skillsets page they are under **Shared values**; `llm_model` and `llm_key` are always shown, greyed with what is
inherited. `auth_token`, `endpoint`, `auth_header`, names, tools, kinds and code cannot be shared values. A shared value never
widens a role: of two limits the lower counts, and a site or table outside a role's own list is refused when the skillset is
saved.

Only the **names** of the properties travel with a task (`value_names`); the agent reads the values from the skillset's file
when the task arrives, and the values they refer to from `.env`. If a value the task names is gone from the file the task
fails, because it may have been a restriction. What `BOOTAGENTS_SKILLSET` sets cannot be changed by a task's skillset (of two
limits the lower counts).

A skillset saved by an earlier version with `secrets` or `params` is refused with a message saying what to do: put the values in
`.env` and refer to them as `@name`.

### Agent interfaces

[AGENT_INTERFACES.md](AGENT_INTERFACES.md) documents how to talk to any agent (the A2A messages, states, results and
registry entry), how an agent process is started, what the plain, LLM, loop, repeat, sql and web types each do and need, and how to write a
new agent or reuse this code in another project.

### The skills document

[SKILLS.md](SKILLS.md) is the overall skills document, written for a planning LLM (or a person) to read and use to plan
a task. It explains how the kinds of agent run, the spawn limits, rules for planning, a quick-pick table of every
role with the input it needs and the output it returns, and a section per role (what it does, runnable, input, output,
tools, use/avoid/asks). It is generated from the skill files, including each plain agent's exact input format from its
handler's schema, so it cannot drift:

```powershell
python -m skills                      # print it
python -m skills --write SKILLS.md    # refresh the checked-in copy after changing a skill
```

A test fails while `SKILLS.md` is out of date. Give it to any LLM as planning context; the loop agents' own prompt uses
the compact version of the same catalog.

## Test

```powershell
pytest
```

These check the code, offline. The parts everything else rests on (parallel tasks, the line of requests, kept
sub-agent processes) are also tested with real processes and every step under a time limit, so that a hang is a failure:

```powershell
python -m evals.pool_live --offline
```

```powershell
python -m evals.pool_live --runs 3
```

The first is free and is part of `pytest`; the second uses the real model and costs tokens. Both write a report to
`works/evals/pool-<time>/`.

How well the AI does each role's job is measured by the eval rig, run by hand with the real
model (`python -m evals`): see [EVALUATION.md](EVALUATION.md) for the plan and [evals/README.md](evals/README.md) for the commands.

## Project layout

```
pyproject.toml
src/bootagents/     the agent runnables and the server launcher (lead, worker, dummy, context, server: each can be started as its own process)
    worker.py       The standard agent: python -m bootagents.worker <role> <port> [--depth N --budget N --parent-port P]
    web_worker.py   The same for web roles (kind: web), which run in their own executable (bootagents-web)
    sql_worker.py   The same for sql roles (kind: sql), which run in their own executable (bootagents-sql)
    lead.py         The root agent (prefers port 9300): a Worker that runs under the 'lead' skill
    context.py      The context agent (prefers port 9500): an LLM agent that writes the running summary of a task, after each step
    dummy.py        A dummy top-level plain agent (prefers port 9400): a PlainAgent that echoes its task, with no LLM
    server.py       bootagents-server: starts the page and the lead and keeps running, for use from the page
src/client/         the human's side: the web page and the console clients (monitor, send, demo are runnables too)
    send.py         bootagents-send: sends one task to a running agent and prints the result (you, from the console)
    demo.py         Starts monitor + lead, sends one request, prints the log, answers questions from the terminal
    monitor.py      The web page, http://127.0.0.1:9000: agent tree with recent log lines, and a form to send a task
    clientapi.py    The JSON API under /api that serves the page (monitor.py serves the page's files and runs the process)
    API.md          That API documented: every call, what it takes and answers
    runs.py         Runs: tasks sent from the web page, with their logs, questions and results held in memory
    webui/          the monitor's pages (tasks, agents, roles, skillsets, sessions, setup, ...) as plain static files, with a shared
                    top menu: html, css and ES modules (no build step); served by monitor.py
src/functions/      shared libraries (imported by the runnables, never started directly)
    core/           the core classes
        runnable.py     Runnable: the base class every runnable extends. Process basics: context flags (depth,
                        budget, parent port), log buffer, start/stop child processes, parent watch (plus run, main, popen)
        agent.py        Agent(Runnable): the A2A lifecycle (intake, run, finish), plus Job, Done, Pause, Result
        plain_agent.py  PlainAgent(Agent): base class of plain agents (runs a Python function, no LLM)
        llm_agent.py    LLMAgent(Agent): base class of LLM agents (an LLM conversation with tools)
        loop_agent.py   LoopAgent(LLMAgent): base class of loop agents (can also start sub-agents)
        repeat_agent.py RepeatAgent(LoopAgent): base class of repeat agents (a worker role until a checker role says done)
        sql_agent.py    SQLAgent(LLMAgent): base class of sql agents (tools generated from the tables a skill describes)
        web_agent.py    WebAgent(LLMAgent): base class of web agents (read-only tools to read pages and search)
        connector_agent.py ConnectorAgent(PlainAgent): base class of the connectors (one call to one outside system)
        api_agent.py    APIAgent(ConnectorAgent): calls one configured HTTP API
        file_agent.py   FileStoreAgent(ConnectorAgent): reads one configured folder or share
    connectors.py   What the connectors share: the form of a task, the untrusted-data warning
    api.py          An API's operations, the address built from them, authentication and the call
    stores.py       FileStore and FolderStore: list, find and read, never outside the folder
    results.py      What an agent returns: the text's media type, attachments, their limits, the wire form
    web.py          The locked-down fetcher (public addresses only, site list, robots.txt), the page parser and the web tools
    sql.py          The general SQL interface (`SqlInterface`, `SQLite`) and the six typed tools built over it
    ports.py        Ports without a port authority: bind, announce, pid check (see "Ports")
    tools.py        Registry of Python functions agents can run: as a plain agent's handler or an LLM tool
    task.py         The task contract (Task, log format, caller id in message metadata) and the spawn limits
    request.py      The task request: what the sender asks of every agent of a task (debug, guardrails)
    guards.py       Guardrails as values: checked, combined (only ever tighter), and what they refuse
    trace.py        The records of what an agent was given, did and answered: debug records and BOOTAGENTS_TRACE
    env.py          Loads settings (API key, model, ...) from a .env file when the package is imported
    llm.py          chat(): one model turn with tools. Claude if LLM_KEY is in .env, else offline stand-in
    serve.py        Hosts an AgentExecutor as an A2A server; client helpers (connect, consume)
    session.py     Session: the page's JSON session of input/log/result steps per task, saved by name in works/sessions
    registry.py     Where running agents advertise themselves (override with A2A_REGISTRY)
src/handlers/       your Python functions (examples: a SQLite notes database, a word counter), registered as tools
src/skills/         agent skill catalog: one <role>.md per agent role (see below)
SKILLS.md           the generated skills document for planning: roles, inputs, limits, planning rules
evals/              the eval rig: how well each role does its job, run by hand with the real model
tests/
```
