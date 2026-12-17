"""Keeping an agent's conversation with the model short. Every step of a tool loop sends the whole history again, so a long tool
result (a web page, a table) is paid for on every later step. `shrink` replaces the long results the model has already used with a
short stub (the start of the result and how much was dropped), and keeps the newest ones in full.

Shrinking changes text the prompt cache has already stored, and everything after the change is then written again (a quarter more
than a normal read of it), so shrinking at every step would defeat the cache: the first live run showed it. It is therefore done
rarely, in one go, only when `MIN_GAIN` characters would be dropped (a history that has grown very long); until then the cache pays
a tenth for the old results. A stub stays a stub. Results of `spawn_subagents`
(the sub-agents' answers, which the lead is there to merge) and the answers to questions (`ask_user`, `ask_caller`) are never
shrunk, and neither is an error."""
KEEP_RESULTS = 3            # the newest messages of tool results that stay whole
MIN_GAIN = 40_000           # characters: shrink only when that much would go (about 10,000 tokens); see below
TRIM_OVER = 1200            # characters: a result up to this long is never shrunk
HEAD = 500                  # characters of a shrunk result that stay (a web result starts with its url and title)
EXEMPT = ("spawn_subagents", "answer_subagent", "ask_user", "ask_caller")


def stub(text: str) -> str:
    """The short form of a long tool result."""
    return (f"{text[:HEAD]}\n[... {len(text) - HEAD:,} more characters of this result were dropped from the conversation to save "
            "tokens; call the tool again if you need them]")


def shrink(messages: list[dict], keep: int = KEEP_RESULTS, min_gain: int = MIN_GAIN) -> int:
    """Shrink, in place, the long tool results of every message of results except the newest `keep`, when at least `min_gain`
    characters would go. Returns how many characters were dropped (0 when nothing was changed)."""
    names = {b["id"]: b["name"] for m in messages if m["role"] == "assistant" and isinstance(m["content"], list)
             for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"}
    holders = [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)
               and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])]
    due = []
    for m in holders[:-keep] if keep else holders:
        for b in m["content"]:
            text = b.get("content")
            if (b.get("type") != "tool_result" or b.get("is_error") or not isinstance(text, str) or len(text) <= TRIM_OVER
                    or names.get(b.get("tool_use_id")) in EXEMPT or "more characters of this result were dropped" in text[-200:]):
                continue
            due.append(b)
    if sum(len(b["content"]) - HEAD for b in due) < max(min_gain, 1): return 0
    dropped = 0
    for b in due:
        before = len(b["content"])
        b["content"] = stub(b["content"])
        dropped += before - len(b["content"])
    return dropped
