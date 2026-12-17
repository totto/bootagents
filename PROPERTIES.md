# Properties and credentials of the agent classes

Generated from `src/functions/properties.py` by `python -m skills --properties PROPERTIES.md`. Do not edit it by hand.

Every agent class declares what it **needs**, what it **accepts** and the **defaults**. A class has everything of the
class above it. Nothing outside the declaration can be set: not in a skill file, not by a role of a skillset, and a
running agent refuses a role that sets a property its class does not declare.

## The hierarchy

```
Agent           properties: name, description, use_when, avoid_when, asks_user, runnable, input, output, kind, returns, spawnable, param, max_seconds; credentials: credentials
  Plain         properties: handler, read_only, no_network
    Connector   properties: endpoint, auth, max_bytes; credentials: auth_token; not: handler
      API       properties: operations, auth_name, auth_user
      FileStore properties: store, files, operations; not: auth, auth_token
  LLM           properties: tools, mcp, llm_model, max_result_tokens, max_tokens, max_steps, read_only, no_network; credentials: llm_key
    Loop        properties: max_depth, max_children, max_agents
      Repeat    properties: worker, check, max_rounds; not: tools, mcp, llm_model, llm_key, max_result_tokens, max_steps
    SQL         properties: database, table; credentials: connection; not: mcp
    Web         properties: sites, search, max_requests, endpoint, auth_header; credentials: auth_token; not: mcp
```

## The three groups

| Group | What it is | What may be written |
|---|---|---|
| skill | what the role is and can do: texts, code, tools | a literal; in a skillset also `@name` |
| setting | what can be configured: limits, what it works on, its parameters | a literal or `@name` |
| credential | **secret** | only `@name` |

`@name` is a value in `.env`.

## Where a property's value comes from

Five levels; **the highest one that sets a property wins**.

```
level 4   skillset role      a role of the skillset's own (`overlays`)
level 3   skillset values    `values`: shared by every role that has the property
level 2   standard role      its skill file
level 1   class default      hardcoded below
level 0   .env               what `@name` refers to
```

- A level may write a literal or `@name`; a credential only `@name`.
- **Shared** properties (the column below, and every role parameter) may be set in `values`; the others only per role.
- A shared value never widens a role: for a limit the lower number wins, and a site or table outside the role's own list
  is refused when the skillset is saved. `max_result_tokens` is a size, not a permission: the highest level that sets it
  wins, up or down.
- A name that is not in `.env` stops the role (it refuses its tasks), except the defaults `@llm_key` and `@llm_model`:
  without them the offline stand-in answers and the built-in model name is used.

## The guards

- `BOOTAGENTS_*` and `A2A_*` are settings of the program: no property may refer to them.
- A model key is named `llm_key...`, and only `llm_key` may refer to such a name.
- A property that is not a credential cannot refer to a name that a credential uses, or one ending in `_key`, `_token`,
  `_secret` or `_password`.
- A value never comes from a task, a message or a model, and a secret is never in a skill, a log or a page.

## What a skillset may do

| Word | Meaning |
|---|---|
| describe | give its own role a name and texts |
| narrow | less than the standard role has: fewer tools, fewer sites or tables, a lower limit |
| point | say which database, address, credential, model or parameter value it works with |
| (empty) | fixed: a skillset cannot set it (kind, code, instructions) |

Notes added by a skillset role follow the standard instructions; they never replace them.

## Guardrails

Guardrails are built into the agent classes. Four levels, **each only tighter** than the one before:

1. **the class**: fixed in code, nothing turns it off;
2. **the role**: properties in its skill file (`read_only: yes`, `max_tokens: 50000`, and `asks_user: never`);
3. **the skillset**: its limits, and its own roles narrowing a standard one;
4. **the task**: the guardrails sent with it (the task request), for that task only.

An agent hands what holds it on to every sub-agent it starts.

