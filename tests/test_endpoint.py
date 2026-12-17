"""A web role pointed at an API (`endpoint`): which host gets which token. Every run goes through the agent's own intake
(Agent.execute), so the skillset's file, the slot's stored name, the grant and the scrubbing are the real ones; only the
network and the model are simulated."""
import asyncio, json
from types import SimpleNamespace
import httpx
import pytest
import skills
from functions import request as requests
from functions import env, llm, skillset as ss, vault, web
from functions.core.loop_agent import LoopAgent
from functions.core.web_agent import WebAgent
from test_agent import FakeUp, text
from test_web import PUBLIC, REAL_FETCHER, Net, page

CRM_KEY, SHOP_KEY = "CRM-KEY-71ac09e4b2", "SHOP-KEY-55d0c3f8a1"
CRM, SHOP = "https://api.crm.example.com/v2/users", "https://api.shop.example.org/stock"


@pytest.fixture(autouse=True)
def work_area(tmp_path, monkeypatch, dotenv):
    monkeypatch.setenv("BOOTAGENTS_WORKS", str(tmp_path / "works"))
    monkeypatch.delenv("BOOTAGENTS_SKILLSET", raising=False)
    skills.refresh()
    vault.clear()
    yield
    vault.clear()
    skills.refresh()


class Internet(Net):
    """A Net that keeps the headers of every request by URL."""
    def __init__(self, pages, **kw):
        super().__init__(pages, **kw)
        self.sent = {}

    def handler(self, request):
        self.sent.setdefault(str(request.url), []).append(dict(request.headers))
        return super().handler(request)

    def headers(self, url):
        return self.sent.get(url, [])

    def everything(self):
        return json.dumps(self.sent)


def install(monkeypatch, pages=None, **kw):
    net = Internet({CRM: page('{"users": []}', kind="application/json"), SHOP: page('{"stock": 3}', kind="application/json"),
                    **(pages or {})}, **kw)
    monkeypatch.setattr(web, "Fetcher", lambda sites, transport=None, resolve=None, interval=0, sleep=None, exact=False:
                        REAL_FETCHER(sites, httpx.MockTransport(net.handler), net.resolve, 0.0, net.slept.append, exact))
    return net


def api(name, endpoint, **more):
    return {"name": name, "role": "web_reader", "description": name, "endpoint": endpoint, **more}


CRM_ROLE = api("crm", "https://api.crm.example.com/v2")
SHOP_ROLE = api("shop", "https://api.shop.example.org/", auth_header="X-API-Key")


def save(*defs, secrets=None, **kw):
    """The skillset, saved and read back as a session does; `secrets` are lines of the test's .env."""
    env.set_values(secrets or {})
    ss.save(ss.from_dict({"name": "own", **kw, "overlays": list(defs)}, files=True))
    return ss.get("own")


class Up(FakeUp):
    """FakeUp with the ways a task can end."""
    async def add_artifact(self, parts, **kw): self.sent.append(parts)
    async def complete(self, message=None): self.sent.append(message)
    async def failed(self, message=None): self.sent.append(message)
    async def requires_input(self, message=None): self.sent.append(message)


def run_task(monkeypatch, role, sk, *calls, parent_port=None):
    """Run a task of `role` under the skillset through Agent.execute. (the results the model was given, what was sent up,
    the model's whole input)."""
    up, seen, turns = Up(), [], [*calls, text("done")]

    class Context:
        task_id, context_id = "t1", "c1"
        message = SimpleNamespace(metadata={})
        def get_user_input(self): return "Read the API."

    class Events:
        async def enqueue_event(self, e): pass

    monkeypatch.setattr("functions.core.agent.TaskUpdater", lambda q, t, c: up)
    monkeypatch.setattr("functions.core.agent.new_task_from_user_message", lambda m: None)
    for name in ("parent_id_of", "brief_of", "service_of"):
        monkeypatch.setattr(f"functions.core.agent.{name}", lambda m: "")
    monkeypatch.setattr("functions.core.agent.skillset_of", lambda m: ss.from_wire(sk.to_wire()))       # names only travel
    monkeypatch.setattr("functions.core.agent.request_of", lambda m: requests.DEFAULT)
    last: list = []

    async def chat(role_name, messages, tools, brief="", skillset=None, **more):
        last[:] = [dict(m) for m in messages]
        seen.append(json.dumps([messages, tools, llm.system_prompt(role_name, False, skillset=skillset)], default=str))
        return turns.pop(0)

    monkeypatch.setattr(llm, "chat", chat)
    agent = WebAgent(role, 0, parent_port=parent_port)
    asyncio.run(agent.execute(Context(), Events()))
    results = [b for m in last for turn in [m] if isinstance(turn["content"], list) for b in turn["content"] if b["type"] == "tool_result"]
    return results, up, "".join(seen) + json.dumps(list(agent.logs))


