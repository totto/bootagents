"""The web agent type: a locked-down fetcher (functions.web), the page parser, web_fetch / web_tables / web_search, and
WebAgent. The network is simulated (httpx.MockTransport and a fake resolver) except for two tests that resolve loopback
names, which work offline."""
import asyncio, json
import httpx
import pytest
from a2a.types import TaskState
import skills
from bootagents.web_worker import WebWorker
from functions import llm, tools, vault, web
from functions.core.llm_agent import LLMAgent
from functions.core.web_agent import WebAgent
from test_agent import job_for, run_agent, script, text, tool_results, work

PUBLIC = "93.184.216.34"
REAL_FETCHER = web.Fetcher                      # the fixtures below replace web.Fetcher


class Net:
    """A fake internet: pages by URL (status, content type, body, headers), what each host resolves to, and every request seen."""
    def __init__(self, pages=None, ips=None):
        self.pages, self.ips, self.seen, self.slept = pages or {}, ips or {}, [], []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.seen.append(url)
        status, kind, body, headers = (self.pages.get(url) or (404, "text/plain", "not found", {}))
        return httpx.Response(status, headers={"content-type": kind, **headers}, content=body)

    def resolve(self, host, port):
        try: web.ipaddress.ip_address(host); return [host]                     # a literal address resolves to itself
        except ValueError: return self.ips.get(host, [PUBLIC])

    def fetcher(self, sites=("*",), interval=0.0):
        return REAL_FETCHER(sites, httpx.MockTransport(self.handler), self.resolve, interval, self.slept.append)


def page(body, status=200, kind="text/html", **headers): return (status, kind, body, headers)
def ok(**pages): return Net({k.replace("_", "://", 1) if False else k: v for k, v in pages.items()})


HTML = """<html><head><title> The  Title </title><style>p {color: red}</style><script>var secret = 1;</script></head>
<body><h1>Heading</h1><p>First <b>para</b> &amp; more.</p><noscript>no js</noscript>
<ul><li><a href="/about">About us</a></li><li><a href="https://other.example.org/x#top">Other</a></li>
<li><a href="/about">About again</a></li><li><a href="#top">Top</a></li><li><a href="mailto:a@b.c">Mail</a></li>
<li><a href="javascript:alert(1)">JS</a></li><li><a href="rel/page?q=1">Relative</a></li></ul>
<table><tr><th>Name</th><th>Qty</th></tr><tr><td>Apple</td><td>3</td></tr><tr><td>Pear <i>x</i></td><td>5</td></tr></table>
<p>Last paragraph.</p></body></html>"""


# ---------------------------------------------------------------- which sites and addresses

def test_sites_are_domain_names_or_a_star():
    assert web.parse_sites("example.com, Docs.Python.org") == ("example.com", "docs.python.org")
    assert web.parse_sites("*") == ("*",)
    for bad in ("", "  ,", "localhost", "https://example.com", "example.com/path", "example.com:8080", "*, example.com", "-a.com"):
        with pytest.raises(ValueError, match="sites must be|must be a domain name"):
            web.parse_sites(bad)


def test_a_site_allows_its_subdomains_and_nothing_that_merely_ends_the_same():
    sites = ("example.com",)
    assert web.allowed("example.com", sites) and web.allowed("www.example.com", sites) and web.allowed("a.b.example.com", sites)
    assert not web.allowed("evilexample.com", sites) and not web.allowed("example.com.evil.org", sites)
    assert web.allowed("anything.org", ("*",))


@pytest.mark.parametrize("address, is_public", [
    (PUBLIC, True), ("8.8.8.8", True), ("2606:4700:4700::1111", True),
    ("127.0.0.1", False), ("10.1.2.3", False), ("172.16.0.1", False), ("192.168.1.1", False), ("169.254.169.254", False),
    ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False), ("::1", False), ("fe80::1", False), ("fc00::1", False),
    ("::ffff:127.0.0.1", False), ("::ffff:10.0.0.1", False), ("fe80::1%eth0", False)])
def test_only_public_addresses_are_allowed(address, is_public):
    assert web.public(address) is is_public


