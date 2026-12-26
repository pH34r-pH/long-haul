"""Per-model request shaping: which tools, how much tool text and which instructions each local model receives.

The client (Pi inside T3) sends one tool catalog and one system prompt whatever model the user
picked. The gateway knows the model, so it narrows both to that model's profile before forwarding
the request:

* `tools_allow` keeps tools whose names match its globs; the glob order is the tools' priority.
* `tools_deny` removes tools even when they are allowed.
* `tool_description_chars` trims tool and parameter descriptions, at a sentence end when possible.
* `tool_budget_chars` caps the serialized size of the kept tools, dropping lower priorities first.
* `system_drop_blocks` removes `<name>…</name>` sections of the system prompt, such as T3's
  orchestration rules for tools the model no longer has.
* `system_drop_lines` removes single system prompt lines, such as a note that more tools may load.

A tool the gateway drops also leaves the system prompt's own `<tools>` list, so the prompt never
names a tool the model cannot call, and an output cap the client squeezed for removed content is
raised to the room actually left (`fit_output`). Kept tools stay in the client's order and the
rules are pure functions of the request, so a model's prompt is identical from request to request
and the server's prompt cache keeps working.
"""
from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from typing import Any

from .config import HarnessProfile

SYSTEM_ROLES = ("system", "developer")
_TOOL_BULLET = re.compile(r"[ \t]*[-*][ \t]+`?([^\s`:]+)`?[ \t]*:")


def tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        function = tool.get("function")
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            return function["name"]
        if isinstance(tool.get("name"), str):
            return tool["name"]
    return ""


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def trim_text(text: str, limit: int) -> str:
    """Shorten to `limit` characters, preferring a whole sentence to a cut word."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    if end >= limit // 4:
        return cut[:end + 1]
    return cut[:limit - 1].rstrip() + "…"


def _trim_descriptions(node: Any, limit: int) -> Any:
    if isinstance(node, list):
        return [_trim_descriptions(item, limit) for item in node]
    if not isinstance(node, dict):
        return node
    trimmed = {}
    for key, value in node.items():
        if key == "description" and isinstance(value, str):
            trimmed[key] = trim_text(value, limit)
        else:
            trimmed[key] = _trim_descriptions(value, limit)
    return trimmed


# -- tools ------------------------------------------------------------------------------------------
def _rank(name: str, profile: HarnessProfile) -> int | None:
    """Priority of a tool under the profile (lower is kept first), or None when it is dropped."""
    if any(fnmatchcase(name, pattern) for pattern in profile.tools_deny):
        return None
    if profile.tools_allow is None:
        return 0
    return next((index for index, pattern in enumerate(profile.tools_allow) if fnmatchcase(name, pattern)), None)


def _within_budget(candidates: list[tuple[int, int, Any]], budget: int | None) -> set[int]:
    """Indexes of the tools kept under the budget, filled in priority order."""
    kept, used = set(), 0
    for _rank_value, index, tool in sorted(candidates, key=lambda item: (item[0], item[1])):
        size = _size(tool)
        if budget is not None and used + size > budget:
            continue
        kept.add(index)
        used += size
    return kept


def _candidates(tools: list[Any], profile: HarnessProfile) -> list[tuple[int, int, Any]]:
    """(priority, client position, tool with trimmed text) for every tool the profile allows."""
    found = []
    for index, tool in enumerate(tools):
        rank = _rank(tool_name(tool), profile)
        if rank is None:
            continue
        if profile.tool_description_chars:
            tool = _trim_descriptions(tool, profile.tool_description_chars)
        found.append((rank, index, tool))
    return found


def _kept_choice(choice: Any, kept: list[Any]) -> Any:
    """The client's tool_choice when it still applies, else None (a forced tool may have been dropped)."""
    if choice is None or not kept:
        return None
    named = tool_name(choice) if isinstance(choice, dict) else ""
    return choice if not named or named in {tool_name(tool) for tool in kept} else None


def _shape_tools(payload: dict[str, Any], profile: HarnessProfile) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    """The request with the profile's tools, a report of the change, and the names of dropped tools."""
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return payload, {}, set()
    candidates = _candidates(tools, profile)
    kept_indexes = _within_budget(candidates, profile.tool_budget_chars)
    kept = [tool for _rank_value, index, tool in candidates if index in kept_indexes]
    shaped = {key: value for key, value in payload.items() if key not in ("tools", "tool_choice")}
    if kept:
        shaped["tools"] = kept
    choice = _kept_choice(payload.get("tool_choice"), kept)
    if choice is not None:
        shaped["tool_choice"] = choice
    dropped = [tool_name(tool) for index, tool in enumerate(tools) if index not in kept_indexes]
    report = {
        "tools_before": len(tools),
        "tools_after": len(kept),
        "tools_chars_before": _size(tools),
        "tools_chars_after": _size(kept) if kept else 0,
        "dropped": dropped[:200],
    }
    return shaped, report, set(dropped) - {""}


