"""Type 6, WebAgent: an LLM agent that reads web pages and, if its skill names a search provider, searches the web.

The skill (`kind: web`) says which `sites` it may read (domains, or `*` for any public site), optionally which `search`
provider it may use (needs that provider's key among its credentials) and how many web `max_requests` one task may make. From
that this agent builds the tools of functions.web (`web_fetch`, `web_tables`, and `web_search`) and offers them to the model
next to any `tools:` the skill lists. Every request goes through the locked-down fetcher there: allowed sites, public addresses
only, robots.txt, paced, size-limited. The agent only reads; what it returns is untrusted text from the internet. The
conversation, step cap, questions to the human and errors are LLMAgent's.

A skill with `search: site` is a site-search role: instead of those tools it offers `site_find_search`, `site_search` and
`site_read`, bound for each task to the site whose address the task text names (see web.SiteSearch)."""
import functools
import skills
from functions import agents, properties, web
from functions.core.llm_agent import LLMAgent
from functions.core.agent import Result


class WebAgent(LLMAgent):
    """Base class of every web agent (see the module docstring)."""
    about = agents.about("web")
    declares = properties.Web                 # what it needs and accepts, with the defaults
    max_steps = 10                      # a few searches and reads, then the answer

    @functools.cached_property
    def web_tools(self) -> dict:
        return self.page_tools(skills.get(self.role))

    @staticmethod
    def page_tools(s, within: tuple = ()) -> dict:
        more = {"within": within} if within else {}                 # guardrails: further lists a host has to be on
        fetcher = (web.Fetcher((web.host_of(s.endpoint),), exact=True, **more) if s.endpoint
                   else web.Fetcher(s.sites, **more))
        return web.make_tools(fetcher, s.search or None, endpoint=s.endpoint, auth_header=s.auth_header)

    def tools_for(self, job) -> dict:
        """The web tools of this task: the same for every task, except that a site-search role's are bound to the task's site."""
        s = skills.get(self.role)
        within = job.guards.get("sites", ())
        if s.search != "site":
            if not within and s is skills.raw(self.role) and not (s.endpoint or s.based_on):   # nothing of a skillset or a
                return self.web_tools                          # guardrail in it: one fetcher, which paces all tasks' requests
            if job.site_tools is None:                       # a skillset can change the role between tasks: built per task
                job.site_tools = self.page_tools(s, within)
            return job.site_tools
        if job.site_tools is None:
            more = {"within": within} if within else {}
            job.site_tools = web.make_site_tools(job.task.text, s.sites, lambda scope: web.Fetcher(scope, **more))
        return job.site_tools

    def may_ask_caller(self, job):
        """A role that reads any site is not offered ask_caller: a page could have it ask for data and send it away."""
        return "*" not in skills.get(self.role).sites and super().may_ask_caller(job)

    def tool_of(self, job, name):
        return self.tools_for(job).get(name) or super().tool_of(job, name)

    def extra_tools(self, job):
        return [t.spec() for t in self.tools_for(job).values()]

    async def run_call(self, job, up, call):
        mine = self.tools_for(job)
        if call.name not in mine:
            return await super().run_call(job, up, call)
        limit = job.guards.low("max_requests", skills.get(self.role).max_requests)
        job.requests += 1
        if job.requests > limit:
            return Result(f"request limit reached: at most {limit} web requests per task. Answer with what you have.", error=True)
        return await self.run_tool(up, mine[call.name], call)