@pytest.mark.parametrize("url, message", [
    ("ftp://example.com/x", "only http and https"), ("file:///etc/passwd", "only http and https"), ("javascript:alert(1)", "only http"),
    ("example.com/page", "only http and https"), ("http://user:pw@example.com/", "user name or password"),
    ("http://127.0.0.1:9000/api", "not a public internet address"), ("http://[::1]:9300/", "not a public internet address"),
    ("http://169.254.169.254/latest/meta-data/", "not a public internet address"), ("http://10.0.0.5/", "not a public internet address"),
    ("http://[::ffff:127.0.0.1]/", "not a public internet address")])
def test_urls_that_could_reach_this_machine_or_its_network_are_refused(url, message):
    with pytest.raises(web.WebError, match=message):
        Net().fetcher().check(url)


def test_a_host_is_refused_if_any_of_its_addresses_is_private():
    net = Net(ips={"sneaky.example.com": [PUBLIC, "127.0.0.1"], "gone.example.com": []})
    for host in ("sneaky.example.com", "gone.example.com"):
        with pytest.raises(web.WebError, match="not a public internet address"):
            net.fetcher().check(f"https://{host}/")


def test_a_site_outside_the_list_is_refused():
    with pytest.raises(web.WebError, match="evil.org is not one of the sites this agent may read \\(example.com\\)"):
        Net().fetcher(("example.com",)).check("https://evil.org/")


def test_the_real_resolver_refuses_loopback_names_without_any_network():
    f = web.Fetcher(("*",))
    for url in ("http://localhost:9000/api", "http://127.0.0.1:9300/", "http://[::1]:9000/"):
        with pytest.raises(web.WebError, match="not a public internet address"):
            f.check(url)


# ---------------------------------------------------------------- fetching

# a name that is public when it is checked and loopback a moment later (DNS rebinding): the request must go to the address
# that was checked, so the second answer is never used
def rebinding_fetcher(seen, answers):
    def handler(request):
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "text/plain"}, content="ok")
    calls = iter(answers)
    return web.Fetcher(("*",), httpx.MockTransport(handler), lambda host, port: next(calls), 0, lambda s: None, pin=True)


def test_the_request_goes_to_the_address_that_was_checked_not_to_a_second_lookup():
    seen = []
    f = rebinding_fetcher(seen, [[PUBLIC], ["127.0.0.1"]])
    assert f.get("https://rebind.example.com/page?q=1").status_code == 200
    (request,) = seen
    assert request.url.host == PUBLIC and request.url.path == "/page" and request.url.query == b"q=1"
    assert request.headers["host"] == "rebind.example.com"                       # the site still sees its own name
    assert request.extensions["sni_hostname"] == "rebind.example.com"            # and TLS checks the certificate against it


def test_a_name_that_turns_private_after_the_first_check_is_never_requested_through_fetch():
    seen = []
    f = rebinding_fetcher(seen, [[PUBLIC]] + [["127.0.0.1"]] * 5)               # fetch() checks, then robots.txt and the page look again
    with pytest.raises(web.WebError, match="not a public internet address|could not be read"):
        f.fetch("https://rebind.example.com/")
    assert seen == []                                                            # nothing was sent to the loopback address


