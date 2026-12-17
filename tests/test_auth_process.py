"""A real agent process (offline stand-in model) and the token: what an outsider can and cannot do against its port."""
import asyncio
import httpx
import pytest
from functions import auth
from test_agent import Worker, free_port, wait_for_card


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    monkeypatch.delenv("LLM_CORE_API_KEY", raising=False)
    port = free_port()
    proc = Worker.popen("dummy", port)
    asyncio.run(wait_for_card(port))
    yield f"http://127.0.0.1:{port}"
    proc.terminate(); proc.wait(timeout=10)


VERSION = {"A2A-Version": "1.0"}
RPC = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
       "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hello"}]}}}


def test_a_real_agent_refuses_every_call_without_the_token_except_its_card(agent):
    assert httpx.get(f"{agent}/.well-known/agent-card.json").status_code == 200
    for r in (httpx.get(f"{agent}/status"), httpx.post(f"{agent}/", json=RPC, headers=VERSION),
              httpx.post(f"{agent}/", json=RPC, headers={**VERSION, "Authorization": "Bearer wrong"})):
        assert r.status_code == 401
    assert httpx.get(f"{agent}/status", headers=auth.headers()).status_code == 200


def test_a_refused_task_is_never_started_and_the_same_call_with_the_token_is(agent):
    def status(): return httpx.get(f"{agent}/status", headers=auth.headers()).json()
    assert httpx.post(f"{agent}/", json=RPC, headers=VERSION).status_code == 401
    assert (status()["completed"], status()["recent"]) == (0, [])
    done = httpx.post(f"{agent}/", json=RPC, headers={**VERSION, **auth.headers()}, timeout=30)    # the control: the call itself is valid
    assert done.status_code == 200 and "TASK_STATE_COMPLETED" in done.text
    assert status()["completed"] == 1


def test_the_page_that_shows_an_agents_status_asks_for_the_token_and_shows_none(agent):
    page = httpx.get(f"{agent}/dashboard")
    assert page.status_code == 200 and "location.hash" in page.text and auth.token() not in page.text


def test_a_task_to_an_agent_under_another_registry_needs_that_registrys_token(agent, tmp_path, monkeypatch):
    """The eval rig starts each run's agents under a registry of their own while its own process keeps the default one."""
    from a2a.types import TaskState
    from functions.serve import send_task
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "caller-registry"))        # this process now has a different token
    assert auth.token() != auth.token(tmp_path / "registry")
    with pytest.raises(Exception):
        asyncio.run(send_task(agent, "hello"))
    result = asyncio.run(send_task(agent, "hello", registry=tmp_path / "registry"))
    assert result["state"] == TaskState.TASK_STATE_COMPLETED
