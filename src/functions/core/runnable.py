"""Base class for everything that can be started as its own process (lead, worker, monitor, demo).

A subclass implements run(), and overrides from_argv() if it takes command-line arguments (call super().__init__()
from its own __init__). Exposing `main = MyRunnable.main` in its module gives a console-script / `python -m` entry
point, and `MyRunnable.popen(...)` starts it as a child process from anywhere.

The basics every runnable shares live here:
  - process context: port, depth, budget and parent_port, with the common command-line flags (context_parser)
  - a log buffer (log / record) whose lines carry the runnable's label and depth
  - child processes: spawn_child starts a runnable one level deeper wired back to this one, stop ends them
  - the parent watch: a child exits on its own when the runnable that started it stops answering
  - credentials: a runnable names the credentials it needs (credential_names); a top-level one reads them from
    .env at startup, a child is handed what its parent holds on its stdin (see functions.vault)"""
import argparse, asyncio, collections, importlib, os, socket, subprocess, sys, threading, time
from abc import ABC, abstractmethod
from pathlib import Path
import httpx
from functions import auth, filters, env, ports, vault
from functions.task import MAX_AGENTS, format_log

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
    check = check or (lambda: httpx.get(f"http://127.0.0.1:{port}/status", timeout=1.5, headers=auth.headers()).status_code == 200)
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
        if runnable.parent_port: watch_parent(runnable.parent_port)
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
        return self.record(format_log(self.label, self.depth, text))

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

    @staticmethod
    def stop(procs: list[subprocess.Popen]) -> None:
        """End child processes: ask them to stop, wait, and kill any that do not."""
        for p in procs: p.terminate()
        for p in procs:
            try: p.wait(timeout=10)
            except Exception: p.kill()