def test_every_hop_of_a_redirect_is_sent_to_the_address_its_own_check_returned():
    addresses = {"a.example.com": "93.184.216.34", "b.example.org": "93.184.216.99"}
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers["host"], request.url.path))
        if request.url.path == "/robots.txt": return httpx.Response(404)
        if request.headers["host"] == "a.example.com":
            return httpx.Response(302, headers={"location": "https://b.example.org/landing"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, content="landed")
    f = web.Fetcher(("*",), httpx.MockTransport(handler), lambda host, port: [addresses[host]], 0, lambda s: None, pin=True)
    url, reply = f.fetch("https://a.example.com/start")
    assert (url, reply.text) == ("https://b.example.org/landing", "landed")
    assert ("93.184.216.34", "a.example.com", "/start") in seen
    assert ("93.184.216.99", "b.example.org", "/landing") in seen
    assert all(ip in addresses.values() for ip, _, _ in seen)                    # no request went to a name, only to checked addresses


def test_the_token_still_goes_only_to_its_own_host_when_pinned():
    seen = []

    def handler(request):
        seen.append((request.headers["host"], request.headers.get("x-api-key")))
        return httpx.Response(200, headers={"content-type": "text/plain"}, content="ok")
    f = web.Fetcher(("*",), httpx.MockTransport(handler), lambda host, port: [PUBLIC], 0, lambda s: None, pin=True)
    f.get("https://api.example.com/v1", auth=("api.example.com", "X-API-Key", "k3y"))
    f.get("https://other.example.com/v1", auth=("api.example.com", "X-API-Key", "k3y"))
    assert seen == [("api.example.com", "k3y"), ("other.example.com", None)]


def test_pinning_keeps_the_port_and_brackets_an_ipv6_address():
    assert web.pinned("https://example.com:8443/a?b=1#top", PUBLIC, "example.com") == (
        f"https://{PUBLIC}:8443/a?b=1", "example.com:8443", {"sni_hostname": "example.com"})
    url, host_header, _ = web.pinned("http://example.com/", "2606:2800:220:1::1", "example.com")
    assert url == "http://[2606:2800:220:1::1]/" and host_header == "example.com"


def test_the_checked_address_is_still_refused_when_it_is_not_public():
    f = rebinding_fetcher([], [["127.0.0.1"]])
    with pytest.raises(web.WebError, match="not a public internet address"):
        f.get("http://example.com/")


def test_a_fetcher_without_its_own_transport_pins_and_one_with_a_test_transport_does_not():
    assert web.Fetcher(("*",)).pin is True
    assert web.Fetcher(("*",), httpx.MockTransport(lambda r: httpx.Response(200))).pin is False

def test_a_page_is_fetched_with_the_agents_user_agent_and_its_robots_file_is_read_once():
    net = Net({"https://example.com/a": page("A"), "https://example.com/b": page("B")})
    f = net.fetcher()
    assert f.fetch("https://example.com/a")[1].text == "A" and f.fetch("https://example.com/b")[1].text == "B"
    assert net.seen == ["https://example.com/robots.txt", "https://example.com/a", "https://example.com/b"]


def test_robots_txt_is_obeyed_and_a_blocked_page_is_never_requested():
    robots = page("User-agent: *\nDisallow: /private\n\nUser-agent: bootagents\nDisallow: /secret\nAllow: /\n", kind="text/plain")
    net = Net({"https://example.com/robots.txt": robots, "https://example.com/open": page("hi"),
               "https://example.com/secret/x": page("no"), "https://example.com/private/x": page("allowed for us")})
    f = net.fetcher()
    assert f.fetch("https://example.com/open")[1].text == "hi"
    assert f.fetch("https://example.com/private/x")[1].text == "allowed for us"        # our own group wins over *
    with pytest.raises(web.WebError, match=r"robots.txt does not allow reading /secret/x"):
        f.fetch("https://example.com/secret/x")
    assert "https://example.com/secret/x" not in net.seen


@pytest.mark.parametrize("robots, readable", [(page("", 404), True), (page("", 403), True), (page("", 500), False),
                                              (page("", 503), False), (page("", 301, **{"location": "/x"}), False)])
def test_a_missing_robots_file_allows_the_site_and_one_that_cannot_be_read_blocks_it(robots, readable):
    net = Net({"https://example.com/robots.txt": robots, "https://example.com/p": page("x")})
    f = net.fetcher()
    if readable:
        assert f.fetch("https://example.com/p")[1].text == "x"
    else:
        with pytest.raises(web.WebError, match="robots.txt of https://example.com could not be read"):
            f.fetch("https://example.com/p")
        assert "https://example.com/p" not in net.seen


def test_a_redirect_is_followed_and_checked_again_at_every_step():
    net = Net({"https://example.com/old": page("", 301, location="/new"), "https://example.com/new": page("moved here"),
               "https://example.com/evil": page("", 302, location="http://127.0.0.1:9000/api/tasks"),
               "https://example.com/meta": page("", 302, location="http://169.254.169.254/latest/meta-data/"),
               "https://example.com/off": page("", 302, location="https://elsewhere.org/")})
    f = net.fetcher(("example.com",))
    url, r = f.fetch("https://example.com/old")
    assert (url, r.text) == ("https://example.com/new", "moved here")
    with pytest.raises(web.WebError, match="elsewhere.org is not one of the sites"):
        f.fetch("https://example.com/off")
    anywhere = net.fetcher(("*",))                                   # even a site that is allowed cannot lead to a private address
    for start in ("evil", "meta"):
        with pytest.raises(web.WebError, match="not a public internet address"):
            anywhere.fetch(f"https://example.com/{start}")
    assert not any("127.0.0.1" in u or "169.254" in u or "elsewhere" in u for u in net.seen)     # never even requested


def test_a_redirect_loop_ends():
    net = Net({"https://example.com/a": page("", 302, location="/b"), "https://example.com/b": page("", 302, location="/a")})
    with pytest.raises(web.WebError, match="more than 5 redirects"):
        net.fetcher().fetch("https://example.com/a")


def test_requests_to_one_host_are_spaced_out_and_other_hosts_are_not_delayed():
    net = Net({f"https://{h}/{p}": page("x") for h in ("a.com", "b.com") for p in ("1", "2")})
    f = net.fetcher(interval=1.0)
    for url in ("https://a.com/1", "https://a.com/2", "https://b.com/1"):
        f.fetch(url)
    # a.com: robots.txt (no wait), page 1 (one interval after it), page 2 (two); b.com has its own clock: robots.txt, page 1
    assert net.slept == pytest.approx([1.0, 2.0, 1.0], abs=0.1)


def test_a_body_larger_than_the_limit_is_cut(monkeypatch):
    monkeypatch.setattr(web, "MAX_BYTES", 100)
    net = Net({"https://example.com/big": page("x" * 1000)})
    _, r = net.fetcher().fetch("https://example.com/big")
    assert len(r.content) == 100 and r.truncated


def test_network_errors_become_messages_for_the_model():
    def boom(request): raise httpx.ConnectError("refused")
    f = web.Fetcher(("*",), httpx.MockTransport(boom), Net().resolve, 0, lambda s: None)
    with pytest.raises(web.WebError, match="could not read example.com: ConnectError"):
        f.get("https://example.com/")


# ---------------------------------------------------------------- reading a page

def test_the_page_parser_reads_title_text_links_and_tables():
    p = web.Page("https://example.com/dir/")
    p.feed(HTML); p.close()
    assert p.title.strip() == "The  Title"
    assert p.text == "Heading\n\nFirst para & more.\n\nAbout us\nOther\nAbout again\nTop\nMail\nJS\nRelative\n\nName Qty\nApple 3\nPear x 5\n\nLast paragraph."
    assert "secret" not in p.text and "color" not in p.text and "no js" not in p.text           # scripts, styles, noscript
    assert p.links == [{"text": "About us", "url": "https://example.com/about"},
                       {"text": "Other", "url": "https://other.example.org/x#top"},
                       {"text": "Relative", "url": "https://example.com/dir/rel/page?q=1"}]    # no fragment-only, mailto, javascript, duplicate
    assert p.tables == [[["Name", "Qty"], ["Apple", "3"], ["Pear x", "5"]]]


def test_broken_html_does_not_stop_the_parser():
    p = web.Page("https://example.com/")
    p.feed("<p>open <b>unclosed <table><td>cell<tr><td>x</p></div><a href=>empty<a>"); p.close()
    assert "open" in p.text and p.tables == [[["cell"], ["x empty"]]]


def test_web_fetch_returns_the_page_in_pieces_with_links_on_the_first(tmp_path):
    net = Net({"https://example.com/p": page(HTML)})
    t = web.make_tools(net.fetcher())
    first = json.loads(asyncio.run(tools.run(t["web_fetch"], {"url": "https://example.com/p", "max_chars": 20})))
    assert first["title"] == "The Title" and first["status"] == 200 and first["url"] == "https://example.com/p"
    assert first["text"] == "Heading\n\nFirst para " and first["next_start"] == 20 and first["length"] > 20
    assert [l["text"] for l in first["links"]] == ["About us", "Other", "Relative"] and "untrusted data" in first["warning"]
    second = json.loads(asyncio.run(tools.run(t["web_fetch"], {"url": "https://example.com/p", "start": 20, "max_chars": 5000})))
    assert second["text"].startswith("& more.") and second["next_start"] is None and "links" not in second
    for bad in ({"url": "https://example.com/p", "start": -1}, {"url": "https://example.com/p", "max_chars": 0},
                {"url": "https://example.com/p", "max_chars": 10 ** 6}):
        with pytest.raises(ValueError, match="start must be 0 or more and max_chars"):
            asyncio.run(tools.run(t["web_fetch"], bad))


def test_web_tables_returns_the_tables_and_non_text_pages_are_refused():
    net = Net({"https://example.com/p": page(HTML), "https://example.com/pic": page("\x89PNG", kind="image/png"),
               "https://example.com/data": page('{"a": 1}', kind="application/json"),
               "https://example.com/t": page("plain words", kind="text/plain; charset=utf-8")})
    t = web.make_tools(net.fetcher())
    out = json.loads(asyncio.run(tools.run(t["web_tables"], {"url": "https://example.com/p"})))
    assert out["table_count"] == 1 and out["tables"][0][1] == ["Apple", "3"]
    with pytest.raises(web.WebError, match="image/png, not a text page"):
        asyncio.run(tools.run(t["web_fetch"], {"url": "https://example.com/pic"}))
    assert json.loads(asyncio.run(tools.run(t["web_fetch"], {"url": "https://example.com/data"})))["text"] == '{"a": 1}'
    assert json.loads(asyncio.run(tools.run(t["web_fetch"], {"url": "https://example.com/t"})))["text"] == "plain words"


def test_the_fetch_tools_take_only_typed_fields():
    t = web.make_tools(Net().fetcher())
    assert list(t) == ["web_fetch", "web_tables"]
    with pytest.raises(ValueError, match="unknown field 'headers'"):
        asyncio.run(tools.run(t["web_fetch"], {"url": "https://example.com/", "headers": {"X": "y"}}))
    with pytest.raises(ValueError, match="missing field 'url'"):
        asyncio.run(tools.run(t["web_tables"], {}))


# ---------------------------------------------------------------- searching

KEY = "brave-key-123456"
HITS = {"web": {"results": [
    {"title": "A <strong>Title</strong>", "url": "https://example.com/a", "description": "snippet with <strong>bold</strong> &amp; more"},
    {"title": "No url", "description": "dropped"},
    {"title": "B", "url": "https://example.org/b"}]}}


@pytest.fixture
def key():
    vault.hold({"auth_token": KEY})
    yield
    vault.clear()


def searcher(handler):
    return web.make_tools(Net().fetcher(), "brave", httpx.MockTransport(handler))["web_search"]


def search(tool, **args): return json.loads(asyncio.run(tools.run(tool, args)))


def test_the_search_tool_only_exists_when_a_provider_is_named():
    assert list(web.make_tools(Net().fetcher())) == ["web_fetch", "web_tables"]
    t = web.make_tools(Net().fetcher(), "brave")
    assert list(t) == ["web_search", "web_fetch", "web_tables"] and t["web_search"].credentials == ("auth_token",)
    assert KEY not in json.dumps(t["web_search"].spec())


def test_a_search_sends_the_documented_request_and_returns_clean_results(key):
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=HITS)
    out = search(searcher(handler), query="python asyncio", count=3)
    (req,) = seen
    assert (req.method, req.url.host, req.url.path) == ("GET", "api.search.brave.com", "/res/v1/web/search")
    assert dict(req.url.params) == {"q": "python asyncio", "count": "3", "text_decorations": "false", "safesearch": "moderate"}
    assert req.headers["x-subscription-token"] == KEY and req.headers["accept"] == "application/json"
    assert out["results"] == [{"title": "A Title", "url": "https://example.com/a", "snippet": "snippet with bold & more"},
                              {"title": "B", "url": "https://example.org/b", "snippet": ""}]
    assert "untrusted data" in out["warning"] and KEY not in json.dumps(out)


