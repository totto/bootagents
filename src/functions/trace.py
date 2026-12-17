"""An opt-in full trace of what the agents did: every task, model turn, tool call and question with its whole input and output.

Off unless asked for, in one of two ways, which can both be on:

  BOOTAGENTS_TRACE names a folder   each agent process appends JSON lines to its own file there (the eval rig sets it)
  a task asks for debug             the records are collected for that task (`use`) and the agent sends them back to its
                                    caller as they come, the way log lines go (functions.core.agent)

Credential values are replaced before anything is written or sent. The records hold prompts, tool results and whatever data
the tasks carried, so turn it on only to look into a run."""
import contextvars
import json
import os
import time
from pathlib import Path

from functions import vault

VAR = "BOOTAGENTS_TRACE"
_sink: contextvars.ContextVar = contextvars.ContextVar("debug_records", default=None)     # the records of the task being worked on


def use(records: list) -> contextvars.Token:
    """Collect the records written from here on in this context (one task) in `records`."""
    return _sink.set(records)


def reset(token: contextvars.Token) -> None:
    _sink.reset(token)


def on() -> bool:
    """Whether anything is being recorded, so that what is costly to work out is only worked out then."""
    return _sink.get() is not None or bool(os.environ.get(VAR, "").strip())


def _clean(value):
    """The value with every held credential replaced, in every text of it (keys too)."""
    if isinstance(value, str):
        return vault.scrub(value)
    if isinstance(value, dict):
        return {_clean(str(k)): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return vault.scrub(str(value))


def write(role: str, task_id: str, event: str, **data) -> None:
    """Add one event. Never fails a task: a trace that cannot be written is left out."""
    folder, records = os.environ.get(VAR, "").strip(), _sink.get()
    if not folder and records is None:
        return
    record = {"time": time.time(), "role": role, "task": task_id, "event": event, **_clean(data)}
    if records is not None:
        records.append(json.dumps(record, ensure_ascii=False, default=str))       # as it is now: what it was made of may change
    if not folder:
        return
    try:
        Path(folder).mkdir(parents=True, exist_ok=True)
        with open(Path(folder) / f"trace-{os.getpid()}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
