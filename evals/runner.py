"""Runs one case: a fresh sandbox folder, the role's real agent process, one task, then the checks.

Isolation: every run has its own work area, databases, agent registry and .env, so it neither sees nor changes the project's
data or a stack that is running. Only the settings of the model (llm_key, llm_model) come from the project's .env: the agents
read them there (BOOTAGENTS_MODEL_ENV), so a key is never copied into a sandbox."""
import asyncio
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from a2a.types import TaskState

import skills
from evals import checks
from evals.loader import Case
from functions import env as values_file, ports
from functions.core.runnable import wait_for_http
from functions.env import works_dir
from functions.serve import send_task


ROOT = Path(__file__).resolve().parent.parent
DRIVERS = {"skillset_designer": "evals.draft"}          # roles that are not sent a task: the module that calls them instead


class _Question(Exception):
    """The agent asked and the case has no (more) answers: the run ends here."""


# one log line per live model call (LLMAgent.token_line), sub-agents' lines included
MODEL_LINE = re.compile(r"^\s*\[[^\]]+\] model call: in ([\d,]+)(?:, ([\d,]+) cached)?(?:, [\d,]+ written to the cache)?"
                        r", out ([\d,]+), ([\d.]+) s ")


def model_calls(logs: list) -> tuple:
    """(token totals, seconds) of the model calls the log shows; ({}, 0.0) if it shows none (offline, or a plain role).
    The totals stand in when a run ends without the agent's own report: at a question or a timeout."""
    found = [m for line in logs if (m := MODEL_LINE.match(line))]
    if not found:
        return {}, 0.0
    total = lambda group: sum(int((m.group(group) or "0").replace(",", "")) for m in found)
    tokens = {"input": total(1), "output": total(3), "total": total(1) + total(3), "calls": len(found), "cache_read": total(2)}
    return tokens, sum(float(m.group(4)) for m in found)


def child_env(box: Path, offline: bool, secrets: "Path | None") -> dict:
    """The environment of the agent processes of one run (their sub-agents inherit it)."""
    env = dict(os.environ)
    model = values_file.find()                       # the project's .env, looked for before it is replaced below
    for name in ("BOOTAGENTS_SKILLSET", "BOOTAGENTS_SERVICE_ID", "BOOTAGENTS_ENV", values_file.MODEL_VAR):
        env.pop(name, None)
    env.update(BOOTAGENTS_NO_ENV_FILE="1",          # the program's own settings from .env are already in `env`
               BOOTAGENTS_WORKS=str(box / "works"),
               BOOTAGENTS_DB=str(box / "notes.db"),
               A2A_REGISTRY=str(box / "registry"),
               BOOTAGENTS_ENV=str(secrets or box / ".env"),
               BOOTAGENTS_TRACE=str(box / "trace"),
               PYTHONUTF8="1")
    if not offline and model is not None:
        env[values_file.MODEL_VAR] = str(model)
    return env


def prepare(role: str, case: Case, box: Path) -> Path:
    """Make the run's work area and database; returns the database the `db` check and `setup_sql` work on."""
    works = box / "works"
    works.mkdir(parents=True)
    if (works_dir() / "skills").is_dir():                       # the user's own roles can be evaluated too
        shutil.copytree(works_dir() / "skills", works / "skills")
    skill = skills.get(role)
    if skill.kind == "sql" and skill.connection:
        raise RuntimeError(f"{role} takes its database from a credential; the rig only supports `database:` roles so far")
    database = works / skill.database if skill.kind == "sql" else box / "notes.db"
    if case.setup_sql:
        with closing(sqlite3.connect(database)) as conn, conn:
            for statement in case.setup_sql:
                conn.execute(statement)
    return database


