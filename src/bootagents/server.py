"""Start the whole thing and leave it running: the monitor page (http://127.0.0.1:9000), the lead agent (port 9300) and the
context agent (port 9500), which writes a summary after each step of a task. Open the page, pick an agent, write a task
and send it; the agent's log, questions, context and result show up on the page. Those are the ports each prefers; one that
is taken is replaced by a free port the OS picks, and the address printed at start-up is the real one.

    bootagents-server                     (Ctrl+C stops it and everything it started)
    bootagents-server --reload            (development: restarts everything when a .py or .md file of the source changes)

Other top-level agents (bootagents-dummy, bootagents-worker <role> <port>) show up in the page's agent list once they run."""
import argparse, asyncio, signal, sys, time
from pathlib import Path
from functions import llm, ports
from functions.core.runnable import Runnable, wait_for_http
from bootagents.context import Context
from bootagents.lead import Lead
from client.monitor import Monitor


# --reload watches the code the processes were started from. The page's own files (client/webui/) are read from disk on every request, so a
# change there needs only a reload of the browser tab; user skills (works/skills) are re-read by the agents; neither restarts anything.
WATCHED = ("bootagents", "client", "functions", "handlers", "skills")           # folders of src/
SUFFIXES = {".py", ".md"}                                              # code, and the skill definitions
POLL = 0.5                                                             # seconds between looks at the files
QUIET = 0.6                                                            # a change is acted on once the files have stopped changing this long


def source_root() -> Path:
    """The `src` folder this code runs from (the editable install)."""
    return Path(__file__).resolve().parent.parent


def snapshot(root: Path) -> dict[str, int]:
    """The watched files and when each was last changed (relative path -> mtime in ns)."""
    seen = {}
    for folder in WATCHED:
        for path in (root / folder).rglob("*"):
            if path.suffix in SUFFIXES and "__pycache__" not in path.parts:
                try: seen[path.relative_to(root).as_posix()] = path.stat().st_mtime_ns
                except OSError: pass                                   # deleted while looking
    return seen


def changed(before: dict[str, int], after: dict[str, int]) -> list[str]:
    """The files that were added, removed or changed between two snapshots, sorted."""
    return sorted(n for n in before.keys() | after.keys() if before.get(n) != after.get(n))


class Server(Runnable):
    def __init__(self, reload: bool = False):
        super().__init__()
        self.reload = reload

    @classmethod
    def from_argv(cls, argv):
        p = argparse.ArgumentParser(prog="bootagents-server", description="Start the page, the lead and the context agent and keep them running.")
        p.add_argument("--reload", action="store_true", help="development: restart everything when a .py or .md file under src/ changes")
        return cls(p.parse_args(argv).reload)

    def start(self) -> list:
        """Start the three processes and report where they are. RuntimeError (after stopping them) if one does not come up."""
        notes = [ports.new_announce() for _ in range(3)]
        procs = [Monitor.popen(announce=notes[0]), Lead.popen(announce=notes[1]), Context.popen(announce=notes[2])]
        try:
            page, lead, context = asyncio.run(self.wait_until_up(procs, notes))
        except BaseException:
            self.stop(procs)
            raise
        print(f"mode: {'LIVE Claude' if llm.configured() else 'OFFLINE stand-in'}\n"
              f"page: http://127.0.0.1:{page}   (lead on {lead}, context on {context}; Ctrl+C to stop)", flush=True)
        return procs

    @staticmethod
    def stop_on_terminate():
        """Treat SIGTERM (`kill`, `systemctl stop`, `docker stop`, a test's terminate()) like Ctrl+C: the run loops below end and
        stop the monitor, the lead and the context agent. Without this the signal ends only this process and leaves them running,
        holding their ports. (Windows has no catchable SIGTERM; there a stop is a hard kill of this process only.)"""
        def terminate(signum, frame):
            raise KeyboardInterrupt
        if hasattr(signal, "SIGTERM") and sys.platform != "win32":
            signal.signal(signal.SIGTERM, terminate)

    def run(self):
        self.stop_on_terminate()
        if self.reload:
            if getattr(sys, "frozen", False):
                print("--reload watches the source files and is for development; the packaged exe has none", file=sys.stderr, flush=True)
                sys.exit(2)
            return self.run_reloading()
        procs = []
        try:
            procs = self.start()
            while all(p.poll() is None for p in procs):
                time.sleep(0.5)
            print("a process stopped unexpectedly; shutting down", file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            pass
        except RuntimeError as e:                                  # for example: a process exited before it was up
            print(f"could not start: {e}", file=sys.stderr, flush=True)
            sys.exit(1)
        finally:
            self.stop(procs)

    def run_reloading(self):
        """Run, and start everything again whenever a watched file changes. A start that fails (a syntax error, say) or a process
        that dies does not end the server: it says so and waits for the next change to a file."""
        root = source_root()
        print(f"reload: watching .py and .md files in {', '.join(WATCHED)} under {root}", flush=True)
        seen = snapshot(root)
        try:
            while True:
                procs = []
                try:
                    try: procs = self.start()
                    except RuntimeError as e:
                        print(f"could not start: {e}\nfix it and save: the server starts again on the next change", file=sys.stderr, flush=True)
                    names, seen = self.wait_for_change(root, seen, procs)
                finally:
                    self.stop(procs)
                print(f"changed: {', '.join(names[:5])}{' ...' if len(names) > 5 else ''}; restarting", flush=True)
        except KeyboardInterrupt:
            pass

    @staticmethod
    def wait_for_change(root: Path, seen: dict[str, int], procs: list, sleep=time.sleep) -> tuple[list[str], dict[str, int]]:
        """Block until a watched file differs from `seen` and has stopped changing; returns (the changed files, the new snapshot).
        A process of `procs` that dies is reported once, and then the files are still waited for."""
        reported = False
        while True:
            sleep(POLL)
            if procs and not reported and any(p.poll() is not None for p in procs):
                print("a process stopped unexpectedly; the server restarts on the next change to a file", file=sys.stderr, flush=True)
                reported = True
            now = snapshot(root)
            if now == seen:
                continue
            while True:                                            # an editor saves in bursts: wait until the files hold still
                sleep(QUIET)
                again = snapshot(root)
                if again == now: break
                now = again
            return changed(seen, now), now

    @staticmethod
    async def wait_until_up(procs, notes) -> list[int]:
        """The real ports of the page, the lead and the context agent, once all three answer."""
        page, lead, context = await asyncio.gather(*[ports.wait_announced(n, p) for n, p in zip(notes, procs)])
        monitor, lead_proc, context_proc = procs
        await asyncio.gather(wait_for_http(f"http://127.0.0.1:{page}/api/agents", monitor),
                             wait_for_http(f"http://127.0.0.1:{lead}/.well-known/agent-card.json", lead_proc),
                             wait_for_http(f"http://127.0.0.1:{context}/.well-known/agent-card.json", context_proc))
        return [page, lead, context]


main = Server.main

if __name__ == "__main__":
    main()
