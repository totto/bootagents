"""Type 1, PlainAgent: no LLM. A standard Python function wrapped in the agent lifecycle."""
import skills
from functions import agents, properties, tools, trace
from functions.core.agent import Agent, Done


class PlainAgent(Agent):
    """Base class of every plain agent. Runs the Python function named by the skill's `handler` (a function registered
    in functions.tools, normally in src/handlers) on the task text and returns what it returns: read or update a
    database, process the input, call a service. A JSON task supplies the function's arguments; plain text goes into its
    single required string field."""
    about = agents.about("plain")
    declares = properties.Plain                 # what it needs and accepts, with the defaults

    def check_guards(self, job):
        super().check_guards(job)
        t = tools.resolve_handler(skills.get(self.role).handler)
        for name, marked, does in (("read_only", t.writes, "changes data"), ("no_network", t.network, "uses the network")):
            if job.guards.get(name) and marked:
                raise PermissionError(f"the guardrail {name} ({self.held_by(job, name)}) does not allow {t.name}, which {does}")

    async def work(self, job, up):
        s = skills.get(self.role)
        t = tools.resolve_handler(s.handler)
        await self.say(up, f"running {s.handler}")
        args = tools.args_from_task(t, job.task.text)
        out = await tools.run(t, args)
        await self.note(job, up, "tool", name=t.name, input=args, output=out, error=False)
        return Done(out)
