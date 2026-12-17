"""Send one task to a running agent and print its result: you are the human, from the console.

    bootagents-send <port|url|role> "task text"   the agent must already be running (bootagents-dummy, -lead, -worker ...)
                                                  a role (lead, dummy, ...) is looked up in the registry: agents may not be on
                                                  their usual port, because a taken port is replaced by a free one
    "task text" | bootagents-send 9400          the task can also come from stdin

The agent's log lines go to stderr (hide them with -q), so stdout holds only the result and can be piped. Files that came
with the result are saved with -o <folder> (without it they are only named, on stderr). If the agent
asks a question, it is printed to stderr and the answer is read from stdin. A last line "tokens: ..." (stderr) says what the
task cost, sub-agents included. Exit code: 0 completed, 1 the task failed, 2 no agent answering.

--debug writes a record of everything every agent was given, did and answered to a file (one JSON object a line) and says
which. The guardrails (--read-only, --no-network, --no-questions, --max-tokens, --max-seconds, --max-agents, --deny-tool,
--deny-role) hold this task and every agent started for it; they only tighten what the roles already allow."""
import argparse, asyncio, httpx, json, sys, time
from pathlib import Path
from a2a.types import TaskState
from functions import guards, registry, results, tokens
from functions.core.runnable import Runnable
from functions.request import Request
from functions.serve import send_task

FLAGS = ("read_only", "no_network", "no_questions")
NUMBERS = ("max_seconds", "max_tokens", "max_agents")


def err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class Send(Runnable):
    def __init__(self, url: str, task: str, quiet: bool = False, out: str | None = None, request: Request | None = None,
                 debug_file: str | None = None):
        super().__init__()
        self.url, self.task, self.quiet, self.out = url, task, quiet, out
        self.request, self.debug_file = request or Request(), debug_file

    @classmethod
    def from_argv(cls, argv):
        p = argparse.ArgumentParser(prog="bootagents-send", description="Send one task to a running agent.")
        p.add_argument("target", help="the agent's port (for example 9400), its URL, or its role (for example lead)")
        p.add_argument("task", nargs="*", help="the task text; leave out (or give -) to read it from stdin")
        p.add_argument("-q", "--quiet", action="store_true", help="do not show the agent's log lines")
        p.add_argument("-o", "--out", help="a folder to save the result's attachments in (made if missing; nothing is overwritten)")
        p.add_argument("--debug", action="store_true", help="write what every agent was given, did and answered to a file")
        p.add_argument("--debug-file", help="the file for --debug (default: debug-<time>.jsonl here)")
        for name in FLAGS:
            p.add_argument("--" + name.replace("_", "-"), action="store_true", help=f"guardrail {name}")
        for name in NUMBERS:
            p.add_argument("--" + name.replace("_", "-"), type=int, help=f"guardrail {name}")
        p.add_argument("--deny-tool", action="append", help="guardrail: a tool that must not be run (may be repeated)")
        p.add_argument("--deny-role", action="append", help="guardrail: a role that must not work on this (may be repeated)")
        a = p.parse_args(argv)
        held = {name: True for name in FLAGS if getattr(a, name)}
        held.update({name: getattr(a, name) for name in NUMBERS if getattr(a, name) is not None})
        held.update({name: value for name, value in (("deny_tools", a.deny_tool), ("deny_roles", a.deny_role)) if value})
        try: request = Request(a.debug or bool(a.debug_file), guards.from_dict(held))
        except ValueError as e: p.error(str(e))
        debug_file = (a.debug_file or f"debug-{time.strftime('%Y-%m-%d-%H%M%S')}.jsonl") if request.debug else None
        if "://" in a.target: url = a.target.rstrip("/")
        elif a.target.isdigit(): url = f"http://127.0.0.1:{a.target}"
        else:
            found = registry.find(a.target)
            if not found: p.error(f"no running agent with the role {a.target!r}; give a port number or a URL")
            if len(found) > 1: p.error(f"several agents run {a.target!r}, on ports {', '.join(str(d['port']) for d in found)}: give one")
            url = f"http://127.0.0.1:{found[0]['port']}"
        task = " ".join(a.task) if a.task and a.task != ["-"] else sys.stdin.read()
        task = task.lstrip("﻿").strip()                  # PowerShell puts a byte-order mark in front of piped text
        if not task: p.error("no task given")
        return cls(url, task, a.quiet, a.out, request, debug_file)

    def run(self):
        for stream in (sys.stdout, sys.stderr): stream.reconfigure(errors="replace")   # odd characters must not crash it
        sys.exit(asyncio.run(self.session()))

    async def session(self) -> int:
        try:
            httpx.get(f"{self.url}/.well-known/agent-card.json", timeout=5.0).raise_for_status()
        except Exception:
            err(f"no agent answering at {self.url}; start one first, for example: bootagents-dummy")
            return 2
        t0 = time.time()
        def on_status(state, text):
            if text and not self.quiet: err(f"[+{time.time() - t0:4.1f}s] {text}")
        async def ask(question):
            err(f"\n  ? {question}")
            try: return (await asyncio.to_thread(input, "  your answer> ")).strip() or "no preference"
            except EOFError: return "no preference"
        asked, log = {}, None
        if not self.request.is_default:
            asked["request"] = self.request
        if self.debug_file:
            try: log = open(self.debug_file, "x", encoding="utf-8")          # never over a file that is there
            except OSError as e:
                err(f"cannot write the debug file: {e}")
                return 1
            asked["on_debug"] = lambda record: print(json.dumps(record, ensure_ascii=False), file=log, flush=True)
        try:
            r = await send_task(self.url, self.task, on_status=on_status, ask=ask, **asked)
        finally:
            if log:
                log.close()
                err(f"debug records: {Path(self.debug_file).resolve()}")
        cost = tokens.describe(r.get("tokens"))                  # what the task cost, sub-agents included; nothing if no model ran
        if r["state"] == TaskState.TASK_STATE_COMPLETED:
            print("\n".join(r["artifacts"]) or r["text"], flush=True)
            saved = self.save(r.get("attachments") or [])
            if cost: err(f"tokens: {cost}")
            return 0 if saved else 1
        err(f"FAILED: {r['text'] or r['state']}")
        if cost: err(f"tokens: {cost}")
        return 1


    def save(self, attachments) -> bool:
        """Write the attachments to --out, under a new name where one is taken. False if one could not be written."""
        if not attachments:
            return True
        if not self.out:
            err("attachments (give -o <folder> to save them): " + results.describe(attachments))
            return True
        try:
            folder = Path(self.out)
            folder.mkdir(parents=True, exist_ok=True)
            for a in attachments:
                path, n = folder / a.name, 1
                while path.exists():
                    n += 1
                    path = folder / f"{Path(a.name).stem}-{n}{Path(a.name).suffix}"
                with path.open("xb") as file:
                    file.write(a.data)
                err(f"attachment: {path}")
        except OSError as e:
            err(f"could not save the attachments: {e}")
            return False
        return True


main = Send.main

if __name__ == "__main__":
    main()
