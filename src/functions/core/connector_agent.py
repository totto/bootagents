"""Type 7, ConnectorAgent: the base of every agent that reaches one configured outside system (an API, a file store).

It is a plain agent whose function is the class itself: there is no model. The task is one call,
`{"operation": "...", "params": {...}}`; the agent checks it against what its role offers, runs it as a tool (so the role's key is
readable only inside it, the call has a timeout and the result is scrubbed) and returns what came back, marked as data from
outside. Where it goes, how it authenticates and what it offers are the role's configuration, never the task's.

A subclass says which operations a role offers (`offered`) and runs one (`handle`)."""
from dataclasses import replace
import skills
from functions import connectors, properties, tools
from functions.core.agent import Agent, Done
from functions.core.plain_agent import PlainAgent

SCHEMA = {"type": "object", "properties": {"operation": {"type": "string"}, "params": {"type": "object"}},
          "required": ["operation", "params"]}


class ConnectorAgent(PlainAgent):
    """Base class of every connector (see the module docstring)."""
    declares = properties.Connector

    def offered(self, s) -> list[str]:
        """The operations the role offers."""
        raise NotImplementedError

    def handle(self, s, operation: str, params: dict) -> dict:
        """Run one of them (in a thread, inside the tool that may read the role's key) and return what came back."""
        raise NotImplementedError

    def uses_token(self, s) -> bool:
        return bool(s.auth) and s.auth != "none"

    def check_guards(self, job):
        Agent.check_guards(self, job)                        # not PlainAgent's: there is no function to look at, only the class
        if not self.guarded(job, skills.get(self.role)).operations:
            raise PermissionError(f"the guardrail operations ({self.held_by(job, 'operations')}) leaves {self.role} no call to make")

    def guarded(self, job, s):
        """The role as the guardrails of this task leave it: fewer operations and files, a lower size limit."""
        changes = {}
        if (limit := job.guards.get("max_bytes")) is not None:
            changes["max_bytes"] = min(limit, s.max_bytes or limit)
        if (allowed := job.guards.get("operations")) is not None:
            changes["operations"] = tuple(o for o in s.operations if o[0] in allowed)
        if groups := job.guards.get("files"):
            changes["within"] = (*s.within, *groups)
        return replace(s, **changes) if changes else s

    async def work(self, job, up):
        s = self.guarded(job, skills.get(self.role))
        operation, params = connectors.parse_call(job.task.text, self.offered(s))
        await self.say(up, f"calling {operation} {connectors.dumps(params)[:60]}")
        tool = tools.Tool(f"{self.role}_call", f"one call of {self.role}", SCHEMA,
                          lambda operation, params: self.handle(s, operation, params),
                          ("auth_token",) if self.uses_token(s) else ())
        args = {"operation": operation, "params": params}
        out = await tools.run(tool, args)
        await self.note(job, up, "tool", name=operation, input=args, output=out, error=False)
        return Done(out)
