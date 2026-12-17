"""The session built up by the tasks sent from the web page: JSON `{"name", "settings", "steps"}`, saved by name in a work
area. `settings` is what the session was made under: `{"service_id": BOOTAGENTS_SERVICE_ID or None}`; tasks are sent
under it and every message between the agents about them carries it.

Every task adds steps that share its `task_id` (the id the page uses for the task):
    {"type": "input",  "task_id", "role", "at", "text"}        the task as it was sent
    {"type": "log",    "task_id", "role", "lines": [...]}      what happened during the run; each line is
                                                               {"at", "kind": "log" | "question" | "answer", "text"}
    {"type": "result", "task_id", "role", "at", "ok", "secs", "text", "agent_task_id"}   the result, or why it failed; also
                                                               "media_type" (what the text is: text/plain or application/json)
                                                               and "attachments": [{"name", "media_type", "size", "sha256",
                                                               "file"}], whose content is the file of that name in the
                                                               session's folder `<store>/<name>.files`
    {"type": "context", "task_id", "role", "at", "after", "text"}   a summary of where the task stands, written by the context
                                                               agent after a step; `after` is "input", "question", "answer" or "result"
The input and the (still empty) log are added when the task is sent, lines are appended as the run goes on, and the result
is added when it ends; a task has any number of context steps, one for each step that was summarized. The array is in
time order, so steps of tasks that overlap are mixed; group by `task_id`.

The session has a name and, when it has a store folder, is written to `<store>/<name>.json` after every change (the
monitor's store is `sessions_dir()`, the `sessions` folder of the work area `works_dir()`: BOOTAGENTS_WORKS in the
environment or .env, default `works` in the project, so `works/sessions/<name>.json`). Without a store it lives in memory only. Events for a task that is not in the session (it was sent before
`new()`) are ignored."""
import dataclasses
import hashlib
import json
import os
import re
import time
from pathlib import Path

from functions import env, results, skillset
from functions import task as task_module
from functions.env import WORKS_VAR, works_dir               # works_dir lives in env (skillsets and skills need it too)
from functions import tokens as token_counts

MAX_FILE = 100_000_000                                # a saved session larger than this is not opened
MAX_LINES = 300                                       # log lines kept per task
DEBUG_ROOM = MAX_FILE - 2_000_000                     # debug records are stored up to here: the rest is for logs and results
SAVE_EVERY = 1.0                                      # seconds: how often a session with debug records is rewritten
NAME = re.compile(r"^\w[\w .-]{0,79}$")               # letters (any language), digits, _ space . -
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def sessions_dir() -> Path:
    """Where the page's sessions are saved: the `sessions` folder of the work area (works/sessions)."""
    return works_dir() / "sessions"


def clean_name(name) -> str:
    """The name as it will be used for the file, or ValueError. Names cannot reach outside the work area."""
    name = str(name).strip()
    if not NAME.match(name) or name[-1] in ". " or name.split(".")[0].strip().lower() in RESERVED:
        raise ValueError("a name is 1 to 80 letters, digits, spaces, dots, dashes or underscores, and cannot end with a dot")
    return name


def quote(text: str) -> str:
    """Text as a Markdown blockquote, so whatever an agent wrote (headings, fences) cannot break the session's structure."""
    return "\n".join(f"> {line}" if line else ">" for line in (text.strip() or "(empty)").splitlines())


def line_text(line: dict) -> str:
    return line["text"] if line["kind"] == "log" else f"{line['kind']}: {line['text']}"


def record_lines(record: dict) -> list[str]:
    """One debug record as Markdown: who did what, then everything the record holds."""
    data = {k: v for k, v in record.items() if k not in ("time", "role", "task", "event")}
    clock = record.get("time")
    when = time.strftime("%H:%M:%S", time.localtime(clock)) if isinstance(clock, (int, float)) else ""
    return [f"**{record.get('role')}** {record.get('event')} · task {record.get('task')} {when}".rstrip(), "",
            quote(json.dumps(data, indent=2, ensure_ascii=False, default=str)), ""]


