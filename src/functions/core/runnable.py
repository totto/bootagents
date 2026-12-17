"""Base class for everything that can be started as its own process (lead, worker, monitor, demo).

A subclass implements run(), and overrides from_argv() if it takes command-line arguments (call super().__init__()
from its own __init__). Exposing `main = MyRunnable.main` in its module gives a console-script / `python -m` entry
point, and `MyRunnable.popen(...)` starts it as a child process from anywhere.

The basics every runnable shares live here:
  - process context: port, depth, budget and parent_port, with the common command-line flags (context_parser)
  - a log buffer (log / record) whose lines carry the runnable's label and depth
  - child processes: spawn_child starts a runnable one level deeper wired back to this one, stop ends them
  - kept child processes: lease_child gives a process for a key (a new one only if there is none), release_child gives it
    back; one that nobody uses for BOOTAGENTS_IDLE_SECONDS is stopped
  - the parent watch: a child exits on its own when the runnable that started it stops answering
  - credentials: a runnable names the credentials it needs (credential_names); a top-level one reads them from
    .env at startup, a child is handed what its parent holds on its stdin (see functions.vault)"""
import argparse, asyncio, collections, importlib, os, socket, subprocess, sys, threading, time
import contextvars
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
import httpx
from functions import filters, env, ports, vault
from functions.task import MAX_AGENTS, format_log

IDLE_VAR = "BOOTAGENTS_IDLE_SECONDS"  # how long a kept child process may go unused before it is stopped (0: at once)
IDLE_SECONDS = 300.0
MAX_IDLE = 12                          # unused processes one runnable keeps; the longest unused is stopped first
PROBE_SECONDS = 10.0                   # an unused process must answer within this before it is used again

# the log indent of the task a coroutine works on: a process can serve tasks at different depths (None: the process's own)
INDENT: contextvars.ContextVar = contextvars.ContextVar("log_indent", default=None)


def idle_seconds() -> float:
    """BOOTAGENTS_IDLE_SECONDS, or the default if it is not set or not a number from 0."""
    try: seconds = float(os.environ.get(IDLE_VAR, "").strip() or IDLE_SECONDS)
    except ValueError: return IDLE_SECONDS
    return seconds if seconds >= 0 else IDLE_SECONDS


@dataclass(eq=False)
class Child:
    """A kept child process. `users` counts the tasks running in it."""
    key: str
    name: str                                    # for the log lines
    proc: object = None
    port: int = 0
    users: int = 0
    idle_since: float = 0.0
    starting: "asyncio.Task | None" = None
    granted: frozenset = frozenset()             # the names of the credentials it was handed

    @property
    def pid(self):
        return getattr(self.proc, "pid", "?")

    def alive(self) -> bool:
        poll = getattr(self.proc, "poll", None)
        return poll is None or poll() is None


EMBEDDED_FLAG = "--skills-stdin"      # on the command line of a child that is handed its skillset's own roles, on its stdin after the credentials


def resolve_runnable(path: str) -> "type[Runnable]":
    """The runnable class a skill names ("module.path:Class"), imported on demand. This is how a loop agent finds the
    code to start for a role: the skill file says which runnable it is, so nothing here imports from bootagents."""
    module, _, name = path.partition(":")
    try:
        cls = getattr(importlib.import_module(module), name, None)
    except ImportError as e:
        raise ValueError(f"runnable {path!r}: cannot import {module!r} ({e})") from e
    if not (isinstance(cls, type) and issubclass(cls, Runnable)):
        raise ValueError(f"runnable {path!r} is not a Runnable subclass")
    return cls


