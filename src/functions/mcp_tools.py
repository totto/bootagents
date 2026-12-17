"""The tools a role has from the MCP servers it attaches (`mcp.<server>: tool, tool` in its skill file).

The role says which, the saved definition (functions.mcp_definitions) says what they are: the model is shown the pinned
description and schema, only tools a human marked `read` or `write` are offered, and the call is made here, in the agent's own
process (functions.mcp_client). A call of a `write` tool is shown to the human (`question`) and made only when they say yes
(LLMAgent.approval). A tool is named `<server>__<tool>`, so a skillset's tools lists and a skillset role's `tools` work on it
like on any other."""
import base64, binascii, json, mimetypes

from functions import connectors, env, mcp_client, mcp_definitions, results, vault
from functions.tools import Tool

MAX_ATTACHED = 100                      # tools one role may name of one server
MAX_SHOWN = 8_000                       # characters of arguments a human is asked to approve; more is refused, not shortened


def parse(lines: dict) -> tuple:
    """The `mcp.<server>` lines of a skill file ({server: "tool, tool"}) as ((server, (tool, ...)), ...). ValueError says what
    is wrong. Whether the server is saved is not asked here: that can change after the file was written."""
    out = []
    for server, text in sorted(lines.items()):
        if len(server) > mcp_definitions.MAX_NAME or not mcp_definitions.NAME.fullmatch(server):
            raise ValueError(f"mcp.{server[:40]}: a server's name is small letters and digits, with single underscores between them")
        chosen = tuple(dict.fromkeys(t.strip() for t in str(text).split(",") if t.strip()))
        if not chosen or len(chosen) > MAX_ATTACHED:
            raise ValueError(f"mcp.{server}: name the tools the role may call (at most {MAX_ATTACHED})")
        for tool in chosen:
            if not mcp_definitions.OFFERED.fullmatch(tool) or len(f"{server}__{tool}") > mcp_definitions.MAX_OFFERED:
                raise ValueError(f"mcp.{server}: {tool[:40]!r} cannot be a tool name: {server}__<tool> is at most "
                                 f"{mcp_definitions.MAX_OFFERED} letters, digits, _ or -")
        out.append((server, chosen))
    return tuple(out)


def names(attached) -> tuple[str, ...]:
    """The names the model and a skillset know the tools by."""
    return tuple(f"{server}__{tool}" for server, chosen in attached for tool in chosen)


def kept(skill) -> tuple:
    """What the role attaches, without the tools a skillset's role does not keep."""
    keep = skill.keep_tools
    out = ((server, tuple(t for t in chosen if keep is None or f"{server}__{t}" in keep)) for server, chosen in skill.mcp)
    return tuple((server, chosen) for server, chosen in out if chosen)


def _load(server: str):
    """(the definition, "") or (None, why it cannot be used)."""
    try:
        return mcp_definitions.load(server), ""
    except (ValueError, OSError) as e:
        return None, str(e)


def keys(attached) -> set[str]:
    """The names in .env of the keys of these servers (never values). A server without a key, or not saved, has none."""
    found = (_load(server)[0] for server, _ in attached)
    return {d["auth_key"][1:] for d in found if d and d["auth_key"]}


def problems(skill) -> list[str]:
    """Why the role cannot use what it attaches ([] if it can). The keys are checked with the other credentials."""
    out = []
    for server, chosen in kept(skill):
        definition, why = _load(server)
        if not definition:
            out.append(f"the MCP server {server} cannot be used: {why} (save it on the MCP page)")
            continue
        if definition["mode"] != "client":
            out.append(f"the MCP server {server} is saved in {definition['mode']} mode, which is not built yet: save it in client mode")
        url = definition["url"]
        if url.startswith("@") and not env.value(url[1:]):
            out.append(f"the MCP server {server}: {url[1:]} is not in .env")
        for tool in chosen:
            have = definition["tools"].get(tool)
            if have is None:
                out.append(f"the MCP server {server} has no tool {tool}, as saved")
            elif have["access"] not in ("read", "write"):
                out.append(f"{server}__{tool} is not marked as offered: mark it read or write on the MCP page")
    return out


def model_schema(schema: dict) -> dict:
    """The saved input schema as a model API takes it: an object, without a choice at the top. The server checks the arguments
    against its own schema, so what is dropped here is not lost."""
    out = {k: v for k, v in schema.items() if k not in ("$schema", "oneOf", "anyOf", "allOf")}
    out["type"] = "object"
    if not isinstance(out.get("properties"), dict):
        out["properties"] = {}
        out["additionalProperties"] = True                  # nothing to check the names against
    return out


