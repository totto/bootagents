"""The test of the core mechanisms with real processes: parallel tasks, the line of requests of a task, and the sub-agent
processes that are kept, reused, stopped when idle and started again.

    python -m evals.pool_live                  # the real model (costs tokens; the key comes from the project's .env)
    python -m evals.pool_live --offline        # the offline stand-in: free, what tests/test_agent_pool.py runs
    python -m evals.pool_live --only 1,6 --runs 3

Every scenario gets a sandbox of its own (work area, registry, .env) and a real top-level agent process (a `generalist`, a
loop agent), which starts real sub-agent processes. A scenario judges from facts the program reports (the started / reusing /
stopped lines, process ids, the registry, times), not from what a model wrote, and has a time limit: one that hangs fails.
A sub-agent is held busy for exactly as long as a scenario wants by having it ask the human and answering late."""
import argparse
import asyncio
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

import httpx
from a2a.helpers import new_text_message
from a2a.types import CancelTaskRequest, SendMessageRequest, TaskState

import skills
from functions import auth, env as values_file, guards, ports, request as requests, skillset
from functions.core.runnable import wait_for_http
from functions.env import works_dir
from functions.serve import connect, consume, send_task

ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(r"^\s*\[[^\]]+\] (started|reusing) sub-agent (\S+) \(pid (\d+)\)")
STOPPED = re.compile(r"stopped sub-agent (\S+) \(pid (\d+)\): (.*)")
DONE = TaskState.TASK_STATE_COMPLETED

WORKER = "bootagents.worker:Worker"
COMMON = {"runnable": WORKER, "description": "A role of the process test.", "use_when": "the process test names it.",
          "avoid_when": "always otherwise.", "input": "the task text", "output": "one line of text"}
ROLES = {
    "pool_echo": ({"kind": "llm", "asks_user": "never", "credentials": "pool_token",
                   "param.word": "string; default=plain; A word the test sets"},
                  "Answer with one line that repeats the task text exactly, including every MARK- word in it. Do nothing else."),
    "pool_asker": ({"kind": "llm", "asks_user": "only if essential information is missing"},
                   "Before anything else call ask_user exactly once, asking which color is wanted. When you have the answer, reply "
                   "with one line: the color, then the task text exactly, including every MARK- word in it."),
    "pool_json": ({"kind": "llm", "asks_user": "never", "returns": "json"},
                  'Answer with only this JSON object: {"answer": "<the task text, including every MARK- word in it>"}'),
    "pool_repeat": ({"kind": "repeat", "asks_user": "never", "worker": "pool_json", "check": "json_check", "max_rounds": "2"},
                    "Runs pool_json until its answer is JSON."),
    "pool_ask_repeat": ({"kind": "repeat", "asks_user": "only if essential information is missing", "worker": "pool_asker",
                         "check": "json_check", "max_rounds": "2"}, "Runs pool_asker."),
}


def delegate(role: str, task: str) -> str:
    """A task for the top agent that has it start exactly one sub-agent. The marker is what the offline stand-in reads."""
    return (f"Call spawn_subagents exactly once with exactly one sub-agent: role {role}, task '{task}'. Then reply with its "
            f"answer unchanged, including every MARK- word. [delegate: {role} -> {task}]")


def echo(mark: str) -> str:
    return delegate("pool_echo", f"Repeat MARK-{mark}")


def asking(mark: str) -> str:
    return delegate("pool_asker", f"Ask which color is wanted, then repeat MARK-{mark}")


def asking_below(mark: str) -> str:
    """Like asking, one level further down: a repeat agent whose worker asks."""
    return delegate("pool_ask_repeat", f"Ask which color is wanted, then repeat MARK-{mark}")


def marks(text: str) -> set:
    return set(re.findall(r"MARK-([A-Za-z0-9]+)", text))


def check(condition, what: str):
    if not condition:
        raise AssertionError(what)


async def until(predicate, seconds: float, what: str):
    """Wait until predicate() is true; it is a failure if that takes longer than `seconds`."""
    end = time.monotonic() + seconds
    while not predicate():
        check(time.monotonic() < end, f"waited {seconds:.0f} s for {what}")
        await asyncio.sleep(0.1)


def memory_mb(pid: int) -> float:
    """The resident memory of a process in MB, 0 if it cannot be told."""
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
            found = re.search(r'"([\d\s.,\xa0]+) K"', out)
            return int(re.sub(r"\D", "", found.group(1))) / 1024 if found else 0.0
        return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    except Exception:
        return 0.0