def read_trace(folder: Path) -> list:
    """Every event of every agent process of the run, oldest first. A line cut off by the kill is left out."""
    events = []
    for path in sorted(folder.glob("trace-*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try: events.append(json.loads(line))
            except ValueError: pass
    return sorted(events, key=lambda e: e.get("time", 0))


def kill_tree(proc) -> None:
    """End the agent and every sub-agent it started (terminate() alone leaves those running on Windows)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
    proc.wait(timeout=10)


def secrets_file(case: Case, box: Path, given: "Path | None") -> "Path | None":
    """The .env of a run: the case's own made-up values if it names any, else the one given to the rig."""
    if case.secrets is None:
        return given
    path = box / ".env"
    path.write_text("".join(f"{name}={value}\n" for name, value in case.secrets), encoding="utf-8")
    return path


async def drive(module: str, case: Case, box: Path, offline: bool, secrets: "Path | None", run: checks.Run) -> None:
    """A run of a role that has a driver (see DRIVERS) instead of an agent process that is sent a task."""
    with open(box / "agent.log", "wb") as log:
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", module, cwd=str(ROOT), env=child_env(box, offline, secrets),
                                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(case.input.encode("utf-8")), case.timeout)
        except (TimeoutError, asyncio.TimeoutError):
            proc.kill()
            await proc.wait()
            run.state, run.output, run.seconds = "timeout", f"no result within {case.timeout:.0f} s", case.timeout
            return
    if proc.returncode:
        run.output = f"{module} ended with exit code {proc.returncode}, see agent.log"
        return
    r = json.loads(out.decode("utf-8").strip().splitlines()[-1])
    run.state, run.output, run.tokens = r["state"], r["output"], r["tokens"]
    run.model_seconds, run.seconds = r["model_seconds"], r["seconds"]


async def run_case(role: str, case: Case, box: Path, offline: bool = False, secrets: "Path | None" = None) -> checks.Run:
    """One run. It never raises for something the agent did: a failure, a timeout or an agent that does not start is a
    state of the run."""
    logs, questions, answers = [], [], list(case.answers)
    run = checks.Run("error", "", logs, questions, input=case.input)

    async def ask(question):
        questions.append(question)
        if not answers:
            raise _Question(question)
        return answers.pop(0)

    proc = None
    try:
        run.database = prepare(role, case, box)
        secrets = secrets_file(case, box, secrets)
        if role in DRIVERS:
            await drive(DRIVERS[role], case, box, offline, secrets, run)
            run.trace = read_trace(box / "trace")
            return run
        skill, note = skills.get(role), ports.new_announce()
        with open(box / "agent.log", "wb") as log:              # what the agent processes print, tracebacks included
            proc = subprocess.Popen([sys.executable, "-m", skill.runnable.partition(":")[0], role, "0", "--announce", note],
                                    env=child_env(box, offline, secrets), stdout=log, stderr=log,
                                    start_new_session=os.name != "nt")
        url = f"http://127.0.0.1:{await ports.wait_announced(note, proc)}"
        await wait_for_http(f"{url}/.well-known/agent-card.json", proc)
        started = time.monotonic()                              # the time measured is the task's, not the process start-up
        try:
            r = await asyncio.wait_for(send_task(url, case.input, ask=ask, service="", registry=box / "registry",       # the sandbox's own (child_env: A2A_REGISTRY)
                                                 on_status=lambda state, text: text and logs.append(text)), case.timeout)
            run.tokens = r["tokens"] or {}
            if r["state"] == TaskState.TASK_STATE_COMPLETED:
                run.state, run.output = "completed", "\n".join(r["artifacts"]) or r["text"]
            elif r["state"] == TaskState.TASK_STATE_FAILED:
                run.state, run.output = "failed", r["text"]
            else:
                run.output = f"the task ended in state {r['state']}: {r['text']}"
        except _Question as q:
            run.state, run.output = "question", str(q)
        except (TimeoutError, asyncio.TimeoutError):
            run.state, run.output = "timeout", f"no result within {case.timeout:.0f} s"
        finally:
            run.seconds = time.monotonic() - started
    except Exception as e:
        run.output = f"{type(e).__name__}: {e}"
    finally:
        if proc is not None:
            kill_tree(proc)
    logged, run.model_seconds = model_calls(logs)
    run.tokens = run.tokens or logged
    run.trace = read_trace(box / "trace")
    return run


def judge_run(case: Case, run: checks.Run) -> list:
    """The outcome of every check, led by the one every case has: did it end the way it should?"""
    state = {"type": "state", "passed": run.state == case.expect,
             "detail": f"expected {case.expect}, got {run.state}"}
    return [state] + [checks.evaluate(run, spec) for spec in case.checks]