def make_tools(skill) -> dict[str, Tool]:
    """The role's MCP tools by name. A tool the definition no longer offers is left out."""
    out = {}
    for server, chosen in kept(skill):
        definition = _load(server)[0]
        if not definition or definition["mode"] != "client":
            continue
        for tool in chosen:
            saved = definition["tools"].get(tool)
            if saved and saved["access"] in ("read", "write"):
                made = _tool(definition, tool, saved)
                out[made.name] = made
    return out


def _tool(definition: dict, tool: str, saved: dict) -> Tool:
    server, key_name = definition["name"], definition["auth_key"][1:]        # "" for a server without a key

    def call(**arguments):
        url, _, header = mcp_client.settings(definition["url"], "", definition["auth_header"])
        key = vault.get(key_name).strip() if key_name else ""
        if not (key.isascii() and key.isprintable()):
            raise mcp_client.McpError(f"the value of {key_name} holds characters a header cannot carry")
        got = mcp_client.call(url, key, header, tool, arguments, saved["input_schema"])
        return _text(server, tool, got)

    description = saved["description"] or saved["title"] or tool
    writes = saved["access"] == "write"
    note = " It changes data: the human is asked to approve each call before it is made." if writes else ""
    return Tool(f"{server}__{tool}", f"From the outside server {server}.{note} {description}", model_schema(saved["input_schema"]),
                call, (key_name,) if key_name else (), approval=writes, writes=writes, network=True)


def question(name: str, arguments: dict) -> str:
    """What the human is asked before a call that changes data: the server, the tool and every argument as it will be sent,
    with characters that cannot be seen written as codes. ValueError when that cannot be shown whole."""
    server, _, tool = name.partition("__")
    shown = json.dumps(arguments, ensure_ascii=False, indent=2)
    if vault.scrub(shown) != shown:
        raise ValueError(f"{name} was not called: its arguments hold the value of a credential")
    shown = "".join(c if c == "\n" or c.isprintable() else json.dumps(c)[1:-1] for c in shown)
    if len(shown) > MAX_SHOWN:
        raise ValueError(f"{name} was not called: its arguments are {len(shown):,} characters and at most {MAX_SHOWN:,} can be "
                         "shown for approval, so send less in one call")
    return (f"Approve this call? It can change data on the MCP server {server}.\n\ntool: {tool}\narguments:\n{shown}\n\n"
            "Answer yes to make exactly this call. Any other answer stops it and is passed on to the agent.")


def _attach(tool: str, number: int, data, media_type) -> str:
    try:
        raw = base64.b64decode(str(data or ""), validate=True)
    except (binascii.Error, ValueError):
        return "[a file of the answer could not be read]"
    media_type = str(media_type or "application/octet-stream")
    name = f"{tool}_{number}{mimetypes.guess_extension(media_type.split(';')[0].strip()) or '.bin'}"
    info = results.attach(name, raw, media_type)
    return f"[attached: {info}]"


def _text(server: str, tool: str, got: dict) -> str:
    """The answer of a call as text for the model: texts whole, files attached, links shown and never fetched. A tool error is
    raised, so the model is told it as an error."""
    parts, said = [], False
    for number, block in enumerate(got["content"], 1):
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
            said = True
        elif kind in ("image", "audio"):
            parts.append(_attach(tool, number, block.get("data"), block.get("mimeType")))
        elif kind == "resource_link":
            parts.append(f"[link, not fetched: {block.get('uri', '')} {block.get('name', '')}]")
        elif kind == "resource" and isinstance(block.get("resource"), dict):
            inner = block["resource"]
            if isinstance(inner.get("text"), str):
                parts.append(f"[{inner.get('uri', '')}]\n{inner['text']}")
                said = True
            else:
                parts.append(_attach(tool, number, inner.get("blob"), inner.get("mimeType")))
        else:
            parts.append(f"[a part of the answer of type {str(kind)[:40]!r} was left out]")
    if not said and got["structured"] is not None:
        parts.append(json.dumps(got["structured"], ensure_ascii=False))
    body = "\n\n".join(parts) or "(the server answered with nothing)"
    if got["is_error"]:
        raise mcp_client.McpError(f"{server} says the call failed. {connectors.UNTRUSTED}\n{body}")
    return f"From the MCP server {server}. {connectors.UNTRUSTED}\n\n{body}"