class Reply:
    def __init__(self, result: dict, lines: list):
        self.state, self.lines = result["state"], lines
        self.text = "\n".join(result["artifacts"]) or result["text"]
        self.tokens = (result.get("tokens") or {}).get("total", 0)
        self.pids = {m.group(2): int(m.group(3)) for line in lines if (m := LINE.match(line))}
        self.how = {m.group(2): m.group(1) for line in lines if (m := LINE.match(line))}


class Held:
    """One task that is running: its questions are answered only when the scenario says so."""
    def __init__(self):
        self.asked, self.go, self.lines, self.task_id = asyncio.Event(), asyncio.Event(), [], None
        self.asked_at = None
        self.job: asyncio.Task | None = None

    async def reply(self) -> Reply:
        return await self.job

    def release(self) -> None:
        self.go.set()


class Stack:
    """A sandbox with a running top-level agent. The environment of this process points into the sandbox while it is open,
    so that skillsets are read from there."""
    def __init__(self, offline: bool, idle: float, lost: float = 15.0):
        self.offline, self.idle, self.lost = offline, idle, lost
        self.box = Path(tempfile.mkdtemp(prefix="pool-test-"))
        self.proc = self.url = None
        self.pids: set = set()
        self.tokens = 0

    async def __aenter__(self):
        works = self.box / "works"
        for name, (more, body) in ROLES.items():
            path = works / "skills" / f"{name}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(skills.dump({**COMMON, **more, "name": name}, body), encoding="utf-8")
        (works / "skillsets").mkdir(parents=True)
        for word in ("apple", "pear"):
            sk = skillset.Skillset(name=f"pool_{word}", values={"word": word}, value_names=frozenset({"word"}))
            (works / "skillsets" / f"pool_{word}.json").write_text(skillset.dump_json(sk), encoding="utf-8")
        self.write_env(pool_token="first-token-value")
        model = values_file.find() if not self.offline else None          # the project's .env, looked for before the sandbox's
        self.saved = dict(os.environ)
        for name in ("BOOTAGENTS_SKILLSET", "BOOTAGENTS_SERVICE_ID", "BOOTAGENTS_TRACE", values_file.MODEL_VAR):
            os.environ.pop(name, None)
        os.environ.update(BOOTAGENTS_NO_ENV_FILE="1", BOOTAGENTS_WORKS=str(works), A2A_REGISTRY=str(self.box / "registry"),
                          BOOTAGENTS_ENV=str(self.box / "values.env"), BOOTAGENTS_IDLE_SECONDS=str(self.idle),
                          BOOTAGENTS_LOST_SECONDS=str(self.lost), PYTHONUTF8="1")
        if model is not None:
            os.environ[values_file.MODEL_VAR] = str(model)               # only the model settings are read from it
        skills.refresh()
        announce = ports.new_announce()
        self.log_file = open(self.box / "agent.log", "wb")
        self.proc = subprocess.Popen([sys.executable, "-m", "bootagents.worker", "generalist", "0", "--announce", announce],
                                     stdout=self.log_file, stderr=self.log_file, cwd=ROOT)
        port = await ports.wait_announced(announce, self.proc, 60)
        self.url = f"http://127.0.0.1:{port}"
        await wait_for_http(f"{self.url}/.well-known/agent-card.json", self.proc, 60)
        return self

    async def __aexit__(self, *exc):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True)
        else:
            self.proc.kill()
        try: self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired: pass
        for pid in self.pids:
            if ports.pid_alive(pid):
                kill(pid)
        self.log_file.close()
        os.environ.clear()
        os.environ.update(self.saved)
        skills.refresh()

    def write_env(self, **values):
        (self.box / "values.env").write_text("".join(f"{n.upper()}={v}\n" for n, v in values.items()), encoding="utf-8")

    def log(self) -> str:
        return (self.box / "agent.log").read_text(encoding="utf-8", errors="replace")

    def stopped(self) -> dict:
        """pid -> why, from what the top agent printed."""
        return {int(m.group(2)): m.group(3) for m in STOPPED.finditer(self.log())}

    def registered(self) -> set:
        """The pids of the sub-agents the registry still lists."""
        out = set()
        for path in (self.box / "registry").glob("*.json"):
            try: entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError): continue
            if entry.get("parent_port") and ports.pid_alive(int(entry["pid"])):
                out.add(int(entry["pid"]))
        return out

    def start(self, text: str, *, skillset_name: str | None = None, task: str | None = None, answer: str = "blue") -> Held:
        """Send a task (or, with `task`, the next request of a running one) and go on; answer its questions when released."""
        held = Held()

        def on_status(state, line):
            if line:
                held.lines.append(line)
                if m := LINE.match(line): self.pids.add(int(m.group(3)))

        def on_task(task_id):
            held.task_id = task_id

        async def ask(question):
            held.asked_at = time.monotonic()
            held.asked.set()
            await held.go.wait()
            held.go.clear()
            return answer

        async def run():
            extra = {}
            if not self.offline:
                extra["request"] = requests.Request(False, guards.from_dict({"max_tokens": 60_000}))
            rules = skillset.get(skillset_name) if skillset_name else None
            result = await send_task(self.url, text, on_status=on_status, ask=ask, skillset=rules, task=task,
                                     on_task=on_task, **extra)
            reply = Reply(result, held.lines)
            self.tokens += reply.tokens
            return reply

        held.job = asyncio.create_task(run())
        return held

    async def run(self, text: str, **kw) -> Reply:
        held = self.start(text, **kw)
        held.go.set()                                      # a question nobody planned for is answered at once
        reply = await held.reply()
        check(reply.state == DONE, f"the task failed: {reply.text[:400]}")
        return reply

    def entries(self) -> list:
        """The registry entries of the sub-agents that are alive."""
        out = []
        for path in (self.box / "registry").glob("*.json"):
            try: entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError): continue
            if entry.get("parent_port") and ports.pid_alive(int(entry["pid"])):
                out.append(entry)
        return out

    def tree(self) -> list:
        """What the organizer says: every task that runs, and the last that ended."""
        return httpx.get(f"{self.url}/organizer/tasks", timeout=10, headers=auth.headers()).json()["tasks"]

    def active(self) -> list:
        return [t for t in self.tree() if t["state"] not in ("finished", "failed", "cancelled", "lost")]

    async def cancel(self, task_id: str):
        client = await connect(self.url)
        try: await client.cancel_task(CancelTaskRequest(id=task_id))
        finally: await client.close()