def free_port() -> int:
    """A port that is free right now. Racy: another process can take it before you use it, so agents do not use this (they
    bind their own port, Runnable.listen); it is for scripts and tests that need a number before starting something."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]

async def child_port(proc, timeout: float = 30.0) -> int:
    """The port a child started by spawn_child (without a fixed port) got from the OS, once it has announced it."""
    return await ports.wait_announced(proc.announce_file, proc, timeout)

async def wait_for_http(url: str, proc=None, timeout: float = 30.0) -> None:
    """Wait until url answers. Fails fast if its process (proc) has already exited: on Windows a connection to a
    closed local port takes ~2s to fail, so retrying alone would take minutes."""
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient() as h:
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(f"{url} will not come up: its process exited with code {proc.returncode}")
            try: await h.get(url, timeout=1.0); return
            except Exception: await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} never came up")

def watch_parent(port: int, interval: float = 2.0, misses: int = 3, check=None, on_dead=None) -> threading.Thread:
    """Exit this process if the parent on this port stops answering, so a crashed parent leaves no orphans behind."""
    check = check or (lambda: httpx.get(f"http://127.0.0.1:{port}/status", timeout=1.5).status_code == 200)
    on_dead = on_dead or (lambda: os._exit(0))
    def loop():
        bad = 0
        while True:
            time.sleep(interval)
            try: ok = check()
            except Exception: ok = False
            bad = 0 if ok else bad + 1
            if bad >= misses: on_dead(); return
    t = threading.Thread(target=loop, daemon=True); t.start()
    return t


class Runnable(ABC):
    # process context (set by the subclass; the defaults describe a root process that does not serve)
    port: int | None = None             # the port this process serves on, if any (a wish until listen() has run, then the real one)
    announce_file: str | None = None    # where to tell the parent which port this process got (--announce)
    depth: int = 0                      # 0 for the root; one more for each level below it
    budget: int = MAX_AGENTS            # sub-processes this one and its descendants may still start
    parent_port: int | None = None      # the port of the runnable that started this one

    def __init__(self):
        self.logs = collections.deque(maxlen=50)
        self.children: dict[str, Child] = {}                 # the kept child processes, by key
        self.reaper: "asyncio.Task | None" = None

    @property
    def label(self) -> str:
        """How this runnable names itself in log lines."""
        return type(self).__name__.lower()

    @abstractmethod
    def run(self) -> None:
        """Do the work of this process; return when it is finished."""

    @classmethod
    def from_argv(cls, argv: list[str]) -> "Runnable":
        """Build an instance from command-line arguments (default: no arguments)."""
        return cls()

    def credential_names(self) -> tuple[str, ...]:
        """The credentials this runnable needs, by name. None by default; an agent takes them from its skill."""
        return ()

    @classmethod
    def main(cls, argv: list[str] | None = None) -> None:
        """Process entry point: parse arguments, take the credentials it needs, watch the parent (if there is one), run.
        Credentials come from the parent on stdin (when it started this process with the vault flag) or, for a top-level
        process, from .env. Only the names this runnable declares are kept, and they are never put into os.environ."""
        argv = list(sys.argv[1:] if argv is None else argv)
        announce, argv = ports.take_option(argv, "--announce")
        handed, carried = vault.FLAG in argv, EMBEDDED_FLAG in argv
        given = vault.read_handoff(sys.stdin.buffer) if handed else {}              # (the credentials come first, then the roles)
        if carried:                                                                 # the roles of the skillset, before the agent is built
            import skills
            skills.adopt(sys.stdin.buffer.readline(skills.MAX_EMBEDDED_WIRE + 1).decode("utf-8"))
        runnable = cls.from_argv([a for a in argv if a not in (vault.FLAG, EMBEDDED_FLAG)])
        runnable.announce_file = announce
        wanted = runnable.credential_names()
        if handed: vault.hold(given)                                          # the parent chose what this role may have
        elif wanted and not runnable.parent_port: vault.hold_from_file(wanted)
        if runnable.parent_port:
            own = type(runnable).orphaned is not Runnable.orphaned
            watch_parent(runnable.parent_port, **({"on_dead": runnable.orphaned} if own else {}))
        runnable.run()

    @classmethod
    def popen(cls, *args, credentials: dict[str, str] | None = None, announce: str | None = None,
              embedded: str | None = None) -> subprocess.Popen:
        """Start this runnable in a new Python process: python -m <module of cls> <args...>.
        Works from inside a process that was itself started with `python -m <module>` (where the class's module is
        reported as __main__) by looking up the real module name. `credentials` (name -> value) are written to the new
        process's stdin and nowhere else: not its command line, its environment or any message. With `announce` (a path from
        functions.ports.new_announce) the process writes the port it got there (ports.wait_announced reads it). `embedded` is the
        text of the roles the skillset defines (skills.embedded_wire): one more line on stdin, which the process adopts before it
        builds its agent."""
        module = cls.__module__
        if module == "__main__":
            spec = getattr(sys.modules["__main__"], "__spec__", None)
            if spec is None:
                raise RuntimeError(f"cannot start {cls.__name__}: run it with `python -m <module>`, not as a script")
            module = spec.name
        exe, environment = cls.launcher()
        extra = {} if environment is None else {"env": environment}          # only another exe needs its own environment
        cmd = [exe, "-m", module, *map(str, args)] + (["--announce", announce] if announce else [])
        if not credentials and not embedded:
            proc = subprocess.Popen(cmd, **extra)
        else:
            proc = subprocess.Popen(cmd + [vault.FLAG] + ([EMBEDDED_FLAG] if embedded else []), stdin=subprocess.PIPE, **extra)
            if embedded: vault.hand_over(proc, credentials or {}, extra=embedded)
            else: vault.hand_over(proc, credentials)
        return proc

    # ---- the port
    def listen(self) -> socket.socket:
        """Open this process's listening socket. self.port is the port it would like (a fixed one such as 9300, or 0 for any);
        if that is taken the OS gives another, which is logged, becomes self.port and is what the parent is told (--announce).
        The socket is already listening, so the port is ours from here on; hand it to the server."""
        sock = ports.bind(self.port or 0)
        real = sock.getsockname()[1]
        if self.port and real != self.port:
            line = self.log(f"port {self.port} is busy; listening on {real} instead")
            print(line, file=sys.stderr, flush=True)
        self.port = real
        if self.announce_file:
            ports.announce(self.announce_file, real)
        return sock

    # The name of the separate PyInstaller build that runs this runnable (a sibling of the main build's folder), or None for
    # the main build. A runnable with a heavy dependency (a browser, say) sets it, so the main exe stays small. Python
    # itself ignores it: from source every runnable starts as `python -m <module>`.
    executable: str | None = None

    @classmethod
    def launcher(cls) -> tuple[str, dict | None]:
        """The program that starts this runnable, and the environment to give it (None: the same as this process)."""
        if not (cls.executable and getattr(sys, "frozen", False)):
            return sys.executable, None
        me = Path(sys.executable).resolve()
        if me.stem == cls.executable:
            return str(me), None
        exe = me.parent.parent / cls.executable / (cls.executable + me.suffix)
        if not exe.is_file():
            raise RuntimeError(f"{cls.executable}{me.suffix} was not found at {exe}: build it with "
                               f"`pyinstaller bootagents.spec --noconfirm` and keep the dist folders side by side")
        return str(exe), {**os.environ, env.HOME_VAR: str(env.ROOT)}      # it reads .env and works/ where we do

    # ---- process context on the command line
    @classmethod
    def context_parser(cls) -> argparse.ArgumentParser:
        """A parser that already knows the context flags spawn_child passes to its children."""
        p = argparse.ArgumentParser(prog=cls.__module__)
        p.add_argument("--depth", type=int, default=0)
        p.add_argument("--budget", type=int, default=MAX_AGENTS)
        p.add_argument("--parent-port", type=int)
        return p

    # ---- logging
    def record(self, line: str) -> str:
        """Keep an already formatted log line (for the monitor) and return it, with any credential value replaced
        and what the task's result filter takes out."""
        line = filters.out(vault.scrub(line))
        self.logs.append(line)
        return line

    def log(self, text: str) -> str:
        """Format a log line from this runnable (label and depth-indented), keep it, and return it."""
        depth = INDENT.get()
        return self.record(format_log(self.label, self.depth if depth is None else depth, text))

    # ---- child processes
    def spawn_child(self, cls: "type[Runnable]", *args, port: int | None = None, budget: int, credentials=(),
                    embedded: str | None = None) -> subprocess.Popen:
        """Start `cls` as a child one level deeper, running: python -m <cls> <args> <port> --depth --budget --parent-port.
        Without `port` the child takes any port from the OS and announces it: `await child_port(proc)` is the number. With
        one, the child wants that port (and falls back if it is taken; the announcement is then the only way to know).
        `credentials` are the names the child needs; it is handed those this process holds, on its stdin (see vault).
        `embedded` is the text of the skillset's own roles, handed down the same way."""
        note = ports.new_announce() if port is None else None
        proc = cls.popen(*args, 0 if port is None else port, "--depth", self.depth + 1, "--budget", budget,
                         "--parent-port", self.port, credentials=vault.grant(credentials), **({"announce": note} if note else {}),
                         **({"embedded": embedded} if embedded else {}))
        if note: proc.announce_file = note                                # child_port(proc) reads the port from here
        return proc

    # ---- kept child processes
    async def lease_child(self, key: str, name: str, start) -> "tuple[Child, bool]":
        """(the process for `key`, whether it was there already). `start` is an async function that returns (process, port)
        once the process serves; it runs only when there is none, and once however many ask at the same time. Give the
        process back with release_child."""
        child = self.children.get(key)
        if child is not None and child.starting is None and not await self.usable(child):
            child = self.children.get(key)                   # (another task may have replaced it meanwhile)
        reused = child is not None
        if child is None:
            child = self.children[key] = Child(key, name)
            child.starting = asyncio.ensure_future(self.start_kept(child, start))
        child.users += 1
        self.watch()
        try:
            if child.starting is not None:
                await asyncio.shield(child.starting)         # a caller that gives up does not stop it for the others
        except BaseException:
            self.release_child(child)
            raise
        return child, reused

    async def start_kept(self, child: Child, start) -> None:
        try:
            child.proc, child.port = await start()
        except BaseException:
            if self.children.get(child.key) is child: del self.children[child.key]
            raise
        finally:
            child.starting = None
        if child.users <= 0: self.rest(child)                # everyone who asked for it gave up

    async def usable(self, child: Child) -> bool:
        """Whether a kept process can take more work: it is alive and, when nobody is using it, it answers. One that cannot
        is discarded (never one that others are working in: a busy process may be slow to answer)."""
        if not child.alive():
            self.discard_child(child, "it has ended")
            return False
        if child.users > 0 or not child.port or getattr(child.proc, "pid", None) is None:
            return True
        child.users += 1                                     # it is not idle while it is asked
        try:
            async with httpx.AsyncClient() as h:
                await h.get(f"http://127.0.0.1:{child.port}/status", timeout=PROBE_SECONDS)
            return True
        except Exception:
            self.discard_child(child, "it did not answer")
            return False
        finally:
            child.users -= 1

    def release_child(self, child: Child) -> None:
        child.users -= 1
        if child.users <= 0 and child.starting is None:
            self.rest(child)

    def rest(self, child: Child) -> None:
        """Nobody uses it: stop it now (no idle time) or when it has been unused long enough."""
        if self.children.get(child.key) is not child:        # discarded already
            return
        child.idle_since = time.monotonic()
        seconds = idle_seconds()
        if self.busy(child):                                 # it still reports work: the reaper looks again
            self.watch()
            return
        if seconds <= 0:
            self.discard_child(child, "it is not kept")
            return
        unused = sorted((c for c in self.children.values() if c.users <= 0 and c.starting is None and not self.busy(c)),
                        key=lambda c: c.idle_since)
        for old in unused[:max(0, len(unused) - MAX_IDLE)]:
            self.discard_child(old, f"more than {MAX_IDLE} unused processes")
        self.watch()

    def watch(self) -> None:
        """Have the reaper running while there are kept processes."""
        loop = asyncio.get_running_loop()
        if self.reaper is None or self.reaper.done() or self.reaper.get_loop() is not loop:
            self.reaper = loop.create_task(self.reap())

    def discard_child(self, child: Child, why: str) -> None:
        """Take a kept process out of use and stop it."""
        if self.children.get(child.key) is not child:
            return
        del self.children[child.key]
        print(self.log(f"stopped sub-agent {child.name} (pid {child.pid}): {why}"), file=sys.stderr, flush=True)
        self.discarded(child)
        if child.proc is None:
            return
        if idle_seconds() <= 0:
            self.stop([child.proc])
        else:                                                # stopping waits for the process: not on the event loop
            threading.Thread(target=self.stop, args=([child.proc],), daemon=True).start()

    async def reap(self) -> None:
        """Stop the processes that have been unused for the idle time, while there are kept processes."""
        while self.children:
            seconds = idle_seconds()
            await asyncio.sleep(min(1.0, max(seconds / 10, 0.05 if seconds > 0 else 0.2)))
            self.check_health()
            now = time.monotonic()
            for child in list(self.children.values()):
                if child.starting is not None:
                    continue
                if not child.alive():                        # dead: whoever uses it must hear of it
                    self.discard_child(child, "it has ended")
                elif child.users <= 0 and not self.busy(child) and now - child.idle_since >= seconds:
                    self.discard_child(child, f"unused for {now - child.idle_since:.0f} s")

    # ---- what an agent knows about its kept processes (an organizer hears from the tasks in them)
    def busy(self, child: Child) -> bool:
        return False

    def discarded(self, child: Child) -> None:
        pass

    def check_health(self) -> None:
        pass

    def orphaned(self) -> None:
        """The runnable that started this one is gone."""
        os._exit(0)

    @staticmethod
    def stop(procs: list[subprocess.Popen], grace: float = 10) -> None:
        """End child processes: ask them to stop, wait `grace` seconds for each, and kill any that do not. A killed process is
        waited for too: until its parent does, it stays a zombie that still has a process id (functions.ports.pid_alive says it
        is alive), so a frozen process that was killed would look as if it were still there."""
        for p in procs: p.terminate()
        for p in procs:
            try: p.wait(timeout=grace)
            except Exception:
                p.kill()
                try: p.wait(timeout=grace)
                except Exception: pass                     # it cannot be reaped (a process stuck in the kernel): nothing more to do
