"""Type 4, RepeatAgent: do the task again and again until a condition is met. No LLM of its own.

It runs two roles named by its skill (`worker`, `check`) in rounds, each as a sub-agent:

  1. the worker does the task (from the second round on it also gets its previous result and what the checker said was
     missing, unless it is a plain agent, which always gets the task text unchanged);
  2. the checker is given {"task", "result", "round"} (as JSON text) and says whether the task is done.

The checker's answer is a JSON object {"done": true|false, "feedback": "..."}, or plain text: one that starts with
DONE means done, anything else is the feedback. When it is done, the worker's latest result is the agent's result. After
`max_rounds` rounds without it, the agent fails and says what the last result was.

The condition is whatever the checker role is: a plain agent for an exact test (is the result valid JSON? is the status
`ready`?) or an LLM agent for a judgement (is this good enough?). The workers and the checker are leaves: they cannot
start sub-agents, and each costs one agent of the budget. The sub-agent code (starting, relaying questions, collecting
results) is LoopAgent's."""
import json, re
import skills
from functions import agents, properties, tools
from functions.core.agent import Done, Job, Pause
from functions.core.loop_agent import LoopAgent
from functions.task import MAX_DEPTH


def verdict(text: str) -> tuple[bool, str]:
    """(done, feedback) from what a checker returned: JSON {"done", "feedback"}, or text that starts with DONE."""
    try: data = json.loads(text)
    except ValueError: data = None
    if isinstance(data, dict) and "done" in data:
        return data["done"] is True, str(data.get("feedback") or "")
    return bool(re.match(r"done\b", text.strip(), re.I)), text.strip()


class RepeatAgent(LoopAgent):
    """Base class of every repeat agent (see the module docstring). Its skill gives `worker`, `check` and `max_rounds`."""
    about = agents.about("repeat")
    declares = properties.Repeat                 # what it needs and accepts, with the defaults

    def worker_task(self, job: Job, worker: skills.Skill) -> str:
        if job.round == 1 or worker.kind == "plain":
            return job.task.text
        return (f"{job.task.text}\n\nThis is attempt {job.round}. Your previous attempt was:\n{job.last}\n\n"
                f"It is not done yet: {job.feedback or 'the check did not pass'}\n"
                "Improve on it and return the complete new result.")

    def check_task(self, job: Job, checker: skills.Skill) -> str:
        data = {"task": job.task.text, "result": job.last, "round": job.round}
        if checker.kind == "plain":                                      # a plain checker takes the fields it declares
            declared = tools.resolve_handler(checker.handler).schema.get("properties", {})
            data = {k: v for k, v in data.items() if k in declared}
        return json.dumps(data)

    async def begin(self, job: Job, up, phase: str, role: str, task: str):
        """Start the one sub-agent of this phase."""
        if self.depth >= self.max_depth(job) or job.left < 1:
            raise RuntimeError(f"cannot start the {phase}er {role}: depth or budget exhausted")
        job.phase = phase
        await self.start_round(job, up, f"{phase}-{job.round}", [{"role": role, "task": task}], leaf=True)

    async def caller_question(self, job: Job, up, role: str, text: str):
        """Without a model there is nothing to answer with: the question goes one step up, or gets "nothing" at the top."""
        if job.task.parent_id:
            return Pause(f"[{role}] asks: {text}", ("child_caller", role))
        await self.reply(job, up, role, "")
        return None

    async def work(self, job, up):
        s = skills.get(self.role)
        worker, checker = skills.get(s.worker), skills.get(s.check)
        rounds = job.guards.low("max_rounds", s.max_rounds)
        while True:
            self.check_deadline(job)
            if job.phase is None:                                        # a new round: the worker goes first
                if job.round >= rounds:
                    raise RuntimeError(f"the condition was not met after {rounds} rounds; "
                                       f"the last result was: {job.last[:300]}")
                self.check_tokens(job)
                job.round += 1
                await self.say(up, f"round {job.round}/{rounds}")
                await self.note(job, up, "round", round=job.round)
                await self.begin(job, up, "work", s.worker, self.worker_task(job, worker))
            out = await self.collect(job, up)
            if not isinstance(out, dict): return out                     # a sub-agent asked the human: resume after
            result = next(iter(out.values()))
            if job.phase == "work":
                job.attachments[:] = job.round_attachments               # only those of the attempt that is returned
                job.last = result
                await self.begin(job, up, "check", s.check, self.check_task(job, checker))
                continue
            done, feedback = verdict(result)
            await self.note(job, up, "verdict", round=job.round, done=done, feedback=feedback)
            await self.say(up, f"round {job.round}: " + ("condition met" if done else f"not yet: {feedback[:80]}"))
            if done: return Done(job.last)
            job.feedback, job.phase = feedback, None