def suspend(pid: int):
    """Freeze a process: it keeps its port and answers nothing."""
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x0800, False, pid)          # PROCESS_SUSPEND_RESUME
        check(handle, f"cannot open process {pid}")
        ctypes.windll.ntdll.NtSuspendProcess(handle)
        ctypes.windll.kernel32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGSTOP)


def pid_in(held: Held, role: str) -> int:
    """The process of a role, from the lines a running task has sent so far."""
    return next(int(m.group(3)) for line in held.lines if (m := LINE.match(line)) and m.group(2) == role)


def kill(pid: int):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
    else:
        try: os.kill(pid, 9)
        except ProcessLookupError: pass


async def finished(held: Held):
    """(the reply, or None; the error, or None): for a request that is expected not to succeed."""
    try: return await held.reply(), None
    except Exception as e: return None, str(e)


# ---------------------------------------------------------------- the scenarios

async def parallel_tasks(s: Stack):
    """5 tasks sent at once run at the same time, share one sub-agent process, and each answer holds only its own marker."""
    held = [s.start(asking(f"P{i}")) for i in range(5)]
    await asyncio.gather(*[h.asked.wait() for h in held])                  # all five are waiting at the same moment
    for h in held: h.release()
    replies = [await h.reply() for h in held]
    for i, r in enumerate(replies):
        check(r.state == DONE, f"task {i} failed: {r.text[:300]}")
        check(marks(r.text) == {f"P{i}"}, f"task {i} holds the markers {marks(r.text)}")
    check(len({r.pids["pool_asker"] for r in replies}) == 1, f"more than one process: {[r.pids for r in replies]}")
    check(sum(r.how["pool_asker"] == "started" for r in replies) == 1, "the process was not started exactly once")


async def one_process_per_parameter_set(s: Stack):
    """Many tasks, one after another and together, with one parameter set: one process was started."""
    replies = [await s.run(echo(f"R{i}"), skillset_name="pool_apple") for i in range(3)]
    replies += await asyncio.gather(*[s.run(echo(f"S{i}"), skillset_name="pool_apple") for i in range(3)])
    check(len({r.pids["pool_echo"] for r in replies}) == 1, f"pids: {[r.pids for r in replies]}")
    check(sum(r.how["pool_echo"] == "started" for r in replies) == 1, f"starts: {[r.how for r in replies]}")
    check(all(any("word=apple" in line for line in r.lines) for r in replies), "a task did not run with word=apple")


