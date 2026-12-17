"""Tests for the context agent: the text it is given (functions.context), its offline stand-in, and the agent as a process."""
import asyncio
import contextlib

import pytest
import skills
from a2a.types import TaskState

from bootagents.context import Context, ContextAgent
from functions import context, llm
from functions.core.agent import wait_for_card
from functions.core.llm_agent import LLMAgent
from functions.core.runnable import free_port
from functions.serve import send_task


# ---------------------------------------------------------------- the text it is given

def test_the_payload_has_the_goal_the_earlier_context_the_new_lines_and_the_event():
    text = context.payload("Compare A and B", "critic", "Goal: compare. Latest: sent.", ["[critic] started", "[critic] working"],
                           "the human answered: free")
    assert text == ("Goal: Compare A and B\nAgent: critic\nContext so far: Goal: compare. Latest: sent.\n"
                    "Since then:\n- [critic] started\n- [critic] working\nNow: the human answered: free")


def test_the_payload_without_earlier_context_or_new_lines_says_so():
    text = context.payload("x", "lead", None, [], "the task was sent to the lead agent")
    assert text == "Goal: x\nAgent: lead\nContext so far: (none yet)\nNow: the task was sent to the lead agent"
    assert "Since then" not in text


def test_the_payload_keeps_the_goal_and_the_event_on_one_line_and_short():
    text = context.payload("line one\nline two\n\n  line three", "lead", None, [], "a\nb")
    assert text.splitlines()[0] == "Goal: line one line two line three" and text.splitlines()[-1] == "Now: a b"
    long = context.payload("g" * 5000, "lead", "c" * 5000, ["l" * 900] * 40, "e" * 5000).splitlines()
    by_label = {line.split(":")[0]: len(line) for line in long if not line.startswith("- ")}
    assert by_label["Goal"] <= len("Goal: ") + context.MAX_FIELD and by_label["Now"] <= len("Now: ") + context.MAX_FIELD
    assert by_label["Context so far"] <= len("Context so far: ") + 2000
    lines = [line for line in long if line.startswith("- ")]
    assert len(lines) == context.MAX_LINES and all(len(line) <= 202 for line in lines)       # only the newest lines, each short


def test_the_offline_summary_is_the_goal_and_the_latest_event():
    text = context.payload("suggest which database to pick", "critic", "an earlier summary", ["x"], "the human answered: free")
    assert context.offline_summary(text) == "Goal: suggest which database to pick. Latest: the human answered: free"


def test_the_offline_summary_copes_with_text_in_another_shape():
    assert context.offline_summary("just some words") == "Goal: just some words. Latest: no news"


def test_the_brief_has_the_summary_and_the_exchanges_oldest_first():
    text = context.brief([("list five cities", "Oslo\nBergen"), ("which is biggest", "Oslo")], "Goal: cities. Latest: done")
    assert text == ("Summary so far: Goal: cities. Latest: done\n\nRecent exchanges, oldest first:\n\n"
                    "Human: list five cities\nResult: Oslo\nBergen\n\nHuman: which is biggest\nResult: Oslo")


def test_the_brief_is_empty_without_history_and_works_with_only_one_part():
    assert context.brief([], None) == ""
    assert context.brief([], "only a summary") == "Summary so far: only a summary"
    assert context.brief([("q", "a")], None) == "Recent exchanges, oldest first:\n\nHuman: q\nResult: a"


def test_the_brief_keeps_line_breaks_so_a_list_or_csv_survives_and_cuts_long_results():
    csv = "city,country\n" + "\n".join(f"c{i},NO" for i in range(20))
    assert context.brief([("csv", csv)], None).endswith(csv)
    cut = context.brief([("t" * 2000, "r" * 9000)], None)
    assert "t" * context.MAX_TASK not in cut.replace("t" * (context.MAX_TASK - 1) + "…", "") and cut.count("…") == 2
    assert len(cut) < 100 + context.MAX_TASK + context.MAX_RESULT


def test_a_brief_that_is_too_long_drops_the_oldest_exchanges_first_but_keeps_the_newest():
    pairs = [(f"task {i}", f"{i}" * 2500) for i in range(5)]
    text = context.brief(pairs, "summary")
    assert len(text) <= context.MAX_BRIEF + 200 and "task 4" in text and "task 0" not in text and text.startswith("Summary so far: summary")
    assert context.brief([("only", "x" * 9000)], None).count("Human: only") == 1        # one exchange is never dropped


# ---------------------------------------------------------------- the agent

def test_the_context_skill_is_a_standing_llm_role_that_loop_agents_do_not_start():
    s = skills.get("context")
    assert (s.name, s.kind, s.spawnable, s.runnable) == ("context", "llm", False, "bootagents.context:Context")
    assert "context" not in skills.spawnable_names()
    assert Context.default_role == context.CONTEXT == "context" and Context.default_port == 9500


def test_the_context_agent_is_not_offered_the_ask_tool_but_other_llm_agents_are():
    from functions.guards import NONE
    class T: skillset = None; parent_id = None                                                           # no skillset: nothing is filtered
    class J: asks = 0; task = T(); guards = NONE; asked_by_sub = False                 # what tool_specs reads of a job
    assert ContextAgent("context", 1).tool_specs(J()) == []
    assert [t["name"] for t in LLMAgent("critic", 1).tool_specs(J())] == [llm.ASK, "attach_file"]
    assert ContextAgent.can_ask is False and LLMAgent.can_ask is True


def test_the_agent_class_the_runnable_builds_is_the_context_agent():
    assert Context.agent_class("llm") is ContextAgent and Context.agent_class("plain") is ContextAgent


@contextlib.contextmanager
def context_agent(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_CORE_API_KEY", raising=False)
    monkeypatch.setenv("A2A_REGISTRY", str(tmp_path / "registry"))
    port = free_port()
    proc = Context.popen("context", port)
    try:
        asyncio.run(wait_for_card(port, proc))
        yield port
    finally:
        proc.terminate(); proc.wait(timeout=10)


def test_a_context_agent_process_writes_the_offline_summary_and_never_asks(tmp_path, monkeypatch):
    with context_agent(tmp_path, monkeypatch) as port:
        # the words pick/suggest make the offline stand-in of any other LLM agent ask a question; this one must not
        text = context.payload("suggest which database to pick", "critic", None, ["[critic] needs input"],
                               "the agent asked the human: Any constraints?")
        asked = []
        async def ask(question): asked.append(question); return "no preference"
        r = asyncio.run(send_task(f"http://127.0.0.1:{port}", text, ask=ask))
    assert r["state"] == TaskState.TASK_STATE_COMPLETED and asked == []
    assert "".join(r["artifacts"]) == ("Goal: suggest which database to pick. Latest: the agent asked the human: Any constraints?")


def test_live_the_context_agents_prompt_does_not_tell_it_to_call_ask_user():
    assert "ask_user" in llm.system_prompt("critic", False)
    assert "ask_user" not in llm.system_prompt("context", False, can_ask=False)