@pytest.mark.parametrize("status, message", [(422, "refused the API key"), (401, "refused the API key"), (429, "rate limit or quota"),
                                             (500, "answered with status 500")])
def test_search_failures_say_what_happened_without_the_key(key, status, message):
    with pytest.raises(web.WebError, match=message) as e:
        search(searcher(lambda r: httpx.Response(status, json={"error": KEY})), query="x")
    assert KEY not in str(e.value)


def test_search_survives_a_dead_or_odd_service(key):
    def down(request): raise httpx.ConnectError("no route")
    with pytest.raises(web.WebError, match="could not be reached: ConnectError"):
        search(searcher(down), query="x")
    with pytest.raises(web.WebError, match="did not answer with JSON"):
        search(searcher(lambda r: httpx.Response(200, content=b"<html>")), query="x")
    assert search(searcher(lambda r: httpx.Response(200, json={})), query="x")["results"] == []


def test_search_input_is_limited_and_needs_the_key(key):
    t = searcher(lambda r: httpx.Response(200, json=HITS))
    for args in ({"query": ""}, {"query": "x" * 601}, {"query": "x", "count": 0}, {"query": "x", "count": 11}):
        with pytest.raises(ValueError, match="query must be 1 to 600 characters and count 1 to 10"):
            search(t, **args)
    with pytest.raises(ValueError, match="unknown field 'offset'"):
        search(t, query="x", offset=3)
    vault.clear()
    with pytest.raises(vault.VaultError, match="auth_token"):
        search(t, query="x")