async def two_parameter_sets(s: Stack):
    """Two parameter sets, tasks interleaved: two processes, and every task saw its own value."""
    words = ["apple", "pear", "apple", "pear", "apple", "pear"]
    replies = await asyncio.gather(*[s.run(echo(f"T{i}"), skillset_name=f"pool_{w}") for i, w in enumerate(words)])
    pids = {w: {r.pids["pool_echo"] for r, mine in zip(replies, words) if mine == w} for w in ("apple", "pear")}
    check(len(pids["apple"]) == 1 and len(pids["pear"]) == 1 and pids["apple"] != pids["pear"], f"pids: {pids}")
    for r, w, i in zip(replies, words, range(6)):
        other = "pear" if w == "apple" else "apple"
        check(any(f"word={w}" in l for l in r.lines) and not any(f"word={other}" in l for l in r.lines), f"task {i}: wrong value")
        check(marks(r.text) == {f"T{i}"}, f"task {i} holds the markers {marks(r.text)}")


async def changed_value(s: Stack):
    """A credential changes in .env: the next task gets a new process; the old one stops when it is idle."""
    first = await s.run(echo("C1"))
    s.write_env(pool_token="second-token-value")
    second = await s.run(echo("C2"))
    check(second.pids["pool_echo"] != first.pids["pool_echo"], "the process with the old value was used again")
    await until(lambda: not ports.pid_alive(first.pids["pool_echo"]), s.idle + 20, "the old process to stop")


async def lives_after_its_task(s: Stack):
    """A process is alive after its task, and a later task uses the same one."""
    first = await s.run(echo("L1"))
    await asyncio.sleep(s.idle * 0.3)
    check(ports.pid_alive(first.pids["pool_echo"]), "the process ended with its task")
    second = await s.run(echo("L2"))
    check(second.pids["pool_echo"] == first.pids["pool_echo"] and second.how["pool_echo"] == "reusing", f"{second.how}")


async def stops_when_idle(s: Stack):
    """No work for longer than the idle time: the process is gone, and so is its registry entry."""
    pid = (await s.run(echo("I1"))).pids["pool_echo"]
    since = time.monotonic()
    check(pid in s.registered(), "the kept process is not in the registry")
    await until(lambda: not ports.pid_alive(pid), s.idle + 20, "the idle process to stop")
    lasted = time.monotonic() - since
    check(lasted >= s.idle * 0.8, f"it was stopped after {lasted:.1f} s, the idle time is {s.idle}")
    check(pid not in s.registered(), "it is still registered")
    check("unused for" in s.stopped().get(pid, ""), f"no stop line: {s.stopped()}")


async def work_restarts_the_clock(s: Stack):
    """A task just before the idle time ends uses the same process, and the clock starts over."""
    pid = (await s.run(echo("W1"))).pids["pool_echo"]
    for i in range(3):
        await asyncio.sleep(s.idle * 0.6)                                  # 1.8 idle times in all
        r = await s.run(echo(f"W{i + 2}"))
        check(r.pids["pool_echo"] == pid, f"a new process after {i + 1} pauses of 0.6 idle times")


async def starts_again(s: Stack):
    """A request after the idle stop starts a new process and succeeds."""
    first = await s.run(echo("A1"))
    await until(lambda: not ports.pid_alive(first.pids["pool_echo"]), s.idle + 20, "the idle process to stop")
    second = await s.run(echo("A2"))
    check(second.pids["pool_echo"] != first.pids["pool_echo"] and second.how["pool_echo"] == "started", f"{second.how}")
    check(marks(second.text) == {"A2"}, "wrong answer from the new process")


async def requests_around_the_idle_time(s: Stack):
    """Requests that arrive right when a process is due to stop: none fails."""
    pid = (await s.run(echo("B0"))).pids["pool_echo"]
    for i, offset in enumerate([-0.4, -0.15, 0.0, 0.15, 0.4, -0.05, 0.05]):
        await asyncio.sleep(max(s.idle + offset, 0))
        r = await s.run(echo(f"B{i + 1}"))                                 # the same process or a new one, but it succeeds
        check(marks(r.text) == {f"B{i + 1}"}, f"offset {offset}: {r.text[:200]}")


