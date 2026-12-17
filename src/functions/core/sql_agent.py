"""Type 5, SQLAgent: an LLM agent that is a general SQL interface: it reads, inserts and updates rows of its database from
instructions in words.

The skill (`kind: sql`, `database: <file>` or `connection: <credential>`) only names the database. The agent offers the model six
typed tools over it (`sql_describe`, `sql_ensure_table`, `sql_select`, `sql_export`, `sql_insert`, `sql_update`; see functions.sql) next to any
`tools:` the skill lists. The model turns the instruction, or a SQL statement it was given, into calls of those tools; it never
writes SQL itself: names are checked, values are bound parameters, a table is only created when it is missing, and a row is only
inserted again when the instruction names no key. A skillset that denies `sql_insert` and `sql_update` makes the role read only.
The conversation, steps cap, questions to the human and errors are LLMAgent's."""
import skills
from functions import agents, properties, sql
from functions.core.llm_agent import LLMAgent


class SQLAgent(LLMAgent):
    """Base class of every sql agent (see the module docstring)."""
    about = agents.about("sql")
    declares = properties.SQL                 # what it needs and accepts, with the defaults

    def tools_for(self, job) -> dict:
        """The tools over this task's database: built per task, because a connection may differ from one skillset to the next."""
        if job.sql_tools is None:
            s = skills.get(self.role)
            only = self.tables(job, s)
            job.sql_tools = sql.make_tools(sql.SQLite(sql.database_file(s)), only)     # the file, or the one the connection names
        return job.sql_tools

    @staticmethod
    def tables(job, s) -> list | None:
        """The only tables this task may use: the role's, narrowed by the guardrail; None for any."""
        guarded = job.guards.get("table")
        if guarded is None:
            return list(s.table) or None
        return sorted(guarded & set(s.table) if s.table else guarded)

    def check_guards(self, job):
        super().check_guards(job)
        if self.tables(job, skills.get(self.role)) == []:            # (an empty list would mean any table)
            raise PermissionError(f"the guardrail table ({self.held_by(job, 'table')}) leaves {self.role} no table it may use")

    def tool_of(self, job, name):
        return self.tools_for(job).get(name) or super().tool_of(job, name)

    def extra_tools(self, job):
        return [t.spec() for t in self.tools_for(job).values()]

    async def run_call(self, job, up, call):
        mine = self.tools_for(job)
        if call.name in mine:
            return await self.run_tool(up, mine[call.name], call)
        return await super().run_call(job, up, call)