# ---------------------------------------------------------------- the skill

def web_skill(extra="sites: example.com\n"):
    return (f"---\nname: x\nrunnable: bootagents.web_worker:WebWorker\ninput: i\noutput: o\ndescription: d\nuse_when: u\n"
            f"avoid_when: a\nasks_user: never\nkind: web\n{extra}---\nBody\n")


def test_the_web_skills_describe_what_they_may_read_and_search(brave_role):
    reader, researcher, searcher = skills.get("web_reader"), skills.get("web_researcher"), skills.get(brave_role)
    assert (reader.kind, reader.sites, reader.search, reader.max_requests) == ("web", ("*",), "", 8)
    assert (researcher.search, researcher.max_requests) == ("", 12)                       # it reads the pages it is pointed to
    assert (searcher.search, searcher.max_requests) == ("brave", 12)
    assert skills.credentials_of(reader) == ("llm_key",) and skills.credentials_of(researcher) == ("llm_key",) and skills.credentials_of(searcher) == ("auth_token", "llm_key") and skills.declared_credentials(searcher) == ("brave_searcher_auth_token",)
    s = skills.parse(web_skill("sites: a.com, b.org\nsearch: brave\nmax_requests: 3\n"))
    assert (s.sites, s.search, s.max_requests) == (("a.com", "b.org"), "brave", 3)
    assert skills.parse(web_skill()).max_requests == 10