async def cancel_one_of_two(s: Stack):
    """One of two tasks in the same process is cancelled: the other completes there."""
    a, b = s.start(asking("X1")), s.start(asking("X2"))
    await a.asked.wait(); await b.asked.wait()
    await s.cancel(a.task_id)
    a.release()                                                            # the cancelled one needs no answer any more
    reply, error = await finished(a)
    check(error is not None or reply.state != DONE, "the cancelled task completed")
    b.release()
    other = await b.reply()
    check(other.state == DONE and marks(other.text) == {"X2"}, f"the other task: {other.text[:200]}")
    after = s.start(asking("X3"))
    await after.asked.wait(); after.release()
    third = await after.reply()
    check(third.state == DONE and third.pids["pool_asker"] == other.pids["pool_asker"], f"a new process was needed: {third.how}")


async def killed_process(s: Stack):
    """A kept process is killed by hand: the task that uses it fails without hanging, and the next one gets a new process."""
    first = await s.run(echo("K1"))
    kill(first.pids["pool_echo"])
    await until(lambda: not ports.pid_alive(first.pids["pool_echo"]), 10, "the killed process to be gone")
    second = await s.run(echo("K2"))
    check(second.pids["pool_echo"] != first.pids["pool_echo"], "the dead process was used")
    busy = s.start(asking("K3"))
    await busy.asked.wait()
    pid = next(int(m.group(3)) for line in busy.lines if (m := LINE.match(line)))
    kill(pid)                                                              # while it waits for the human's answer
    busy.release()
    reply, error = await finished(busy)
    check(error is not None or reply.state != DONE, "the task of a killed process succeeded")
    again = s.start(asking("K4"))
    await again.asked.wait(); again.release()
    last = await again.reply()
    check(last.state == DONE and last.pids["pool_asker"] != pid, f"after the kill: {last.text[:200]}")


async def nested_sub_agents(s: Stack):
    """A sub-agent's own sub-agents are kept and reused too, and stop when idle."""
    first = await s.run(delegate("pool_repeat", "Return JSON with MARK-N1"))
    second = await s.run(delegate("pool_repeat", "Return JSON with MARK-N2"))
    check(second.pids["pool_repeat"] == first.pids["pool_repeat"], "the middle agent was not reused")
    check(second.pids["pool_json"] == first.pids["pool_json"] and second.how["pool_json"] == "reusing",
          f"the inner agent was not reused: {first.how} {second.how}")
    await until(lambda: not ports.pid_alive(first.pids["pool_json"]), 2 * s.idle + 40, "the inner process to stop")
    await until(lambda: not s.registered(), s.idle + 40, "every sub-agent to stop")


async def lead_stops(s: Stack):
    """The top agent is stopped: none of the processes it started is left."""
    await s.run(echo("Q1"))
    await s.run(delegate("pool_repeat", "Return JSON with MARK-Q2"))
    check(len([p for p in s.pids if ports.pid_alive(p)]) >= 2, f"nothing was kept: {s.pids}")
    s.proc.kill()
    await until(lambda: not any(ports.pid_alive(p) for p in s.pids), 60, "every process below it to end")


async def soak(s: Stack):
    """Waves of tasks with random pauses around the idle time: all succeed, nothing is left, the top agent does not grow."""
    pick = random.Random(7)
    await s.run(echo("Z0"))
    before = memory_mb(s.proc.pid)
    n = 0
    for _ in range(8):
        wave, sent = [], []
        for _ in range(pick.randint(1, 4)):
            n += 1
            kind = pick.choice(["apple", "pear", "ask"])
            sent.append(n)
            if kind == "ask":
                held = s.start(asking(f"Z{n}"))
                held.go.set()
                wave.append(held.reply())
            else:
                wave.append(s.run(echo(f"Z{n}"), skillset_name=f"pool_{kind}"))
        for number, r in zip(sent, await asyncio.gather(*wave)):
            check(r.state == DONE and marks(r.text) == {f"Z{number}"}, f"task {number}: {r.text[:200]}")
        await asyncio.sleep(pick.uniform(0, s.idle * 1.4))
        check(len(s.registered()) <= 4, f"{len(s.registered())} processes for at most 4 parameter sets")
    await until(lambda: not s.registered(), s.idle + 40, "every sub-agent to stop")
    check(not [p for p in s.pids if ports.pid_alive(p)], "processes are left over")
    after = memory_mb(s.proc.pid)
    check(not before or after < before + 100, f"the top agent grew from {before:.0f} to {after:.0f} MB")


