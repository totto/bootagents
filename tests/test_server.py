"""Test of bootagents-server: one command starts the page, the lead and the context agent on whatever ports are free, and a
task sent through the page's API runs."""
import os, re, socket, subprocess, sys, time
import httpx
import pytest


def port_in_use(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def kill_tree(proc):
    """The server starts the monitor, the lead and the context agent; terminate() would leave them running on Windows."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.terminate()
    proc.wait(timeout=10)


def start_server(tmp_path, monkeypatch, timeout=60):
    """Start bootagents-server with a private registry; returns (process, page port, lead port, context port) from its own report."""
    monkeypatch.delenv("LLM_CORE_API_KEY", raising=False)
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    proc = subprocess.Popen([sys.executable, "-m", "bootagents.server"], stdout=subprocess.PIPE, text=True)
    line, deadline = "", time.time() + timeout
    while "page:" not in line and time.time() < deadline:          # the server prints this once all three are up
        line = proc.stdout.readline()
        if not line and proc.poll() is not None:
            pytest.fail("the server exited before it was up")
    m = re.search(r"page: http://127\.0\.0\.1:(\d+) +\(lead on (\d+), context on (\d+);", line)
    if not m:
        kill_tree(proc)
        pytest.fail(f"no address in the server's report: {line!r}")
    return (proc, *map(int, m.groups()))


def test_the_server_starts_the_page_the_lead_and_the_context_agent_and_runs_a_task(tmp_path, monkeypatch):
    proc, page, lead, context = start_server(tmp_path, monkeypatch)
    PAGE, deadline = f"http://127.0.0.1:{page}", time.time() + 60
    try:
        assert len({page, lead, context}) == 3
        assert "Send a task" in httpx.get(PAGE).text
        agents = httpx.get(f"{PAGE}/api").json()
        assert sorted(a["name"] for a in agents if not a.get("parent_port")) == ["context", "lead"]
        assert {a["port"] for a in agents if not a.get("parent_port")} == {lead, context}      # the registry holds the real ports

        r = httpx.post(f"{PAGE}/api/tasks", json={"port": lead, "text": "Write a haiku and check its tone"})
        assert r.status_code == 201
        run_id = r.json()["id"]
        run = {}
        while run.get("state") != "completed" and time.time() < deadline + 60:
            run = next(x for x in httpx.get(f"{PAGE}/api/tasks").json() if x["id"] == run_id)
            assert run["state"] != "failed", run
            time.sleep(0.3)
        assert run["state"] == "completed" and "Combined" in run["result"]
        assert any("[lead] spawning" in l for l in run["logs"])
        contexts = []                                                 # the context agent summarizes after the task was sent
        while not contexts and time.time() < deadline + 120:
            contexts = [s for s in httpx.get(f"{PAGE}/api/session").json()["steps"] if s["type"] == "context"]
            time.sleep(0.3)
        assert contexts and contexts[0]["after"] == "input" and contexts[0]["text"].startswith("Goal: Write a haiku")
    finally:
        kill_tree(proc)
    assert not any(port_in_use(p) for p in (page, lead, context))


def test_the_server_starts_on_other_ports_when_its_usual_ones_are_taken(tmp_path, monkeypatch):
    """A second server (or anything listening on 9000, 9300 or 9500) must not stop it: it takes free ports and reports them."""
    squatters = []
    for port in (9000, 9300, 9500):                                   # a port someone else already uses is taken as well
        if not port_in_use(port):
            s = socket.socket()
            if os.name != "nt": s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)     # the port may be in TIME_WAIT from the test before
            s.bind(("127.0.0.1", port)); s.listen(); squatters.append(s)
    proc, page, lead, context = start_server(tmp_path, monkeypatch)
    try:
        assert (page, lead, context) != (9000, 9300, 9500) and not {page, lead, context} & {9000, 9300, 9500}
        assert "Send a task" in httpx.get(f"http://127.0.0.1:{page}").text
        agents = httpx.get(f"http://127.0.0.1:{page}/api").json()
        assert {a["port"] for a in agents if not a.get("parent_port")} == {lead, context}
    finally:
        kill_tree(proc)
        for s in squatters: s.close()
    assert not any(port_in_use(p) for p in (page, lead, context))