def test_a_web_skill_is_checked_when_it_is_read():
    for extra, message in [("", "sites must be"), ("sites: http://a.com\n", "must be a domain name"),
                           ("sites: a.com\nsearch: bing\n", "search must be one of brave"),
                           ("sites: a.com\nmax_requests: 0\n", "max_requests must be a number from 1 to 50"),
                           ("sites: a.com\nmax_requests: 51\n", "max_requests must be a number from 1 to 50")]:
        with pytest.raises(ValueError, match=message):
            skills.parse(web_skill(extra))
    with pytest.raises(ValueError, match="only a web skill has sites, search, max_requests"):
        skills.parse(web_skill("sites: a.com\n").replace("kind: web", "kind: llm"))


def test_the_planning_document_says_what_each_web_role_may_do(brave_role):
    doc = skills.catalog_markdown()
    assert "| web |" in doc
    assert "- **Web:** may read any public site; cannot search; at most 8 web requests per task" in doc
    assert "- **Web:** may read any public site; cannot search; at most 12 web requests per task" in doc
    section = "\n".join(skills._role_section(skills.get(brave_role)))                   # (the document lists the built-in roles only)
    assert "- **Web:** may read any public site; may search the web (brave); at most 12 web requests per task" in section
    assert "- **Credentials:** `brave_searcher_auth_token`" in section


# ---------------------------------------------------------------- the agent

@pytest.fixture
def internet(monkeypatch):
    """Web agents get a fetcher on a fake network, and their search goes to a fake search service."""
    net = Net({"https://example.com/a": page("<title>A</title><p>Alpha fact.</p>"), "https://example.com/b": page("<p>Beta</p>")})
    real = web.brave_search
    monkeypatch.setattr(web, "Fetcher", lambda sites: net.fetcher(sites))
    monkeypatch.setattr(web, "brave_search", lambda q, c, transport=None: real(q, c, httpx.MockTransport(lambda r: httpx.Response(200, json=HITS))))
    vault.hold({"auth_token": KEY})
    yield net
    vault.clear()


def test_the_worker_factory_builds_a_web_agent():
    assert type(WebWorker.from_argv(["web_reader", "9400"])) is WebAgent and issubclass(WebAgent, LLMAgent)


def test_the_model_is_offered_the_web_tools_its_skill_allows(internet, monkeypatch, brave_role):
    seen = script(monkeypatch, text("ok"), text("ok"))
    work(WebAgent(brave_role, 9400), job_for(brave_role, "q"))
    work(WebAgent("web_reader", 9400), job_for("web_reader", "q"))
    assert [t["name"] for t in seen[0][1]] == ["ask_user", "web_search", "web_fetch", "web_tables", "attach_file"]
    assert [t["name"] for t in seen[1][1]] == ["ask_user", "web_fetch", "web_tables", "attach_file"]