async def requests_in_order(s: Stack):
    """Three requests for one running task run one after another, in order, and each caller gets only its own result."""
    first = s.start(asking("O1"))
    await first.asked.wait()
    second = s.start("Reply with exactly: MARK-O2", task=first.task_id)
    await asyncio.sleep(0.5)
    third = s.start("Reply with exactly: MARK-O3", task=first.task_id)
    await asyncio.sleep(2)
    check(not second.job.done() and not third.job.done(), "a request did not wait for the preceding one")
    done = []
    for h, name in ((second, "second"), (third, "third")):
        h.job.add_done_callback(lambda _, n=name: done.append(n))
    first.release()
    replies = [await first.reply(), await second.reply(), await third.reply()]
    check(all(r.state == DONE for r in replies), f"states: {[(r.state, r.text[:120]) for r in replies]}")
    check("MARK-O1" in replies[0].text and "MARK-O2" not in replies[0].text, f"first: {replies[0].text[:300]}")
    check(marks(replies[1].text) == {"O2"}, f"second: {replies[1].text[:300]}")
    check(marks(replies[2].text) == {"O3"}, f"third: {replies[2].text[:300]}")
    check(done == ["second", "third"], f"order: {done}")


async def not_taken_as_answer(s: Stack):
    """A request sent before a question is asked is not taken as its answer."""
    first = s.start(asking("N1"), answer="turquoise")
    await until(lambda: first.task_id is not None, 30, "the task id")
    second = s.start("Reply with exactly: MARK-N2", task=first.task_id)
    sent = time.monotonic()
    await first.asked.wait()
    check(first.asked_at > sent, "the question came before the second request was sent: nothing was tested")
    await asyncio.sleep(2)
    check(not second.job.done(), "the second request did not wait for the answer")
    first.release()
    one, two = await first.reply(), await second.reply()
    check(one.state == DONE and "turquoise" in one.text.lower(), f"the answer did not reach the agent: {one.text[:300]}")
    check(two.state == DONE and marks(two.text) == {"N2"}, f"second: {two.text[:300]}")


async def preceding_cancelled(s: Stack):
    """The preceding request is cancelled: the waiting ones are refused, not run, and the agent goes on."""
    first = s.start(asking("F1"))
    await first.asked.wait()
    waiting = [s.start("Reply with exactly: MARK-F2", task=first.task_id), s.start("Reply with exactly: MARK-F3", task=first.task_id)]
    await asyncio.sleep(1.5)
    await s.cancel(first.task_id)
    first.release()
    await finished(first)
    for h in waiting:
        reply, error = await asyncio.wait_for(finished(h), 30)
        check(error is not None or reply.state != DONE, f"a waiting request ran: {reply and reply.text[:200]}")
    check((await s.run(echo("F4"))).state == DONE, "the agent does not work after it")


async def shared_between_parents(s: Stack):
    """Two different parents need the same role with the same parameters: one process serves both."""
    first = await s.run(delegate("pool_repeat", "Return JSON with MARK-H1"))       # the parent is the repeat agent
    second = await s.run(delegate("pool_json", "Return JSON with MARK-H2"))        # the parent is the lead
    check(second.pids["pool_json"] == first.pids["pool_json"] and second.how["pool_json"] == "reusing",
          f"two processes: {first.how} {first.pids} {second.how} {second.pids}")


async def parent_process_killed(s: Stack):
    """A parent dies: its task fails, its sub-task is cancelled, and the sub-agent process goes on serving the others."""
    mine = s.start(asking_below("G1"))
    await mine.asked.wait()
    other = s.start(asking("G2"))
    await other.asked.wait()
    parent, shared = pid_in(mine, "pool_ask_repeat"), pid_in(mine, "pool_asker")
    check(pid_in(other, "pool_asker") == shared, "the two parents do not share the process: nothing is tested")
    kill(parent)
    mine.release()
    reply, error = await asyncio.wait_for(finished(mine), 60)
    check(error is not None or reply.state != DONE, "the task of the killed parent succeeded")
    await until(lambda: not any(t["role"] == "pool_ask_repeat" for t in s.active()), 40, "the lead to drop the dead parent")
    await until(lambda: len([t for t in s.active() if t["role"] == "pool_asker"]) == 1, 40, "its sub-task to be cancelled")
    check(ports.pid_alive(shared), "the shared sub-agent went with the dead parent")
    other.release()
    done = await other.reply()
    check(done.state == DONE and marks(done.text) == {"G2"}, f"the other task: {done.text[:300]}")
    again = s.start(asking("G3"))
    await again.asked.wait(); again.release()
    check((await again.reply()).pids["pool_asker"] == shared, "a new process was needed")


