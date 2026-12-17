"""Where running agents advertise themselves so the monitor, `bootagents-send` and other agents can find them: one
`<port>.json` per agent, written by the agent itself (functions.serve) with its name, role, port, pid, depth and parent.
There is no owner of this folder and no port table: the port in an entry is the one the agent actually got from the OS
(functions.ports), so two entries never share it. Override the folder with the A2A_REGISTRY environment variable (two
separate stacks on one machine give each its own).

Entries are cleaned up by whoever reads them: one whose process no longer exists (a killed agent cannot clean up after
itself, on Windows terminate() runs no cleanup hooks) is removed on sight."""
import json, os, pathlib, tempfile
from functions import ports

def folder() -> pathlib.Path:
    """The registry folder as the environment names it now (A2A_REGISTRY, or a folder in the temp directory)."""
    return pathlib.Path(os.environ.get("A2A_REGISTRY", pathlib.Path(tempfile.gettempdir()) / "bootagents-registry"))


REG = folder()


def entries(prune: bool = True) -> dict[int, dict]:
    """Every registered agent by port. With `prune`, entries whose process is gone are deleted and left out."""
    found = {}
    for f in sorted(REG.glob("*.json")) if REG.exists() else []:
        try:
            d = json.loads(f.read_text())
            port = int(d["port"])
        except Exception:
            continue
        if prune and "pid" in d and not ports.pid_alive(d["pid"]):
            f.unlink(missing_ok=True)
            continue
        found[port] = d
    return found


def find(name: str, top_level: bool = True) -> list[dict]:
    """The registered agents whose role (or name) is `name`; by default only top-level ones (sub-agents come and go)."""
    return [d for d in entries().values()
            if name in (d.get("role"), d.get("name")) and not (top_level and d.get("parent_port"))]
