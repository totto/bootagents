"""The token every call to an agent carries (functions.auth): where it lives, who may use it, and that the middleware
keeps out a call without it. The middleware is tested over real HTTP calls to a small Starlette app."""
import os, stat, threading
import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.middleware import Middleware

from functions import auth

posix_only = pytest.mark.skipif(os.name != "posix", reason="file modes are a POSIX thing")


@pytest.fixture
def registry(tmp_path):
    return tmp_path / "registry"


# ---------------------------------------------------------------- the token and its file

def test_the_token_is_random_long_and_the_same_every_time_in_one_registry(registry):
    first = auth.token(registry)
    assert len(first) >= 32 and first == auth.token(registry)
    assert auth.token(registry / "other") != first                      # a second stack has its own


@posix_only
def test_the_token_file_and_folder_can_only_be_used_by_the_owner(registry):
    auth.token(registry)
    assert stat.S_IMODE((registry / auth.FILE).stat().st_mode) == 0o600
    assert stat.S_IMODE(registry.stat().st_mode) & 0o077 == 0


@posix_only
@pytest.mark.parametrize("mode", [0o640, 0o644, 0o604, 0o666])
def test_a_token_file_that_others_can_read_is_refused_and_the_token_is_not_in_the_message(registry, mode):
    secret = auth.token(registry)
    (registry / auth.FILE).chmod(mode)
    with pytest.raises(auth.AuthError) as e:
        auth.token(registry)
    assert secret not in str(e.value) and "delete it" in str(e.value)


@posix_only
@pytest.mark.parametrize("mode", [0o755, 0o775, 0o777])
def test_a_folder_of_ours_that_others_can_enter_is_closed_and_the_token_stays_the_same(registry, mode):
    secret = auth.token(registry)
    registry.chmod(mode)
    assert auth.token(registry) == secret
    assert stat.S_IMODE(registry.stat().st_mode) == 0o700


@posix_only
def test_a_token_file_that_is_a_link_is_refused(registry, tmp_path):
    registry.mkdir(mode=0o700)
    target = tmp_path / "planted"
    target.write_text("x" * 40)
    (registry / auth.FILE).symlink_to(target)
    with pytest.raises(auth.AuthError, match="not yours"):
        auth.token(registry)


def test_a_token_file_that_is_too_short_is_refused(registry):
    registry.mkdir(mode=0o700)
    path = registry / auth.FILE
    path.write_text("short")
    path.chmod(0o600)
    with pytest.raises(auth.AuthError, match="empty or too short"):
        auth.token(registry)


def test_processes_that_start_together_all_get_the_same_token(registry):
    found, errors = [], []

    def ask():
        try: found.append(auth.token(registry))
        except Exception as e: errors.append(e)
    threads = [threading.Thread(target=ask) for _ in range(12)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert not errors and len(set(found)) == 1 and len(found) == 12


def test_the_header_carries_the_token_as_a_bearer_token(registry):
    assert auth.headers(registry) == {"Authorization": f"Bearer {auth.token(registry)}"}


# ---------------------------------------------------------------- what is accepted

@pytest.mark.parametrize("make, ok", [
    (lambda t: f"Bearer {t}", True),
    (lambda t: f"bearer {t}", True),
    (lambda t: f"Bearer  {t} ", True),
    (lambda t: f"Bearer {t}x", False),
    (lambda t: f"Bearer {t[:-1]}", False),
    (lambda t: f"Basic {t}", False),
    (lambda t: t, False),
    (lambda t: "Bearer ", False),
    (lambda t: "", False),
    (lambda t: None, False),
])
def test_only_the_exact_token_is_accepted(registry, make, ok):
    assert auth.accepts(make(auth.token(registry)), registry) is ok


# ---------------------------------------------------------------- the middleware, over real HTTP

def client(registry):
    def hit(request): return JSONResponse({"reached": request.url.path})
    paths = ["/", "/status", "/anything/else", "/.well-known/agent-card.json", "/dashboard"]
    app = Starlette(routes=[Route(p, hit, methods=["GET", "POST"]) for p in paths],
                    middleware=[Middleware(auth.RequireToken, registry=registry)])
    return TestClient(app)


@pytest.mark.parametrize("path", ["/", "/status", "/anything/else"])
@pytest.mark.parametrize("method", ["get", "post"])
def test_a_call_without_the_token_never_reaches_the_agent(registry, path, method):
    token = auth.token(registry)
    r = getattr(client(registry), method)(path)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert "reached" not in r.text and token not in r.text


def test_a_call_with_the_wrong_token_is_refused(registry):
    r = client(registry).get("/status", headers={"Authorization": "Bearer " + "a" * 43})
    assert r.status_code == 401


def test_a_call_with_the_token_reaches_the_agent(registry):
    c = client(registry)
    assert c.get("/status", headers=auth.headers(registry)).json() == {"reached": "/status"}
    assert c.post("/", headers=auth.headers(registry)).status_code == 200


def test_only_the_card_and_the_static_dashboard_page_are_open(registry):
    c = client(registry)
    assert c.get("/.well-known/agent-card.json").status_code == 200
    assert c.get("/dashboard").status_code == 200
    assert auth.PUBLIC_PATHS == ("/.well-known/agent-card.json", "/dashboard")


@pytest.mark.parametrize("path", ["/dashboard/", "/dashboard/x", "/dashboard/../status", "/.well-known/agent-card.json/x",
                                  "/.well-known/../status", "/%2e%2e/status", "//status", "/Dashboard", "/dashboard\x00"])
def test_a_path_that_only_looks_like_a_public_one_is_not_open(registry, path):
    """The check compares the whole path exactly, so a look-alike (a longer path, a different case, a way back out of the
    public one) needs the token. Sent as raw ASGI scopes, because an HTTP client would tidy some of these paths first."""
    import asyncio
    sent, reached = [], []

    async def app(scope, receive, send): reached.append(scope["path"])

    async def send(message): sent.append(message)

    async def receive(): return {"type": "http.request"}
    guarded = auth.RequireToken(app, registry)
    asyncio.run(guarded({"type": "http", "path": path, "headers": []}, receive, send))
    assert reached == [] and sent[0]["status"] == 401


def test_a_header_in_the_query_string_or_a_cookie_does_not_count(registry):
    token = auth.token(registry)
    c = client(registry)
    assert c.get(f"/status?token={token}").status_code == 401
    assert c.get("/status", headers={"Cookie": f"token={token}"}).status_code == 401
    assert c.get("/status", headers={"X-Token": token}).status_code == 401


def test_the_registry_folder_comes_from_the_environment_each_time(tmp_path, monkeypatch):
    """A caller and the agents it starts share one environment, so they must land on the same token file."""
    one, two = tmp_path / "one", tmp_path / "two"
    monkeypatch.setenv("A2A_REGISTRY", str(one))
    first = auth.token()
    monkeypatch.setenv("A2A_REGISTRY", str(two))
    assert auth.token() != first
    monkeypatch.setenv("A2A_REGISTRY", str(one))
    assert auth.token() == first and (one / auth.FILE).exists() and (two / auth.FILE).exists()