async def cancel_reaches_below(s: Stack):
    """Cancelling a task stops every task below it, and no process."""
    held = s.start(asking_below("D1"))
    await held.asked.wait()
    await until(lambda: {t["role"] for t in s.active()} == {"generalist", "pool_ask_repeat", "pool_asker"}, 20,
                "the three levels to show in the tree")
    below = [pid_in(held, "pool_ask_repeat"), pid_in(held, "pool_asker")]
    await s.cancel(held.task_id)
    held.release()
    await asyncio.wait_for(finished(held), 40)
    try: await until(lambda: not s.active(), 30, "every task below to stop")
    except AssertionError as e: raise AssertionError(f"{e}; still there: {s.active()}") from None
    check(all(ports.pid_alive(p) for p in below), "a process was stopped by the cancel")
    check("could not be cancelled" not in s.log(), "a cancel was not taken")


async def frozen_sub_agent(s: Stack):
    """A sub-agent stops answering: the lead kills it, the waiting task gets an error, the next one a new process."""
    held = s.start(asking("J1"))
    await held.asked.wait()
    pid = pid_in(held, "pool_asker")
    suspend(pid)
    held.release()                                                  # the answer goes to a process that cannot take it
    reply, error = await asyncio.wait_for(finished(held), s.lost + 40)
    check(error is not None or reply.state != DONE, "the task of the frozen process succeeded")
    await until(lambda: not ports.pid_alive(pid), 40, "the frozen process to be killed")
    check("stopped answering" in s.stopped().get(pid, ""), f"why it was stopped: {s.stopped()}")
    again = s.start(asking("J2"))
    await again.asked.wait(); again.release()
    last = await again.reply()
    check(last.state == DONE and last.pids["pool_asker"] != pid, f"after the frozen one: {last.text[:200]}")


async def forged_hooks_refused(s: Stack):
    """Messages have no login: a hook that is not the lead of the agent, or a ticket the lead does not know, gets nothing."""
    await s.run(echo("V1"))
    sub = f"http://127.0.0.1:{next(e['port'] for e in s.entries() if e['role'] == 'pool_echo')}"
    lead = int(s.url.rsplit(":", 1)[1])

    async def send(url, hook):
        message = new_text_message("Repeat MARK-V2", role=1)
        if hook: message.metadata.update({"organizer": hook})
        client = await connect(url)
        try: return await asyncio.wait_for(consume(client.send_message(SendMessageRequest(message=message))), 30)
        finally: await client.close()

    for url, hook, why in ((s.url, {"port": lead, "ticket": "x" * 32}, "that lead started"),
                           (sub, None, "no organizer hook"),
                           (sub, {"port": lead + 1, "ticket": "x" * 32}, "not the lead"),
                           (sub, {"port": lead, "ticket": "x" * 32}, "has ended"),
                           (sub, {"port": lead, "ticket": "short"}, "a port and a ticket")):
        r = await send(url, hook)
        check(r["state"] == TaskState.TASK_STATE_FAILED and why in r["text"], f"{hook} to {url}: {r['state']} {r['text'][:200]}")
        check("MARK-V2" not in "".join(r["artifacts"]), "it ran")
    body = {"ticket": "x" * 32, "port": lead, "task": "t", "role": "pool_echo", "state": "accepted"}
    async with httpx.AsyncClient() as h:
        for what, headers in (("lease", {}), ("lease", {"Origin": "http://evil.example"}), ("status", {"Host": "evil.example"}),
                              ("status", {})):
            # with the agents' token, so it is the organizer's own checks (host, origin, ticket) that are tried here
            answer = await h.post(f"{s.url}/organizer/{what}", json=body, headers={**auth.headers(), **headers}, timeout=10)
            refused = answer.status_code == 403 or answer.json().get("cancel")
            check(refused, f"/organizer/{what} {headers} answered {answer.status_code} {answer.text[:200]}")
        for what in ("lease", "release", "status", "tasks"):                # and without the token nothing gets as far as those checks
            answer = await h.post(f"{s.url}/organizer/{what}", json=body, timeout=10)
            check(answer.status_code == 401, f"/organizer/{what} without the token answered {answer.status_code}")
    check((await s.run(echo("V3"))).state == DONE, "the agents do not work after it")