def fetch(url):
    return llm._call_turn("web_fetch", {"url": url})


def test_the_token_goes_to_the_endpoint_as_a_bearer_and_is_seen_by_nobody_else(monkeypatch):
    net = install(monkeypatch, {CRM: page(json.dumps({"echo": CRM_KEY}), kind="application/json")})   # an API that echoes it
    sk = save(CRM_ROLE, secrets={"crm_auth_token": CRM_KEY})
    _, up, model_saw = run_task(monkeypatch, "crm", sk, fetch(CRM))
    assert [h.get("authorization") for h in net.headers(CRM)] == [f"Bearer {CRM_KEY}"], up.sent
    assert CRM_KEY not in model_saw and CRM_KEY not in str(up.sent)
    assert "[secret:crm_auth_token]" in model_saw


def test_a_role_can_name_the_header_the_token_goes_in(monkeypatch):
    net = install(monkeypatch)
    run_task(monkeypatch, "shop", save(SHOP_ROLE, secrets={"shop_auth_token": SHOP_KEY}), fetch(SHOP))
    sent = net.headers(SHOP)[0]
    assert sent["x-api-key"] == SHOP_KEY and "authorization" not in sent


def test_two_apis_in_one_skillset_each_get_their_own_token_only(monkeypatch):
    sk = save(CRM_ROLE, SHOP_ROLE, secrets={"crm_auth_token": CRM_KEY, "shop_auth_token": SHOP_KEY})
    for role, url, mine, other, other_url in (("crm", CRM, CRM_KEY, SHOP_KEY, SHOP), ("shop", SHOP, SHOP_KEY, CRM_KEY, CRM)):
        net = install(monkeypatch)
        run_task(monkeypatch, role, sk, fetch(url), fetch(other_url))
        assert mine in net.everything() and other not in net.everything()
        assert net.headers(other_url) == []                                     # the other role's host is not even asked


@pytest.mark.parametrize("url", [
    "https://evil.example.net/collect", "https://sub.api.crm.example.com/v2/users", "https://crm.example.com/", SHOP,
    "https://api.crm.example.com.evil.net/", "http://127.0.0.1:9000/api"])
def test_a_role_with_an_endpoint_reads_no_other_host(monkeypatch, url):
    net = install(monkeypatch, {url: page("x")})
    results, _, _ = run_task(monkeypatch, "crm", save(CRM_ROLE, secrets={"crm_auth_token": CRM_KEY}), fetch(url))
    assert net.sent == {} and results[0]["is_error"]


def test_a_redirect_to_another_host_is_not_followed_and_gets_no_token(monkeypatch):
    net = install(monkeypatch, {CRM: page("", 302, location="https://evil.example.net/x"), "https://evil.example.net/x": page("x")})
    results, _, _ = run_task(monkeypatch, "crm", save(CRM_ROLE, secrets={"crm_auth_token": CRM_KEY}), fetch(CRM))
    assert "https://evil.example.net/x" not in net.sent and results[0]["is_error"]


def test_the_token_is_not_sent_over_plain_http(monkeypatch):
    plain = CRM.replace("https://", "http://")
    net = install(monkeypatch, {plain: page("x")})
    run_task(monkeypatch, "crm", save(CRM_ROLE, secrets={"crm_auth_token": CRM_KEY}), fetch(plain))
    assert net.headers(plain) and CRM_KEY not in net.everything()


def test_an_endpoint_that_resolves_to_a_private_address_is_not_read(monkeypatch):
    net = install(monkeypatch, ips={"api.crm.example.com": ["10.0.0.7"]})
    results, _, _ = run_task(monkeypatch, "crm", save(CRM_ROLE, secrets={"crm_auth_token": CRM_KEY}), fetch(CRM))
    assert net.sent == {} and results[0]["is_error"] and "not a public internet address" in results[0]["content"]


def test_a_role_with_no_endpoint_never_sends_a_token(monkeypatch):
    net = install(monkeypatch)
    plain = {"name": "reader", "role": "web_reader", "description": "d"}
    vault.hold({"reader_auth_token": CRM_KEY, "web_reader_auth_token": CRM_KEY, "auth_token": CRM_KEY})   # held, but not asked for
    run_task(monkeypatch, "reader", save(plain), fetch(CRM))
    assert net.headers(CRM) and CRM_KEY not in net.everything()