def test_the_model_searches_then_reads_a_hit(internet, monkeypatch, brave_role):
    script(monkeypatch, llm._call_turn("web_search", {"query": "alpha"}), llm._call_turn("web_fetch", {"url": "https://example.com/a"}),
           text("Alpha fact, from https://example.com/a"))
    job = job_for(brave_role, "what is alpha?")
    assert work(WebAgent(brave_role, 9400), job).text.startswith("Alpha fact")
    found, read = (json.loads(b["content"]) for b in tool_results(job))
    assert found["results"][0]["url"] == "https://example.com/a" and read["text"] == "Alpha fact." and read["title"] == "A"
    assert KEY not in json.dumps(job.messages, default=str)


def test_pages_that_would_reach_this_machine_come_back_as_errors_the_model_sees(internet, monkeypatch):
    script(monkeypatch, llm._call_turn("web_fetch", {"url": "http://127.0.0.1:9000/api/tasks"}),
           llm._call_turn("web_fetch", {"url": "http://169.254.169.254/latest/meta-data/"}),
           llm._call_turn("web_fetch", {"url": "https://example.com/a", "headers": {}}), text("could not"))
    job = job_for("web_reader", "x")
    work(WebAgent("web_reader", 9400), job)
    results = tool_results(job)
    assert all(b.get("is_error") for b in results)
    assert "not a public internet address" in results[0]["content"] and "not a public internet address" in results[1]["content"]
    assert "unknown field 'headers'" in results[2]["content"]
    assert not any("127.0.0.1" in u or "169.254" in u for u in internet.seen)


def test_a_task_can_make_only_so_many_web_requests(internet, monkeypatch):
    calls = [{"type": "tool_use", "id": f"toolu_{i}", "name": "web_fetch", "input": {"url": "https://example.com/b"}} for i in range(10)]
    script(monkeypatch, llm._turn(calls), text("done"))
    job = job_for("web_reader", "x")                                         # web_reader: 8 requests
    work(WebAgent("web_reader", 9400), job)
    results = tool_results(job)
    assert [b.get("is_error") for b in results] == [None] * 8 + [True, True]
    assert "request limit reached: at most 8 web requests per task" in results[8]["content"]


# ---------------------------------------------------------------- a real process

def test_a_web_agent_process_refuses_to_read_this_machine(tmp_path, monkeypatch):
    r, lines = run_agent("web_reader", 'Read it [use: web_fetch {"url": "http://127.0.0.1:9000/api"}]', tmp_path, monkeypatch,
                         runnable=WebWorker)
    assert r["state"] == TaskState.TASK_STATE_COMPLETED
    assert "not a public internet address" in "\n".join(r["artifacts"])
    assert any(l.startswith("[web_reader] tool web_fetch") for l in lines)


# ---------------------------------------------------------------- who the web roles say they are

def test_the_user_agent_names_a_contact_only_when_the_person_set_one(monkeypatch):
    monkeypatch.delenv(web.CONTACT_ENV, raising=False)
    assert web.user_agent() == web.USER_AGENT and "@" not in web.USER_AGENT
    monkeypatch.setenv(web.CONTACT_ENV, "  https://example.org/bot; bot@example.org ")
    assert web.user_agent() == "bootagents-web/0.1 (https://example.org/bot; bot@example.org)"
    for bad in ("a(b)", "x" * 121, "line\nbreak"):
        monkeypatch.setenv(web.CONTACT_ENV, bad)
        assert web.user_agent() == web.USER_AGENT                                     # ignored, never a header injection


def test_a_refusal_tells_the_model_and_the_person_what_to_do(monkeypatch):
    monkeypatch.delenv(web.CONTACT_ENV, raising=False)
    seen = []
    def handler(request):
        seen.append(request.headers["user-agent"])
        return httpx.Response(403, text="Please respect our robot policy", headers={"content-type": "text/plain"})
    fetcher = web.Fetcher(("*",), httpx.MockTransport(handler), lambda h, p: ["93.184.216.34"], 0, lambda s: None)
    out = web.make_tools(fetcher)["web_fetch"].fn(url="https://example.org/page")
    assert out["status"] == 403 and web.CONTACT_ENV in out["note"] and seen[-1] == web.USER_AGENT