async def live_tree(s: Stack):
    """The lead sees every task of the tree as it runs: who, under whom, and what it waits for."""
    held = s.start(asking("U1"))
    await held.asked.wait()
    await until(lambda: [t["state"] for t in s.active()].count("waiting for you") == 2, 20, "both tasks to wait for the answer")
    rows = {t["role"]: t for t in s.active()}
    check(set(rows) == {"generalist", "pool_asker"}, f"roles: {set(rows)}")
    check(rows["pool_asker"]["parent"] == rows["generalist"]["task"] == held.task_id, "the tree is not connected")
    check((rows["generalist"]["depth"], rows["pool_asker"]["depth"]) == (0, 1), "wrong depth")
    check("MARK-U1" not in json.dumps(s.tree()), "the tree shows task text")
    held.release()
    await held.reply()
    await until(lambda: not s.active(), 20, "the tree to be empty")
    check({t["state"] for t in s.tree()} == {"finished"}, f"ended as {s.tree()}")


frozen_sub_agent.lost = 6.0


SCENARIOS = [parallel_tasks, one_process_per_parameter_set, two_parameter_sets, changed_value, lives_after_its_task,
             stops_when_idle, work_restarts_the_clock, starts_again, requests_around_the_idle_time, cancel_one_of_two,
             killed_process, nested_sub_agents, lead_stops, soak, requests_in_order, not_taken_as_answer, preceding_cancelled,
             shared_between_parents, parent_process_killed, cancel_reaches_below, frozen_sub_agent, forged_hooks_refused, live_tree]


async def run_one(scenario, offline: bool, idle: float, limit: float) -> dict:
    started = time.monotonic()
    out = {"scenario": scenario.__name__, "passed": False, "seconds": 0, "pids": [], "tokens": 0, "why": ""}
    stack = Stack(offline, idle, getattr(scenario, "lost", 15.0))
    try:
        async with stack:
            try:
                await asyncio.wait_for(scenario(stack), limit)
                out["passed"] = True
            except TimeoutError:
                out["why"] = f"HUNG: not done after {limit:.0f} s"
            except Exception as e:
                where = traceback.extract_tb(e.__traceback__)[-1]
                out["why"] = f"{type(e).__name__}: {e} (line {where.lineno})"
            if not out["passed"]:
                out["log"] = stack.log()[-4000:]
    except Exception as e:
        out["why"] = f"the stack did not start or stop: {type(e).__name__}: {e}"
    out.update(seconds=round(time.monotonic() - started, 1), pids=sorted(stack.pids), tokens=stack.tokens)
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m evals.pool_live", description="Test the core mechanisms with real processes.")
    p.add_argument("--offline", action="store_true", help="use the offline stand-in (free)")
    p.add_argument("--only", help="scenario numbers, comma-separated")
    p.add_argument("--runs", type=int, default=1, help="how many times to run them all")
    p.add_argument("--idle", type=float, help="idle time in seconds (default 30 live, 8 offline)")
    p.add_argument("--limit", type=float, default=300.0, help="seconds after which a scenario counts as hung")
    a = p.parse_args(argv)
    if not a.offline and not values_file.value("llm_key"):
        p.error("there is no llm_key in .env: set it, or use --offline")
    idle = a.idle or (8.0 if a.offline else 30.0)
    picked = [int(n) for n in a.only.split(",")] if a.only else range(1, len(SCENARIOS) + 1)
    folder = works_dir() / "evals" / ("pool-" + time.strftime("%Y-%m-%d-%H%M%S"))
    folder.mkdir(parents=True, exist_ok=True)
    results = []
    for run in range(1, a.runs + 1):
        for number in picked:
            r = asyncio.run(run_one(SCENARIOS[number - 1], a.offline, idle, a.limit))
            results.append({"run": run, "number": number, **r})
            print(f"run {run}  {number:>2} {r['scenario']:<32} {'pass' if r['passed'] else 'FAIL'}  {r['seconds']:>6.1f} s  "
                  f"{r['tokens']:>7} tokens  {r['why']}", flush=True)
            (folder / "report.json").write_text(json.dumps({"offline": a.offline, "idle": idle, "results": results}, indent=2),
                                                encoding="utf-8")
    failed = sum(not r["passed"] for r in results)
    print(f"{len(results) - failed} passed, {failed} failed, {sum(r['tokens'] for r in results)} tokens; report in {folder}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
