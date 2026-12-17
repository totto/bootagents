"""Who may talk to an agent: a token shared by the processes of one user, one registry folder.

Every agent listens on 127.0.0.1 and runs tasks for whoever calls it, so without a check any local process, and any web page
that can reach the port (DNS rebinding), could start work on an agent. Now a call must carry `Authorization: Bearer <token>`.

The token is a random value kept in the file `.token` in the registry folder (functions.registry.folder(): the A2A_REGISTRY
environment variable, or a folder in the temp directory; a separate stack gives itself its own). The first process that needs it creates the file, readable by its owner only; the
others read it. Agents, `bootagents-send`, the monitor and the sub-agents of a task are all the same user on the same machine,
so they find it without being handed anything, and the token never goes on a command line, into the environment, into the
registry entries or into a log. A browser page cannot read the file, which is what keeps a web page out.

What this does not do: it does not stop another process of the same user (it can read the file just as well), and it does
not protect a network: a token over plain http is only for 127.0.0.1. Agents on other machines need TLS (see README).

The agent card (`/.well-known/agent-card.json`) is public, as A2A expects; everything else of an agent needs the token."""
import hmac, os, secrets, stat, time
from pathlib import Path

from functions import registry as registry_module

FILE = ".token"
PUBLIC_PATHS = ("/.well-known/agent-card.json", "/dashboard")      # the card, and the static page that asks for the token itself
POSIX = os.name == "posix"


class AuthError(Exception):
    """The token cannot be used safely. The message says why and never contains the token."""


def _private(path: Path, directory: bool) -> None:
    """AuthError unless `path` belongs to this user. On POSIX nobody else may read or change it: a folder of ours that is open
    to others (a umask that makes folders group-writable, or one an older version made) is closed to 700; a token file that is
    open to others is refused, because they may already have read it."""
    if not POSIX: return
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
        raise AuthError(f"{path} is not yours (a link, or made by another user); remove it or set A2A_REGISTRY to a folder of your own")
    if directory and st.st_mode & 0o077:
        path.chmod(0o700)
    elif not directory and st.st_mode & 0o077:
        raise AuthError(f"{path} can be read or changed by other users, so it may be known; delete it and start again")


def token(registry: Path | None = None) -> str:
    """This stack's token, created on first use."""
    registry = registry or registry_module.folder()          # read from the environment each time: a caller and the agents it starts must agree
    registry.mkdir(parents=True, exist_ok=True, mode=0o700)
    _private(registry, directory=True)       # (mkdir's mode is cut by the umask, so this closes the folder if need be)
    path = registry / FILE
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read(path)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_urlsafe(32))
    return _read(path)


def _read(path: Path) -> str:
    """The token in the file; waits a moment for the process that is creating it to finish writing."""
    for _ in range(50):
        _private(path, directory=False)
        value = path.read_text().strip()
        if len(value) >= 32: return value
        time.sleep(0.02)
    raise AuthError(f"{path} is empty or too short; delete it and start again")


def headers(registry: Path | None = None) -> dict[str, str]:
    """The header a call to an agent carries."""
    return {"Authorization": f"Bearer {token(registry)}"}


def accepts(authorization: str | None, registry: Path | None = None) -> bool:
    """Whether an Authorization header value carries this stack's token (compared in constant time)."""
    scheme, _, given = (authorization or "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(given.strip().encode(), token(registry).encode())


class RequireToken:
    """ASGI middleware: a request without the token gets 401 and never reaches the agent."""
    def __init__(self, app, registry: Path | None = None):
        self.app, self.registry = app, registry

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in PUBLIC_PATHS:
            return await self.app(scope, receive, send)
        given = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        if accepts(given, self.registry):
            return await self.app(scope, receive, send)
        body = b'{"error": "this agent needs its token: send Authorization: Bearer <token>"}'
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": body})
