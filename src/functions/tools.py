"""Registry of the Python functions agents can run, either as the handler of a plain agent (no LLM) or as a tool an
LLM agent may call.

Write a function in the `handlers` package and register it:

    @tool("word_stats", "Count the words in a text.",
          {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})
    def word_stats(text): ...

The function can do anything Python can (read or update a database, call an API, process its input) and returns a
string or JSON-serialisable data. Only registered functions can be run: an LLM can ask for a tool by name, but it can
never name arbitrary code. Inputs are checked against the schema before the function is called.

A function that needs a credential declares its name and reads it while it runs, so the value never goes through a
model or a task:

    @tool("repo_list", "List the repositories of the account.", credentials=["github_token"])
    def repo_list():
        token = vault.get("github_token")      # only works inside a tool that declared it; see functions.vault

What the function returns is scrubbed of every held credential value before it is passed on."""
import asyncio, importlib, json
from dataclasses import dataclass
from typing import Callable

from functions import results, vault

TIMEOUT = 30.0          # seconds a single call may take

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}
_REGISTRY: dict[str, "Tool"] = {}


def _is(value, kind: str) -> bool:
    if kind == "null":
        return value is None
    return isinstance(value, _TYPES[kind]) and not (isinstance(value, bool) and kind in ("integer", "number"))


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    fn: Callable
    credentials: tuple[str, ...] = ()       # names of the credentials the function reads with vault.get (never in the spec)
    approval: bool = False                  # it changes data: the human approves each call first (LLMAgent.approval)
    writes: bool = False                    # it changes data: the guardrail read_only keeps it from being run
    network: bool = False                   # it uses the network: the guardrail no_network does the same

    def spec(self) -> dict:
        """The tool as the LLM API wants it. It has no credential field: the model can neither give nor ask for a value."""
        return {"name": self.name, "description": self.description, "input_schema": self.schema}


def tool(name: str, description: str, schema: dict | None = None, credentials=(), writes=False, network=False):
    """Decorator: register a function under `name`. Say `writes=True` for one that changes data and `network=True` for one that
    reaches another system: the guardrails read_only and no_network go by these marks."""
    schema = schema or {"type": "object", "properties": {}}
    credentials = vault.check_names(credentials)
    def register(fn):
        old = _REGISTRY.get(name)
        if old and (old.fn.__module__, old.fn.__qualname__) != (fn.__module__, fn.__qualname__):
            raise ValueError(f"tool {name!r} is already registered by {old.fn.__module__}.{old.fn.__qualname__}")
        fn.tool = _REGISTRY[name] = Tool(name, description, schema, fn, credentials, writes=writes, network=network)
        return fn
    return register


def ensure_loaded() -> None:
    """Import the handlers package, which imports (and so registers) every module in it."""
    importlib.import_module("handlers")


def get(name: str) -> Tool:
    ensure_loaded()
    if name not in _REGISTRY:
        raise ValueError(f"unknown tool {name!r}; registered: {', '.join(sorted(_REGISTRY)) or 'none'}")
    return _REGISTRY[name]


def specs(names) -> list[dict]:
    return [get(n).spec() for n in names]


def resolve_handler(path: str) -> Tool:
    """'module.path:function' (as written in a plain skill) to its registered Tool."""
    module, _, func = path.partition(":")
    fn = getattr(importlib.import_module(module), func, None)
    if fn is None or not hasattr(fn, "tool"):
        raise ValueError(f"{path} is not a function registered with @tool")
    return fn.tool


def validate(args, schema: dict) -> list[str]:
    """Problems with args against a (flat) JSON schema; empty when the input is fine."""
    if not isinstance(args, dict):
        return ["input must be a JSON object"]
    props, errors = schema.get("properties", {}), []
    errors += [f"missing field '{k}'" for k in schema.get("required", []) if k not in args]
    for k, v in args.items():
        if k not in props:
            if not schema.get("additionalProperties"):
                errors.append(f"unknown field '{k}'")
            continue
        kind = props[k].get("type") if isinstance(props[k], dict) else None
        kinds = kind if isinstance(kind, list) else [kind]          # a schema may allow more than one: ["string", "null"]
        if all(isinstance(x, str) and (x in _TYPES or x == "null") for x in kinds) and not any(_is(v, x) for x in kinds):
            errors.append(f"field '{k}' must be {' or '.join(kinds)}")
    return errors


def args_from_task(t: Tool, text: str) -> dict:
    """The arguments a plain agent passes to its handler, from the task text: a JSON object is used as the
    arguments; otherwise the whole text goes into the handler's single required string field."""
    try: data = json.loads(text)
    except ValueError: data = None
    if isinstance(data, dict): return data
    required, props = t.schema.get("required", []), t.schema.get("properties", {})
    if not required: return {}
    if len(required) == 1 and props.get(required[0], {}).get("type") == "string": return {required[0]: text}
    raise ValueError(f"the task for {t.name} must be a JSON object with the fields: {', '.join(required)}")


async def run(t: Tool, args: dict) -> str:
    """Validate args, run the function (in a thread, with a timeout) and return its result as a string. While it runs it
    may read the credentials it declared; its result is scrubbed of every credential value this process holds. Files it
    attaches (results.attach) join the task's attachments when the call succeeds."""
    errors = validate(args, t.schema)
    if errors:
        raise ValueError(f"bad input for {t.name}: " + "; ".join(errors))
    with results.collect() as made:                          # the thread inherits this context
        try:
            with vault.scope(t.credentials):
                out = await asyncio.wait_for(asyncio.to_thread(t.fn, **args), TIMEOUT)
        except asyncio.TimeoutError:
            raise TimeoutError(f"{t.name} did not finish within {TIMEOUT:g}s") from None
    results.add(results.task_list(), made)
    return vault.scrub(out if isinstance(out, str) else json.dumps(out, default=str))