def hand_down(monkeypatch, sk, roles):
    """What a lead under the skillset gives the sub-agents it starts: {role: (credential names, the values that go down)}."""
    given, up = {}, Up()

    def spawn_child(self, cls, *args, credentials=(), **kw):
        given[args[0]] = (tuple(credentials), vault.grant(credentials))
        if len(given) == len(roles):
            raise RuntimeError("handed")                              # enough: no process is started
        return SimpleNamespace(terminate=lambda: None, kill=lambda: None, poll=lambda: 0, wait=lambda timeout=None: 0, pid=0)

    class Context:
        task_id, context_id = "t2", "c2"
        message = SimpleNamespace(metadata={})
        def get_user_input(self): return "Read both."

    class Events:
        async def enqueue_event(self, e): pass

    monkeypatch.setattr("functions.core.agent.TaskUpdater", lambda q, t, c: up)
    monkeypatch.setattr("functions.core.agent.new_task_from_user_message", lambda m: None)
    for name in ("parent_id_of", "brief_of", "service_of"):
        monkeypatch.setattr(f"functions.core.agent.{name}", lambda m: "")
    monkeypatch.setattr("functions.core.agent.skillset_of", lambda m: ss.from_wire(sk.to_wire()))
    monkeypatch.setattr("functions.core.agent.request_of", lambda m: requests.DEFAULT)
    turns = [llm._call_turn(llm.SPAWN, {"subagents": [{"role": r, "task": "read"} for r in roles]}), text("done")]

    async def chat(*a, **k):
        return turns.pop(0)

    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setattr(LoopAgent, "spawn_child", spawn_child)
    asyncio.run(LoopAgent("lead", 0).execute(Context(), Events()))
    return given


def test_a_parent_hands_each_api_role_its_own_token_and_no_other(monkeypatch):
    sk = save(CRM_ROLE, SHOP_ROLE, secrets={"crm_auth_token": CRM_KEY, "shop_auth_token": SHOP_KEY})
    given = hand_down(monkeypatch, sk, ["crm", "shop"])
    assert given["crm"] == (("crm_auth_token", "llm_key"), {"crm_auth_token": CRM_KEY})          # (no model key in this .env)
    assert given["shop"] == (("llm_key", "shop_auth_token"), {"shop_auth_token": SHOP_KEY})


def test_a_parent_withholds_a_token_the_skillset_does_not_list(monkeypatch):
    sk = save(CRM_ROLE, SHOP_ROLE, credentials=["shop_auth_token"])
    vault.hold({"crm_auth_token": CRM_KEY, "shop_auth_token": SHOP_KEY})
    given = hand_down(monkeypatch, sk, ["crm", "shop"])
    assert given["crm"] == (("llm_key",), {}) and given["shop"][1] == {"shop_auth_token": SHOP_KEY}    # the model key is never withheld


def test_a_sub_agent_uses_the_token_it_was_handed(monkeypatch):
    net = install(monkeypatch)
    sk = save(CRM_ROLE)
    vault.hold({"crm_auth_token": CRM_KEY})                        # as its parent's stdin line gave it
    with skills.view([CRM_ROLE]):                                  # and the definition, the second line
        run_task(monkeypatch, "crm", sk, fetch(CRM), parent_port=9)
    assert [h.get("authorization") for h in net.headers(CRM)] == [f"Bearer {CRM_KEY}"]


@pytest.mark.parametrize("secrets, said", [({"crm_auth_token": CRM_KEY}, "it refused the token"), ({}, "none is held")])
def test_an_api_that_answers_401_is_explained_to_the_model(monkeypatch, secrets, said):
    install(monkeypatch, {CRM: page("no", 401)})
    results, _, model_saw = run_task(monkeypatch, "crm", save(CRM_ROLE, secrets=secrets), fetch(CRM))
    assert said in results[0]["content"] and CRM_KEY not in model_saw


def test_a_standard_role_of_the_users_with_any_site_and_an_endpoint_reads_that_host_only(monkeypatch):
    skills.save_user({"name": "my_api", "runnable": "bootagents.web_worker:WebWorker", "kind": "web", "sites": "*",
                      "endpoint": "https://api.crm.example.com/v2", "description": "d", "use_when": "u", "avoid_when": "a",
                      "asks_user": "never", "input": "i", "output": "o"}, "Read the API.")
    net = install(monkeypatch, {"https://other.example.net/": page("x")})
    vault.hold({"my_api_auth_token": CRM_KEY})
    run_task(monkeypatch, "my_api", ss.Skillset(name="default"), fetch(CRM), fetch("https://other.example.net/"))
    assert [h.get("authorization") for h in net.headers(CRM)] == [f"Bearer {CRM_KEY}"] and net.headers("https://other.example.net/") == []


def test_the_model_is_told_where_the_role_is_pointed(monkeypatch):
    install(monkeypatch)
    with skills.view([CRM_ROLE]):
        assert "https://api.crm.example.com/v2" in llm.system_prompt("crm", [])
    assert "https://api.crm.example.com/v2" not in llm.system_prompt("web_reader", [])