# -- system prompt ----------------------------------------------------------------------------------
def _section(name: str, trailing: bool = False) -> re.Pattern[str]:
    """A `<name>…</name>` section that opens a line; with `trailing`, also the blank lines after it."""
    tag = re.escape(name)
    tail = r"(?:[ \t]*\r?\n)*" if trailing else ""
    return re.compile(rf"^[ \t]*<{tag}(?:[ \t][^>\n]*)?>.*?</{tag}>[ \t]*{tail}", re.MULTILINE | re.DOTALL)


def _without_tool_lines(text: str, dropped: set[str]) -> str:
    """The text with the `- name: …` lines of dropped tools taken out of its `<tools>` lists."""
    def keep(match: re.Match[str]) -> str:
        lines = match.group(0).splitlines(keepends=True)
        return "".join(line for line in lines
                       if not ((bullet := _TOOL_BULLET.match(line)) and bullet.group(1) in dropped))
    return _section("tools").sub(keep, text)


def _shape_text(text: str, profile: HarnessProfile, dropped: set[str]) -> tuple[str, list[str]]:
    """The system text under the profile's rules, and the names of the sections it removed."""
    removed = []
    for name in profile.system_drop_blocks:
        text, count = _section(name, trailing=True).subn("", text)
        if count:
            removed.append(name)
    if dropped:
        text = _without_tool_lines(text, dropped)
    if profile.system_drop_lines:
        unwanted = {line.strip() for line in profile.system_drop_lines}
        text = "".join(line for line in text.splitlines(keepends=True) if line.strip() not in unwanted)
    return text, removed


def _shape_content(content: Any, profile: HarnessProfile, dropped: set[str]) -> tuple[Any, list[str]]:
    """A system message's content (a string or a list of parts) under the profile's rules."""
    if isinstance(content, str):
        return _shape_text(content, profile, dropped)
    if not isinstance(content, list):
        return content, []
    parts, removed = [], []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            text, names = _shape_text(part["text"], profile, dropped)
            part = {**part, "text": text}
            removed += names
        parts.append(part)
    return parts, removed


def _text_size(content: Any) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(part["text"]) for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return 0


def _shape_system(messages: Any, profile: HarnessProfile, dropped: set[str]) -> tuple[Any, dict[str, Any]]:
    """The messages with the profile's system prompt rules applied, and a report (empty when unchanged)."""
    if not isinstance(messages, list) or not (profile.system_drop_blocks or profile.system_drop_lines or dropped):
        return messages, {}
    shaped, removed, before, after = [], [], 0, 0
    for message in messages:
        if isinstance(message, dict) and message.get("role") in SYSTEM_ROLES:
            content, names = _shape_content(message.get("content"), profile, dropped)
            before, after = before + _text_size(message.get("content")), after + _text_size(content)
            removed += names
            message = {**message, "content": content}
        shaped.append(message)
    if after == before:
        return messages, {}
    return shaped, {"system_chars_before": before, "system_chars_after": after, "system_sections_dropped": removed}


# -- output budget ----------------------------------------------------------------------------------
OUTPUT_FIELDS = ("max_tokens", "max_completion_tokens")
CHARS_PER_TOKEN = 3  # deliberately low: English text and code run near 4 characters per token


def _removed_chars(report: dict[str, Any]) -> int:
    return sum(report.get(f"{kind}_chars_before", 0) - report.get(f"{kind}_chars_after", 0)
               for kind in ("tools", "system"))


def fit_output(payload: dict[str, Any], context: int, max_output: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """Raise an output cap that the client squeezed for prompt content the gateway has since removed.

    A client sizes `max_tokens` from the prompt it built. Pi subtracts its estimate of that prompt
    from the model's context and falls back to a single token when the estimate overflows, which
    T3's full catalog does in an 8K window. After shaping, the gateway estimates the forwarded
    prompt (over-counting tokens) and gives the reply the room left, up to the model's
    `max_output`, never less than the client asked for.
    """
    estimate = -(-_size([payload.get("messages"), payload.get("tools")]) // CHARS_PER_TOKEN)
    room = min(max_output, context - estimate - max(256, estimate // 10))
    shaped, report = payload, {}
    for field in OUTPUT_FIELDS:
        asked = payload.get(field)
        if isinstance(asked, int) and not isinstance(asked, bool) and asked < room:
            shaped = {**shaped, field: room}
            report = {"output_tokens_before": asked, "output_tokens_after": room}
    return shaped, report


def shape(payload: dict[str, Any], profile: HarnessProfile | None, *, context: int | None = None,
          max_output: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the request to forward and a report of what the profile changed.

    With the model's `context` and `max_output`, an output cap squeezed by removed content is refit.
    """
    if profile is None:
        return payload, {}
    shaped, report, dropped = _shape_tools(payload, profile)
    messages, system_report = _shape_system(payload.get("messages"), profile, dropped)
    if system_report:
        shaped = {**shaped, "messages": messages}
        report.update(system_report)
    if context and max_output and _removed_chars(report) > 0:
        shaped, output_report = fit_output(shaped, context, max_output)
        report.update(output_report)
    return (shaped, report) if report else (payload, {})
