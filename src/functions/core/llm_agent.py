"""Type 2, LLMAgent: an LLM conversation that can call tools."""
import json
import skills
from functions import agents, history, llm, mcp_tools, properties, results, tools, trace, vault
from functions.core.agent import Agent, Done, Job, Pause, Result
from functions.tokens import estimate

ATTACH = "attach_file"            # the tool every LLM agent has to return a file (handlers.files)
MAX_ASKS = 2                      # questions one task may put to the human
MAX_CALLER_ASKS = 3               # and to the agent that started it


class LLMAgent(Agent):
    """Base class of every LLM agent. The model calls the tools its skill lists (and may ask the human); the agent runs
    them and feeds the results back, until the model answers. max_steps caps the number of model turns. Subclasses can
    offer more tools by overriding extra_tools (LoopAgent adds spawn_subagents) and handle them in run_call."""
    about = agents.about("llm")
    declares = properties.LLM                 # what it needs and accepts, with the defaults
    max_steps = 6
    can_ask = True                    # False for an agent that has no one to ask (it is not offered the ask_user tool)
    can_attach = True                 # False for an agent whose answer is not a task result (it is not offered attach_file)

    def extra_tools(self, job: Job) -> list[dict]:
        return []

    def remote_tools(self, job: Job) -> dict:
        """The tools of the MCP servers the role attaches (functions.mcp_tools), made once per task. A call is made here, in
        this process: it is not a sub-agent."""
        if not skills.get(self.role).mcp:
            return {}
        if job.remote_tools is None:
            job.remote_tools = mcp_tools.make_tools(skills.get(self.role))
        return job.remote_tools

    # ---- who may be asked
    def may_ask(self, job: Job) -> bool:
        """Whether this task's model may put a question to the human: never for a role that says it never asks, or a task with
        the guardrail no_questions."""
        return self.may_approve(job) and skills.get(self.role).asks_user != "never"

    def may_approve(self, job: Job) -> bool:
        """Whether the human can be asked to approve a call (the question is made by code, not by the model)."""
        return self.can_ask and not job.guards.get("no_questions")

    def may_ask_caller(self, job: Job) -> bool:
        """Whether there is an agent above to ask (the top agent's caller is the human)."""
        return self.can_ask and bool(job.task.parent_id) and job.caller_asks < MAX_CALLER_ASKS

    def tool_of(self, job: Job, name: str) -> "tools.Tool | None":
        """The tool the model would run by this name, which says whether it changes data or uses the network. A class with
        tools of its own (sql, web) adds them."""
        if remote := self.remote_tools(job).get(name):
            return remote
        if name in skills.get(self.role).tools or name == ATTACH:
            return tools.get(name)
        return None

    def tool_specs(self, job: Job) -> list[dict]:
        specs = [llm.ASK_TOOL] if self.may_ask(job) and job.asks < MAX_ASKS else []
        if self.may_ask_caller(job):
            specs.append(llm.ASK_CALLER_TOOL)
        specs = specs + tools.specs(skills.get(self.role).tools)
        specs += [t.spec() for t in self.remote_tools(job).values() if self.may_approve(job) or not t.approval]
        specs += self.extra_tools(job)
        if self.can_attach and ATTACH not in skills.get(self.role).tools:
            specs += tools.specs((ATTACH,))
        if (keep := skills.get(self.role).keep_tools) is not None:           # a skillset's role that keeps only some tools
            specs = [s for s in specs if s["name"] in (*llm.ALWAYS, ATTACH) or s["name"] in keep]
        if job.guards:
            specs = [s for s in specs if s["name"] in llm.ALWAYS or not job.guards.refuses_tool(s["name"], self.tool_of(job, s["name"]))]
        rules = job.task.skillset
        return specs if rules is None else [s for s in specs if s["name"] in llm.ALWAYS or rules.allows_tool(s["name"])]

    def refuse_tool(self, job: Job, call: llm.Call) -> "Result | None":
        """A tool the skillset or a guardrail does not allow is not run, even if the model names it (asking and delegating are
        not tools: they have rules of their own). The refusal goes back to the model as the tool's result."""
        rules = job.task.skillset
        keep = skills.get(self.role).keep_tools
        if keep is not None and call.name not in (*llm.ALWAYS, ATTACH, *keep):
            return Result(f"tool '{call.name}' is not one of this role's tools", error=True)
        if rules is not None and call.name not in llm.ALWAYS and not rules.allows_tool(call.name):
            return Result(f"tool '{call.name}' is not allowed by the skillset {rules.name!r}", error=True)
        if job.guards and call.name not in llm.ALWAYS:
            if name := job.guards.refuses_tool(call.name, self.tool_of(job, call.name)):
                return Result(f"tool '{call.name}' is not allowed by the guardrail {name} ({self.held_by(job, name)})", error=True)

    def check_tokens(self, job: Job) -> None:
        """Stop before another model call once the skillset's token limit is used up (this agent's calls and the sub-agents'
        that have reported)."""
        rules = job.task.skillset
        used = job.ledger.total.total
        if rules is not None and rules.max_tokens is not None and used > rules.max_tokens:
            raise RuntimeError(f"{self.role} stopped: the skillset {rules.name!r} allows {rules.max_tokens} tokens and {used} were used")
        if (limit := job.guards.get("max_tokens")) is not None and used > limit:
            raise RuntimeError(f"{self.role} stopped by the guardrail max_tokens ({self.held_by(job, 'max_tokens')}): it allows "
                               f"{limit} tokens and {used} were used")

    def can_take_a_step(self, job: Job) -> bool:
        """Whether another model call is possible, so that asking for a better answer cannot lose the one there is."""
        try: self.check_tokens(job)
        except RuntimeError: return False
        return job.steps < self.turns(job)

    def turns(self, job: Job) -> int:
        """The model turns this task may take: the class's limit (and one more for each question a sub-agent put to it, which
        takes a turn to answer), or a guardrail's if that is lower."""
        return job.guards.low("max_steps", self.max_steps + job.questions_heard)

    async def between_steps(self, job: Job, up) -> "Pause | None":
        """What has to happen before the next step (a loop agent collects a round here); a Pause to wait for an answer."""
        return None

    async def before_answer(self, job: Job, up) -> bool:
        """Whether something keeps the model's answer from being the result yet, so that it gets another turn."""
        return False

    def prompt_rules(self, job: Job):
        """The skillset the system prompt is made under."""
        return job.task.skillset

    async def record_input(self, job: Job, up, specs: list[dict], skillset) -> None:
        """For debug: what this model call is given. Only what is new since the call before, so that a long conversation is
        not written over and over."""
        if not trace.on():
            return
        system = llm.prompt_for(self.role, specs, job.task.brief, skillset)
        data = {"step": job.steps, "model": llm.model(self.role), "offline": not llm.live(self.role),
                "messages": job.messages[job.sent_messages:]}
        if system != job.sent_system: data["system"] = job.sent_system = system
        if specs != job.sent_tools: data["tools"] = job.sent_tools = specs
        job.sent_messages = len(job.messages)
        await self.note(job, up, "model_input", **data)

    async def work(self, job, up):
        while True:
            self.check_deadline(job)
            if held := await self.between_steps(job, up): return held
            if job.queue:                                                # run the tool calls of the last model turn
                call = job.queue[0]
                out = self.refuse_tool(job, call) or await self.run_call(job, up, call)
                if isinstance(out, Pause): return out
                job.queue.pop(0)
                block = {"type": "tool_result", "tool_use_id": call.id, "content": out.text}
                if out.error: block["is_error"] = True
                await self.note(job, up, "tool", name=call.name, input=call.input, output=out.text, error=out.error)
                job.tool_results.append(block)
                continue
            if job.tool_results:                                         # hand the results back to the model
                job.messages.append({"role": "user", "content": job.tool_results}); job.tool_results = []
                if dropped := history.shrink(job.messages):              # older long results become stubs: they were paid for on every step
                    await self.note(job, up, "shrunk", characters=dropped)
            if job.steps >= self.turns(job):
                raise RuntimeError(f"{self.role} used all {self.turns(job)} steps without finishing")
            self.check_tokens(job)
            job.steps += 1
            specs, skillset = self.tool_specs(job), self.prompt_rules(job)
            rules = {"skillset": skillset} if skillset is not None else {}      # only a session with rules passes them
            await self.record_input(job, up, specs, skillset)
            turn = await llm.chat(self.role, job.messages, specs, job.task.brief, **rules)
            job.ledger.add(self.role, turn.usage)                        # count the call, even if the task then fails
            await self.note(job, up, "model", step=job.steps, blocks=turn.blocks, usage=turn.usage.to_dict(),
                            seconds=round(turn.seconds, 2))
            if turn.parts: await self.say(up, self.token_line(turn))      # live calls only: where this call's tokens went
            job.messages.append({"role": "assistant", "content": turn.blocks})
            if turn.cut:                                                 # a cut answer is never passed on as a whole one
                raise RuntimeError(f"{self.role}'s answer was cut off: it is longer than the model can give in one turn")
            if not turn.calls:
                if await self.before_answer(job, up): continue
                text = self.final_text(job, turn.text)
                if skills.get(self.role).returns == "json" and results.as_json(text) is None and not job.json_retried:
                    job.json_retried = True                              # once: the check at the end then fails the task
                    job.messages.append({"role": "user", "content": "That is not valid JSON. Answer again with only the JSON, "
                                                                    "complete, with nothing before or after it."})
                    continue
                limit = skills.get(self.role).max_result_tokens
                if limit and (size := estimate(text)) > limit:
                    if not job.shortened and self.can_take_a_step(job):
                        job.shortened = True
                        await self.say(up, f"the result is about {size:,} tokens, over {limit:,}: asking for a shorter one")
                        job.messages.append({"role": "user", "content": (
                            f"That result is about {size} tokens and yours may be at most {limit}. Answer again, compressed to fit: "
                            "keep what matters for the task and drop the rest. Text put in with {{result:NAME}} counts too."
                            + (" Answer with only valid JSON." if skills.get(self.role).returns == "json" else ""))})
                        continue
                    await self.say(up, f"the result is about {size:,} tokens, over {limit:,}: passed on whole")     # never cut
                return Done(text)
            job.queue = list(turn.calls)

    def final_text(self, job: Job, text: str) -> str:
        """The answer as it is returned (LoopAgent puts sub-agents' results where the model asked for them)."""
        return text

    @staticmethod
    def token_line(turn: llm.Turn) -> str:
        """One log line for a live model call: what it cost, how long it took and where the input went (the eval rig reads it,
        see evals/runner.py)."""
        u = turn.usage
        cached = f", {u.cache_read:,} cached" if u.cache_read else ""
        written = f", {u.cache_write:,} written to the cache" if u.cache_write else ""
        parts = ", ".join(f"{name} {n:,}" for name, n in turn.parts.items())
        return f"model call: in {u.input:,}{cached}{written}, out {u.output:,}, {turn.seconds:.1f} s (input by part, about: {parts})"

    async def run_call(self, job: Job, up, call: llm.Call) -> "Result | Pause":
        """Run one tool call of the model and return its result (or a Pause when someone has to answer first)."""
        if call.name == llm.ASK:
            if job.pending_answer is not None:                           # resumed: the human answered
                answer, job.pending_answer = job.pending_answer, None
                job.asks += 1
                return Result(answer)
            if not self.may_ask(job) or job.asks >= MAX_ASKS:
                return Result("you cannot ask the human in this task: go on with what you have", error=True)
            return Pause(call.input.get("question", "?"), ("self", None))
        if call.name == llm.ASK_CALLER:
            if job.pending_answer is not None:                           # resumed: the caller answered
                answer, job.pending_answer = job.pending_answer, None
                job.caller_asks += 1
                return Result(answer)
            if not self.may_ask_caller(job):
                return Result("you cannot ask your caller any more: go on with what you have", error=True)
            return Pause(call.input.get("question", "?"), ("caller", None))
        if remote := self.remote_tools(job).get(call.name):
            return await self.run_remote(job, up, remote, call)
        if call.name in skills.get(self.role).tools or (call.name == ATTACH and self.can_attach):
            return await self.run_tool(up, tools.get(call.name), call)
        return Result(f"unknown tool '{call.name}'", error=True)

    async def run_remote(self, job: Job, up, tool: tools.Tool, call: llm.Call) -> "Result | Pause":
        """A tool of an MCP server. One that changes data runs only after the human said yes to this very call."""
        if not tool.approval:
            return await self.run_tool(up, tool, call)
        if held := self.approval(job, tool, call):
            return held
        await self.say(up, f"approved by the human: {call.name}")
        out = await self.run_tool(up, tool, call)
        if out.error:
            out.text += "\nThe change may or may not have been made: check before you try it again."
        return out

    def approval(self, job: Job, tool: tools.Tool, call: llm.Call) -> "Result | Pause | None":
        """None when the human has approved the call; else the Pause that asks them, or what the model is told instead. An
        answer counts only for the call that was shown (job.approving)."""
        if not self.can_ask:
            return Result(f"{call.name} needs the human's approval and this agent has no one to ask", error=True)
        if job.guards.get("no_questions"):
            return Result(f"{call.name} needs the human's approval and the guardrail no_questions keeps it from being asked",
                          error=True)
        if job.approving != call.id or job.pending_answer is None:
            if errors := tools.validate(call.input, tool.schema):          # do not ask about a call that cannot be made
                return Result(f"bad input for {call.name}: " + "; ".join(errors), error=True)
            try: question = mcp_tools.question(call.name, call.input)
            except ValueError as e: return Result(str(e), error=True)
            job.approving, job.pending_answer = call.id, None
            return Pause(question, ("self", None))
        answer, job.pending_answer, job.approving = job.pending_answer, None, None
        if answer.strip().lower() in ("yes", "y"):
            return None
        return Result(f"The human did not approve this call, so it was not made. Their answer: {answer}", error=True)

    async def run_tool(self, up, tool: tools.Tool, call: llm.Call) -> Result:
        """Run one registered (or generated) tool for the model; an error goes back to the model as an error result."""
        await self.say(up, f"tool {call.name} {json.dumps(call.input)[:60]}")
        attached = results.task_list()
        before = len(attached)
        try:
            out = await tools.run(tool, call.input)
            if made := attached[before:]:                                # the model is told what went along, never shown it
                out += f"\n[attached to your result: {results.describe(made)}]"
            return Result(out)
        except Exception as e:                                           # let the model recover (it never sees a credential)
            return Result(vault.scrub(f"{type(e).__name__}: {e}"), error=True)