| Class | Always on | A role, skillset or task may tighten |
|---|---|---|
| Agent | runs only a role of the catalog that the skillset allows; credentials are removed from all it sends | `max_seconds`, `deny_roles` |
| Plain | its input is checked against the function's schema; a call times out | `read_only`, `no_network` |
| Connector | its address and key come from configuration only | `max_bytes` |
| API | GET only, no redirects, public addresses only | `operations`, `no_network` |
| FileStore | it only reads, inside its folder, and never gives key-like or hidden files | `operations`, `files` |
| LLM | its model calls only registered tools; a limit of model turns; at most 2 questions to the human; a call that changes data on an MCP server needs the human's yes; an answer that was cut off fails the task | `max_tokens`, `max_steps`, `no_questions`, `deny_tools`, `read_only`, `no_network` |
| Loop | depth 2, 4 sub-agents at a time, 12 in all | `max_depth`, `max_children`, `max_agents` |
| Repeat | at most 10 rounds | `max_rounds` |
| SQL | no delete, drop or raw SQL; values are bound and type-checked; each write is one transaction | `table` |
| Web | public addresses only; robots.txt, size, time and rate limits; it only reads | `sites`, `max_requests` |

A class has everything of the class above it. A kind that drops an inherited guardrail says why in `cannot`.

## Agent (every role)

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `name` | skill | yes |  | describe |  | the role's name, also its file name |
| `description` | skill | yes |  | describe |  | what the role is, in a line |
| `use_when` | skill | yes |  | describe |  | when the planner should pick it |
| `avoid_when` | skill | yes |  | describe |  | when it should not |
| `asks_user` | skill | yes |  |  |  | whether and when it asks the human: one of the fixed texts |
| `runnable` | skill | yes |  |  |  | module.path:Class that runs it |
| `input` | skill | yes |  |  |  | what the task must contain, and its format |
| `output` | skill | yes |  |  |  | the format of the result |
| `kind` | skill |  | `llm` |  |  | which agent class runs it |
| `returns` | skill |  | `text` |  |  | what its result is: text, or json (checked before it is sent; a result that is not JSON fails the task) |
| `credentials` | credential |  |  | narrow |  | names of extra credentials it holds |
| `spawnable` | skill |  | `yes` |  |  | no: the planner never picks it |
| `param.<name>` | setting |  |  | point | yes | its own settings, each declared as param.<name> |
| `max_seconds` | setting |  |  | narrow |  | guardrail: how long one task may take |

## Plain (kind `plain`)

Everything of Agent, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `handler` | skill | yes |  |  |  | module.path:function, registered with @tool |
| `read_only` | setting |  |  | narrow |  | guardrail (yes): nothing that changes data is offered or run |
| `no_network` | setting |  |  | narrow |  | guardrail (yes): no MCP server and no function that uses the network |

## Connector (the base of the classes below it)

Everything of Plain except `handler`, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `endpoint` | setting | yes |  | point |  | the address of the one system it reaches: an https address, or @name of a folder |
| `auth` | setting |  | `none` | point |  | none, bearer, header, query or basic |
| `auth_token` | credential |  | `@{role}_auth_token` | point |  | the token of the site or API it calls; each role has its own |
| `max_bytes` | setting |  | `2000000` | narrow | yes | the largest answer or file it reads, in bytes |

## API (kind `api`)

Everything of Connector, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `operations` | setting | yes |  | narrow |  | the calls it offers, each `operation.<name>: GET /path?x={x}` |
| `auth_name` | setting |  |  | point |  | the header or query parameter the key goes in (auth: header or query) |
| `auth_user` | setting |  |  | point |  | the user name of auth: basic |

## FileStore (kind `files`)