class Session:
    def __init__(self, store: Path | None = None, name: str | None = None, skillset_name: str | None = None):
        self.store = Path(store) if store else None
        self.name = clean_name(name) if name else self.fresh_name()
        self.settings = self.fresh_settings(skillset_name)
        self.steps: list[dict] = []
        self.error: str | None = None                 # why the last save failed, if it did
        self.blobs: dict[str, bytes] = {}             # the attachments of a session without a store (in memory only)
        self.files_at: Path | None = None             # where the files of a session being shown are (see view)
        self.written = 0                              # the size of the file as it was last saved,
        self.added = 0                                # what debug records have added to it since,
        self.saved_at = 0.0                           # and when that was

    @staticmethod
    def fresh_settings(skillset_name: str | None = None) -> dict:
        """What the session was made under: the service id of this stack (BOOTAGENTS_SERVICE_ID), None if it has none, and
        the skillset that rules it: the one named (else BOOTAGENTS_SKILLSET, else `default`), kept as a snapshot of its policy
        (see functions.skillset.snapshot). LookupError/ValueError if the skillset is missing or bad: a session never starts
        under rules other than the ones asked for."""
        sk = skillset.get(skillset_name or os.environ.get(skillset.VAR, "").strip() or skillset.DEFAULT)
        return {"service_id": task_module.service_id() or None, "skillset": skillset.snapshot(sk)}

    def rules(self):
        """The skillset of this session as an object, the rules its tasks are sent under: the snapshot's policy, with the names of
        the values its file has now (those are set at any time and read when a task arrives)."""
        rules = skillset.from_dict(self.settings["skillset"]["policy"])
        if rules.name == skillset.DEFAULT:
            return rules
        try: now = skillset.get(rules.name)
        except (LookupError, ValueError, OSError): return rules
        return dataclasses.replace(rules, value_names=now.value_names)

    def set_skillset(self, name: str) -> None:
        """Change the skillset of a session that has no task yet (after the first task the rules stay, as the record of what
        ran under them: start a new session for other rules). LookupError/ValueError for a missing or bad skillset."""
        if self.steps:
            raise PermissionError("this session already has tasks: start a new session to use another skillset")
        self.settings = self.fresh_settings(name)
        self.save()

    # --- where it is saved
    def path(self, name: str | None = None) -> Path | None:
        return self.store / f"{name or self.name}.json" if self.store else None

    def files_dir(self, name: str | None = None) -> Path | None:
        """The folder of a session's attachments, beside its file."""
        if name is None and self.files_at is not None:
            return self.files_at
        return self.store / f"{name or self.name}.files" if self.store else None

    def taken(self, name: str) -> bool:
        p = self.path(name)
        return bool(p and (p.exists() or self.files_dir(name).exists()))

    def fresh_name(self) -> str:
        """A name from the time (session-2026-12-15-153045), made unique if a saved one has it."""
        base = "session-" + time.strftime("%Y-%m-%d-%H%M%S")
        name, n = base, 1
        while self.taken(name):
            n += 1
            name = f"{base}-{n}"
        return name

    def save(self) -> None:
        path = self.path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")                  # write, then replace: never a half-written session
            tmp.write_text(json.dumps(self.to_json(), indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            self.error = None
            self.written, self.added, self.saved_at = path.stat().st_size, 0, time.time()
        except OSError as e:                                          # a full disk must not stop the runs
            self.error = f"could not save: {e}"

    def save_soon(self) -> None:
        """Save, but not more than once in SAVE_EVERY seconds: with debug records the file is large and changes all the time.
        A question, a result and every other change still saves at once, and takes along what was held back."""
        if time.time() - self.saved_at >= SAVE_EVERY:
            self.save()

    # --- changing the session
    def start(self, task_id: str, role: str, text: str, debug: bool = False, guardrails: dict | None = None) -> None:
        """A task was sent: add its input (with the guardrails sent with it) and an empty log, and with `debug` an empty list
        for the records of what its agents do."""
        self.steps += [dict(type="input", task_id=task_id, role=role, at=time.time(), text=text,
                            **({"debug": True} if debug else {}), **({"guardrails": guardrails} if guardrails else {})),
                       dict(type="log", task_id=task_id, role=role, lines=[])]
        if debug:
            self.steps.append(dict(type="debug", task_id=task_id, role=role, records=[]))
        self.save()

    def debug(self, task_id: str, record: dict) -> None:
        """Add one debug record of a task. One that would make the file too large to open again is not stored, and the log
        says so (once)."""
        step = self.find(task_id, "debug")
        if step is None or step.get("full"):
            return
        shown = json.dumps(record, indent=2, ensure_ascii=False, default=str)
        size = len(shown.encode("utf-8")) + 10 * (shown.count("\n") + 1)          # indented further inside the file
        if self.written + self.added + size > DEBUG_ROOM:
            step["full"] = True
            self.log(task_id, f"debug records of this task are not all stored from here on: the session file would pass "
                              f"{MAX_FILE // 1_000_000} MB")
            self.save()
            return
        step["records"].append(record)
        self.added += size
        self.save_soon()

    def find(self, task_id: str, type: str) -> dict | None:
        return next((s for s in self.steps if s["task_id"] == task_id and s["type"] == type), None)

    def log(self, task_id: str, text: str, kind: str = "log") -> None:
        """Append a line to the task's log: a log line from an agent, or the question it asked or the answer it got."""
        step = self.find(task_id, "log")
        if step is None or not text or self.find(task_id, "result"):
            return
        busy = kind == "log" and self.find(task_id, "debug") is not None
        last = step["lines"][-1] if step["lines"] else None
        if kind != "log" and last and last["kind"] == "log" and last["text"] == text:
            last["kind"] = kind                           # the agent's own log line already says it: mark it, do not repeat it
        else:
            step["lines"].append(dict(at=time.time(), kind=kind, text=text))
            del step["lines"][:-MAX_LINES]
        self.save_soon() if busy else self.save()

    def finish(self, task_id: str, text: str, ok: bool = True, secs: float | None = None, agent_task_id: str | None = None,
               tokens: dict | None = None, media_type: str | None = None, attachments=()) -> None:
        """The run ended: add the result, or the reason it failed (ok=False). `tokens` is what the task cost, sub-agents
        included (input, output, total, calls, by_role; see functions.tokens), kept in the step. `attachments`
        (functions.results.Attachment) are written to the session's folder and listed in the step."""
        step = self.find(task_id, "log")
        if step is None or self.find(task_id, "result"):
            return
        kept = self.keep(task_id, attachments)
        self.steps.append(dict(type="result", task_id=task_id, role=step["role"], at=time.time(), ok=ok, secs=secs,
                               text=text, agent_task_id=agent_task_id, **({"tokens": tokens} if tokens else {}),
                               **({"media_type": media_type} if media_type else {}), **({"attachments": kept} if kept else {})))
        self.save()

    def keep(self, task_id: str, attachments) -> list[dict]:
        """Write the attachments of a result and return what the step says about each. One that cannot be written is listed with
        an `error` and no file: it must not stop the run."""
        kept, folder = [], self.files_dir()
        for i, a in enumerate(attachments, 1):
            file = results.clean_name(f"{task_id}-{i}-{a.name}")
            entry = {**a.info(), "sha256": hashlib.sha256(a.data).hexdigest(), "file": file}
            if folder is None:
                self.blobs[file] = a.data
            else:
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / file).write_bytes(a.data)
                except OSError as e:
                    del entry["file"]
                    entry["error"] = f"not saved: {e}"
            kept.append(entry)
        return kept

    def attachment(self, file: str) -> tuple[dict, bytes]:
        """(what the result step says about it, its content). LookupError unless a result of this session lists that file: a
        name that is not one, or that is a path, gives nothing."""
        entry = next((a for s in self.steps if s["type"] == "result" for a in s.get("attachments", ()) if a.get("file") == file), None)
        if entry is None or results.clean_name(file) != file:
            raise LookupError(file)
        folder = self.files_dir()
        try:
            return entry, self.blobs[file] if folder is None else (folder / file).read_bytes()
        except (KeyError, OSError):
            raise LookupError(file) from None

    def context(self, task_id: str, text: str, after: str, role: str = "context") -> None:
        """Add a summary of where the task stands, written after the step `after`. May arrive after the result."""
        if self.find(task_id, "log") is None or not text.strip():
            return
        self.steps.append(dict(type="context", task_id=task_id, role=role, at=time.time(), after=after, text=text.strip()))
        self.save()

    def latest_context(self, task_id: str) -> str | None:
        """The text of the newest context step of the task, or None."""
        return next((s["text"] for s in reversed(self.steps) if s["task_id"] == task_id and s["type"] == "context"), None)

    def earlier(self, task_id: str | None = None, limit: int = 5) -> tuple[list[tuple[str, str]], str | None]:
        """What came before `task_id` (or before a task about to be sent): the input and result of the last `limit` tasks
        that completed, oldest first, and the newest context summary written for any other task. Failed tasks are left out."""
        results = {s["task_id"]: s for s in self.steps if s["type"] == "result" and s["ok"] and s["task_id"] != task_id}
        pairs = [(s["text"], results[s["task_id"]]["text"]) for s in self.steps if s["type"] == "input" and s["task_id"] in results]
        summary = next((s["text"] for s in reversed(self.steps) if s["type"] == "context" and s["task_id"] != task_id), None)
        return (pairs[-limit:] if limit > 0 else []), summary             # (pairs[-0:] would be all of them)

    def new(self, name: str | None = None, skillset_name: str | None = None) -> None:
        """Start an empty session under a new name (the saved one stays in the work area), under the named skillset (else the
        stack's default). FileExistsError if the name is used."""
        name = clean_name(name) if name else self.fresh_name()
        if self.taken(name):
            raise FileExistsError(name)
        settings = self.fresh_settings(skillset_name)                  # before anything changes: a bad skillset leaves the session as it was
        self.steps, self.name, self.error, self.settings, self.blobs = [], name, None, settings, {}
        self.save()                                                    # even empty: it holds the skillset it was made under, so a restart keeps it

    def rename(self, name: str) -> None:
        """Give the session another name, moving its saved file. ValueError for a bad name, FileExistsError if it is used."""
        name = clean_name(name)
        if name == self.name:
            return
        if self.taken(name):
            raise FileExistsError(name)
        old, new = self.path(), self.path(name)
        files = self.files_dir()
        if old is not None and old.exists():
            os.replace(old, new)
        if files is not None and files.is_dir():
            os.replace(files, self.files_dir(name))
        self.name = name

    # --- the saved sessions
    @staticmethod
    def summary(name: str, doc: dict, at: float, current: bool) -> dict:
        """One line of the session list: what a session is about, without its steps."""
        steps = doc.get("steps") or []
        inputs = [s for s in steps if s.get("type") == "input"]
        done = {s["task_id"]: s for s in steps if s.get("type") == "result"}
        ruled = ((doc.get("settings") or {}).get("skillset") or {}).get("name") or skillset.DEFAULT
        return {"name": name, "current": current, "tasks": len(inputs), "failed": sum(1 for r in done.values() if not r.get("ok")),
                "unfinished": sum(1 for i in inputs if i["task_id"] not in done),
                "first": (inputs[0].get("text") or "")[:160] if inputs else "", "last": (inputs[-1].get("text") or "")[:160] if inputs else "",
                "at": max([s.get("at") or 0 for s in steps] + [0]) or at, "skillset": ruled,
                "service_id": (doc.get("settings") or {}).get("service_id")}

    def listing(self) -> list[dict]:
        """The sessions saved in the store plus this one (if it is not saved yet), newest first. A file that cannot be read is
        listed with an `error` instead of leaving the list out."""
        out, seen = [], set()
        if self.store and self.store.is_dir():
            for path in self.store.glob("*.json"):
                name = path.stem
                seen.add(name)
                try:
                    if path.stat().st_size > MAX_FILE:
                        raise ValueError("the file is too large")
                    doc = self.to_json() if name == self.name else json.loads(path.read_text(encoding="utf-8-sig"))
                    if not isinstance(doc, dict) or not isinstance(doc.get("steps"), list):
                        raise ValueError("not a session file")
                    out.append(self.summary(name, doc, path.stat().st_mtime, name == self.name))
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                    out.append({"name": name, "current": name == self.name, "error": f"cannot be read: {e}", "at": path.stat().st_mtime})
        if self.name not in seen:
            out.append(self.summary(self.name, self.to_json(), time.time(), True))
        out = [s for s in out if s["current"] or s.get("error") or s.get("tasks")]       # an empty session (one started and never used) is not worth listing
        return sorted(out, key=lambda s: (not s["current"], -s.get("at", 0)))

    def read(self, name: str) -> tuple[str, dict, list]:
        """A saved session as (name, settings, steps), checked: LookupError if there is no such session, ValueError if the file is not a
        usable session (or its skillset snapshot is not). Changes nothing."""
        name = clean_name(name)
        path = self.path(name)
        if path is None or not path.is_file():
            raise LookupError(name)
        if path.stat().st_size > MAX_FILE:
            raise ValueError("the session file is too large to open")
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise ValueError(f"the session file cannot be read: {e}") from None
        steps = doc.get("steps") if isinstance(doc, dict) else None
        if not isinstance(steps, list) or not all(isinstance(s, dict) and isinstance(s.get("task_id"), str) and s.get("type") in
                                                  ("input", "log", "result", "context", "debug")
                                                  and isinstance(s.get("records", []), list)
                                                  and all(isinstance(r, dict) for r in s.get("records", []))
                                                  and isinstance(s.get("attachments", []), list)
                                                  and all(isinstance(a, dict) for a in s.get("attachments", [])) for s in steps):
            raise ValueError("the file is not a session")
        settings = doc.get("settings") if isinstance(doc.get("settings"), dict) else {}
        try:
            policy = (settings.get("skillset") or {}).get("policy")
            if policy is None:                                          # an older session, from before skillsets: it ran under the default
                settings = {**self.fresh_settings(skillset.DEFAULT), "service_id": settings.get("service_id")}
            else:
                skillset.from_dict(policy)                              # checked now, so a task is never sent under rules that do not parse
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            raise ValueError(f"the session's skillset is not usable: {e}") from None
        return name, settings, steps

    def view(self, name: str) -> "Session":
        """A saved session as a Session of its own, for showing or downloading it (not the current one, and not saved anywhere)."""
        name, settings, steps = self.read(name)
        other = Session(None, name)
        other.settings, other.steps = settings, steps
        other.files_at = self.files_dir(name)                 # to read its attachments; it is still saved nowhere
        other.blobs = self.blobs if name == self.name else {}
        return other

    def open(self, name: str) -> None:
        """Make a saved session the current one, to send more tasks in it. The tasks that never finished (the monitor was stopped
        while they ran) are marked as failed, since nothing is running them. LookupError if there is no such session, ValueError if
        the file is not a usable session (or its skillset snapshot is not). The session as it was stays as it is on disk."""
        name, settings, steps = self.read(name)
        self.steps, self.name, self.error, self.settings, self.blobs = steps, name, None, settings, {}
        for step in [s for s in steps if s["type"] == "log" and not self.find(s["task_id"], "result")]:
            self.finish(step["task_id"], "interrupted: this run was not finished when the session was last open", ok=False)
        self.save()

    def restore_latest(self) -> str | None:
        """At start-up: go on in the session that was last written (the page goes on where it was, with its skillset, after a restart).
        Files that cannot be opened are passed over. The name of the session opened, or None (the fresh session stays)."""
        if not (self.store and self.store.is_dir()):
            return None
        for path in sorted(self.store.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                self.open(path.stem)
                return self.name
            except (LookupError, ValueError, OSError):
                continue
        return None

    # --- reading it
    def to_json(self) -> dict:
        return {"name": self.name, "settings": self.settings, "steps": self.steps}

    def snapshot(self) -> dict:
        """What the page gets: the session plus where it is saved (None until something has been saved) and any save error.
        Debug records are only counted here: the page asks for them by task (they are large, and it polls this every second)."""
        path = self.path()
        steps = [{**{k: v for k, v in s.items() if k != "records"}, "count": len(s["records"])} if s["type"] == "debug" else s
                 for s in self.steps]
        return {**self.to_json(), "steps": steps, "file": str(path) if path and path.exists() else None, "error": self.error}

    def markdown(self) -> str:
        groups: dict[str, dict] = {}                                  # by task, in the order the tasks were sent
        for s in self.steps:
            g = groups.setdefault(s["task_id"], {"context": []})
            if s["type"] == "context":
                g["context"].append(s)
            else:
                g[s["type"]] = s
        out = [f"# {self.name}", ""]
        if self.settings.get("service_id"):
            out += [f"Service id: {self.settings['service_id']}", ""]
        ruled = (self.settings.get("skillset") or {}).get("name", skillset.DEFAULT)
        if ruled != skillset.DEFAULT:
            out += [f"Skillset: {ruled}", ""]
        for task_id, g in groups.items():
            out += [f"## Task {task_id} → {g['input']['role']}", "", "### Input", "", quote(g["input"]["text"]), ""]
            if held := g["input"].get("guardrails"):
                out += ["### Guardrails", "", quote(json.dumps(held, ensure_ascii=False)), ""]
            if g["log"]["lines"]:
                out += ["### Log", "", quote("\n".join(line_text(line) for line in g["log"]["lines"])), ""]
            if "result" in g:
                out += ["### Result" if g["result"]["ok"] else "### Failed", "", quote(g["result"]["text"]), ""]
                if files := g["result"].get("attachments"):
                    out += ["### Attachments", "", *[f"- {a.get('name')} ({a.get('media_type')}, {a.get('size', 0):,} bytes)"
                                                     + (f": `{a['file']}`" if a.get("file") else f": {a.get('error')}")
                                                     for a in files], ""]
                shown = token_counts.lines(g["result"].get("tokens"))             # nothing when no model was called
                if shown:
                    out += ["### Tokens", "", *shown, ""]
            for c in g["context"]:
                out += [f"### Context after {c['after']}", "", quote(c["text"]), ""]
            if records := g.get("debug", {}).get("records"):
                out += ["### Debug", "", *[line for record in records for line in record_lines(record)]]
        return "\n".join(out)
