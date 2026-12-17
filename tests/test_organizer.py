"""The rules of the organizer (functions.core.organizer) with stand-ins for processes and agents: what a report, a lease and a
release may do. The same with real processes is in evals/pool_live.py (run offline by tests/test_agent_pool.py)."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from a2a.helpers import new_text_message
from starlette.applications import Starlette
from starlette.testclient import TestClient

from functions.core import organizer as org
from functions.core.organizer import Declined, Organizer, Reporter
from functions.core.runnable import Child
from functions.task import MAX_DEPTH, Hook, depth_of, hook_of, with_depth, with_hook


class Host:
    """What the organizer needs of the agent that keeps the processes."""
    port = 9300

    def __init__(self):
        self.children, self.released, self.rested, self.killed = {}, [], [], []

    def child(self, key, port, users=0, granted=()):
        self.children[key] = Child(key, key, port=port, users=users, granted=frozenset(granted))
        return self.children[key]

    def release_child(self, child):
        child.users -= 1
        self.released.append(child.key)

    def rest(self, child):
        self.rested.append(child.key)

    def discard_child(self, child, why):
        del self.children[child.key]
        self.killed.append((child.key, why))


@pytest.fixture
def made(monkeypatch):
    """(host, organizer, ticket, cancelled): a root task "root" is running, and cancel calls are only noted."""
    cancelled = []

    async def cancel_at(self, port, task):
        cancelled.append((port, task))

    monkeypatch.setattr(Organizer, "cancel_at", cancel_at)
    host = Host()
    book = Organizer(host)
    hook = book.open("root", SimpleNamespace(task=SimpleNamespace(skillset=None, id="root")), budget=2)
    assert report(book, hook.ticket, 9300, "root") == {"ok": True}
    return host, book, hook.ticket, cancelled


def report(book, ticket, port, task, state=org.ACCEPTED, parent="", depth=0, role="r"):
    return book.report({"ticket": ticket, "port": port, "task": task, "state": state, "parent": parent, "depth": depth,
                        "role": role})


def run(coroutine):
    return asyncio.run(asyncio.wait_for(coroutine, 30))


def held(book, lease_id, ticket, task, child):
    child.users += 1
    book.leases[lease_id] = org.Held(ticket, task, child)


def test_only_a_task_of_a_live_request_in_a_process_of_this_lead_is_accepted(made):
    host, book, ticket, _ = made
    host.child("w", 5000)
    assert "ended" in report(book, "x" * 32, 5000, "t1", parent="root")["why"]
    assert "not a process" in report(book, ticket, 6000, "t1", parent="root")["why"]
    assert "above" in report(book, ticket, 5000, "t1", parent="nobody")["why"]
    assert report(book, ticket, 5000, "t1", parent="root") == {"ok": True}
    assert report(book, ticket, 5000, "t2", org.RUNNING) == {"ok": True}             # late news of an unknown task
    assert (5000, "t2") not in book.tasks
    other = book.open("root2", None, 1)
    assert "another request" in report(book, other.ticket, 5000, "t1", org.RUNNING)["why"]
    with pytest.raises(Declined):
        book.report({"ticket": ticket, "port": "5000", "task": "t", "state": org.RUNNING})


def test_a_task_that_ends_gives_back_its_leases_and_stops_what_runs_below_it(made):
    async def go():
        host, book, ticket, cancelled = made
        middle, leaf = host.child("middle", 5000), host.child("leaf", 6000)
        held(book, "l1", ticket, "root", middle)
        held(book, "l2", ticket, "m", leaf)                                          # its release will never come
        report(book, ticket, 5000, "m", parent="root", depth=1)
        report(book, ticket, 6000, "s", parent="m", depth=2)
        report(book, ticket, 5000, "m", org.FAILED)
        await asyncio.sleep(0)
        assert host.released == ["leaf"] and cancelled == [(6000, "s")]
        assert report(book, ticket, 6000, "s", org.RUNNING)["cancel"]                 # told again, if the call was lost
        report(book, ticket, 6000, "s", org.CANCELLED)
        assert list(book.tasks) == [(9300, "root")] and "leaf" in host.rested
        assert [t["state"] for t in book.tree()] == ["running", "failed", "cancelled"]
    run(go())


def test_a_task_below_in_the_same_process_is_stopped_too(made):
    async def go():
        host, book, ticket, cancelled = made
        host.child("g", 5000)
        report(book, ticket, 5000, "upper", parent="root", depth=1)
        report(book, ticket, 5000, "lower", parent="upper", depth=2)
        report(book, ticket, 5000, "upper", org.CANCELLED)
        await asyncio.sleep(0)
        assert cancelled == [(5000, "lower")]
    run(go())


def test_the_ticket_of_an_ended_request_is_worth_nothing(made):
    async def go():
        host, book, ticket, cancelled = made
        held(book, "l1", ticket, "root", host.child("w", 5000))
        report(book, ticket, 5000, "t1", parent="root")
        book.close(ticket)
        await asyncio.sleep(0)
        assert host.released == ["w"] and cancelled == [(5000, "t1")]
        assert report(book, ticket, 5000, "t1", org.RUNNING)["cancel"]
        with pytest.raises(Declined, match="no running task"):
            await book.lend_to({"ticket": ticket, "port": 5000, "task": "t1", "role": "writer"})
    run(go())


def test_a_last_report_after_the_request_ended_still_takes_the_task_off_the_tree(made):
    async def go():
        host, book, ticket, _ = made
        host.child("w", 5000)
        report(book, ticket, 5000, "t1", parent="root")
        report(book, ticket, 9300, "root", org.CANCELLED)
        book.close(ticket)
        assert (5000, "t1") in book.tasks
        assert report(book, "x" * 32, 5000, "t1", org.CANCELLED)["cancel"]           # not with another ticket
        assert report(book, ticket, 5000, "t1", org.CANCELLED) == {"ok": True}
        assert not book.tasks
    run(go())


def test_the_last_report_is_sent_although_the_sender_is_cancelled():
    async def go():
        sent, slow = [], asyncio.Event()

        async def send(data):
            if data["state"] == org.FINISHED: await slow.wait()
            sent.append(data["state"])
            return {"ok": True}

        r = Reporter(send, {"task": "t"}, lambda why: None)
        await r.start()
        ending = asyncio.ensure_future(r.end(org.FINISHED))
        await asyncio.sleep(0.05)
        ending.cancel()
        slow.set()
        await asyncio.sleep(0.05)
        assert sent == [org.ACCEPTED, org.FINISHED]
    run(go())


def test_releasing_twice_or_with_another_ticket_does_nothing(made):
    host, book, ticket, _ = made
    child = host.child("w", 5000)
    held(book, "l1", ticket, "root", child)
    book.release("l1", ticket="y" * 32)
    book.release("nothing")
    assert child.users == 1
    book.release("l1", ticket=ticket)
    book.release("l1", ticket=ticket)
    assert child.users == 0 and host.released == ["w"]


def test_a_sub_agent_gets_no_process_outside_its_rights(made):
    async def go():
        host, book, ticket, _ = made
        host.child("p", 5000)
        ask = lambda **more: book.lend_to({"ticket": ticket, "port": 5000, "task": "m", "role": "writer", **more})
        with pytest.raises(Declined, match="no running task"):
            await ask()                                                              # it has not reported that task
        report(book, ticket, 5000, "m", parent="root", depth=1)
        with pytest.raises(Declined, match="may not be started"):
            await ask(role="lead")                                                   # never a sub-agent
        book.trees[ticket].lent = 2
        with pytest.raises(Declined, match="all the sub-agents"):
            await ask()
        book.tasks[(5000, "m")].depth = MAX_DEPTH
        with pytest.raises(Declined, match="deep"):
            await ask()
    run(go())


@pytest.mark.parametrize("answers", [False, True])
def test_a_task_that_stops_reporting_is_looked_into(made, monkeypatch, answers):
    class Client:
        def __init__(self, **kwargs): self.headers = kwargs.get("headers") or {}      # the probe carries the agents' token
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False
        async def get(self, url, timeout=None):
            assert self.headers.get("Authorization", "").startswith("Bearer "), "the probe must carry the token"
            if not answers: raise httpx.ConnectError("no")
            return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setattr(org.httpx, "AsyncClient", Client)

    async def go():
        host, book, ticket, _ = made
        host.child("w", 5000)
        report(book, ticket, 5000, "t1", parent="root")
        book.check_health()
        assert not book.probing                                                      # it has just reported
        book.tasks[(5000, "t1")].seen -= 3600
        book.check_health()
        await asyncio.gather(*book.background)
        assert (5000, "t1") not in book.tasks and book.tree()[-1]["state"] == org.LOST
        assert host.killed == ([] if answers else [("w", "it stopped answering")])
    run(go())


def test_a_process_that_answers_is_given_longer_before_a_task_is_written_off(made, monkeypatch):
    class Client:
        def __init__(self, **kwargs): self.headers = kwargs.get("headers") or {}
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False
        async def get(self, url, timeout=None):
            assert self.headers.get("Authorization", "").startswith("Bearer "), "the probe must carry the token"
            return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setattr(org.httpx, "AsyncClient", Client)

    async def go():
        host, book, ticket, _ = made
        host.child("w", 5000)
        report(book, ticket, 5000, "t1", parent="root")
        book.tasks[(5000, "t1")].seen -= org.lost_seconds() + 1          # this process stalled; the report is on its way
        book.check_health()
        await asyncio.gather(*book.background)
        assert (5000, "t1") in book.tasks and host.killed == []
    run(go())


def test_a_task_that_cannot_report_itself_is_not_started():
    async def go():
        async def unreachable(data): raise httpx.ConnectError("no")
        async def unknown(data): return {"cancel": True, "why": "who are you"}
        for send, why in ((unreachable, "cannot be reached"), (unknown, "who are you")):
            with pytest.raises(Declined, match=why):
                await Reporter(send, {"task": "t"}, lambda why: None).start()
    run(go())


def test_a_reporter_sends_changes_and_beats_and_hears_that_it_must_stop(monkeypatch):
    monkeypatch.setenv(org.LOST_VAR, "0.8")                                          # it beats every 0.2 s

    async def go():
        sent, stopped, answer = [], [], {"ok": True}

        async def send(data):
            sent.append(data)
            return dict(answer)

        r = Reporter(send, {"task": "t"}, stopped.append)
        await r.start()
        r.set(activity="calling the model", step=1)
        await asyncio.sleep(0.05)
        assert sent[-1]["activity"] == "calling the model" and sent[-1]["state"] == org.RUNNING
        count = len(sent)
        await asyncio.sleep(0.5)
        assert len(sent) > count                                                     # it beats with nothing to say
        answer.update(cancel=True, why="over")
        await asyncio.sleep(0.5)
        assert stopped == ["over"]
        await r.end(org.CANCELLED)
        count = len(sent)
        await r.end(org.FINISHED)
        r.set(activity="more")
        await asyncio.sleep(0.4)
        assert len(sent) == count and sent[-1]["state"] == org.CANCELLED             # one last report, then silence
    run(go())


def test_the_three_calls_are_for_local_json_only_and_the_tree_shows_no_ticket(made):
    host, book, ticket, _ = made
    client = TestClient(Starlette(routes=book.routes()), base_url="http://127.0.0.1:9300")
    body = {"ticket": ticket, "port": 9300, "task": "root", "state": org.RUNNING}
    assert client.post("/organizer/status", json=body).json() == {"ok": True}
    assert client.post("/organizer/status", json=body, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/organizer/status", json=body, headers={"Host": "evil.example"}).status_code == 403
    assert client.post("/organizer/status", content="x", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post("/organizer/status", json=[1]).status_code == 403
    assert client.post("/organizer/lease", json={**body, "role": "writer"}).status_code == 403
    listed = client.get("/organizer/tasks")
    assert listed.json()["tasks"][0]["task"] == "root" and ticket not in listed.text


def test_the_hook_and_the_depth_on_a_message():
    hook = Hook(9300, "t" * 32)
    message = with_depth(with_hook(new_text_message("x", role=1), hook), 2)
    assert hook_of(message) == hook and depth_of(message) == 2
    assert "t" * 32 not in repr(hook)
    assert hook_of(new_text_message("x", role=1)) is None and depth_of(new_text_message("x", role=1)) is None
    for wrong in ({"port": 9300}, {"port": "9300", "ticket": "t" * 32}, {"port": 9300.5, "ticket": "t" * 32},
                  {"port": 70000, "ticket": "t" * 32}, {"port": 9300, "ticket": "short"}, "9300"):
        message = new_text_message("x", role=1)
        message.metadata.update({"organizer": wrong})
        with pytest.raises(ValueError):
            hook_of(message)