Everything of Connector except `auth`, `auth_token`, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `store` | skill |  | `folder` |  |  | what kind of file store it is: folder |
| `files` | setting |  | `*.txt, *.md, *.csv, *.tsv, *.json, *.xml, *.yaml, *.yml, *.log` | narrow |  | the files it reads: names or paths with wildcards, such as budget.csv or reports/*.csv |
| `operations` | setting |  | `list, find, read` | narrow |  | which of list, find and read it offers |

## LLM (kind `llm`)

Everything of Agent, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `tools` | skill |  |  | narrow |  | names of registered tools its model may call |
| `mcp` | skill |  |  |  |  | the tools of saved MCP servers it may call, one line per server: `mcp.<server>: tool, tool`; a skillset's role narrows them with `tools` |
| `llm_model` | setting |  | `@llm_model` | point | yes | the model it runs on |
| `llm_key` | credential |  | `@llm_key` | point | yes | the API key of that model; without one the offline stand-in answers |
| `max_result_tokens` | setting |  |  | point | yes | how long its result may be, in tokens (about 4 characters each): its model is told to compress to that and asked once more when it is longer; a result is never cut |
| `max_tokens` | setting |  |  | narrow |  | guardrail: the tokens one task may use, sub-agents included |
| `max_steps` | setting |  |  | narrow |  | guardrail: the model turns one task may take |
| `read_only` | setting |  |  | narrow |  | guardrail (yes): nothing that changes data is offered or run |
| `no_network` | setting |  |  | narrow |  | guardrail (yes): no MCP server and no function that uses the network |

## Loop (kind `loop`)

Everything of LLM, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `max_depth` | setting |  |  | narrow |  | guardrail: how deep its sub-agents may nest (0: none) |
| `max_children` | setting |  |  | narrow |  | guardrail: sub-agents it starts at a time |
| `max_agents` | setting |  |  | narrow |  | guardrail: sub-agents one task may start |

## Repeat (kind `repeat`)

Everything of Loop except `tools`, `mcp`, `llm_model`, `llm_key`, `max_result_tokens`, `max_steps`, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `worker` | skill | yes |  |  |  | the role that does the task each round |
| `check` | skill | yes |  |  |  | the role that says whether it is done |
| `max_rounds` | setting |  | `3` | narrow | yes | how many rounds at most |

## SQL (kind `sql`)

Everything of LLM except `mcp`, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `database` | setting | one of the group |  | point | yes | a SQLite file in the work area; or give a connection instead |
| `connection` | credential | one of the group |  | point | yes | @name of the value that holds the connection string |
| `table` | setting |  |  | narrow | yes | the only table(s) it may use, comma-separated; without it any table of the database |

## Web (kind `web`)

Everything of LLM except `mcp`, and:

| Name | Group | Needed | Default | A skillset role may | Shared | What it is |
|---|---|---|---|---|---|---|
| `sites` | setting | yes |  | narrow | yes | * or the domains it may read |
| `search` | skill |  |  |  |  | brave (a web search) or site (searches the one site the task names), if it may search |
| `max_requests` | setting |  | `10` | narrow | yes | web requests one task may make |
| `endpoint` | setting |  |  | point |  | the https address of the API or site it calls; it then reads that host only |
| `auth_header` | setting |  |  | point |  | the header its token goes in (default: Authorization: Bearer) |
| `auth_token` | credential |  | `@{role}_auth_token` | point |  | the token of the site or API it calls; each role has its own |

## Credential slots

A role reads a secret through a **slot**: the name its code uses. Which value in `.env` the slot means is configuration.

| Slot | Declared by | Name in `.env` unless a level says otherwise |
|---|---|---|
| the names a handler or tool declares, and `credentials` | any role | the same name |
| a parameter of type `secret` | any role | its `default=@name`, else the same name |
| `connection` | SQL | the name the role gives |
| `llm_key` | LLM, Loop, SQL, Web | `llm_key` |
| `auth_token` | Web (an endpoint, a search, or a site search that lists its sites), API (`auth` other than none) | `<role>_auth_token`: one per role |

`auth_token` can only be pointed by a skillset role, so one token never reaches two services.
