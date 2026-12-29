"""Bounded guidance-only continuations for measured local Python projects."""

from __future__ import annotations

import ast
import re

from .local_executor import _json
from .local_handoff import digest, load_record
from .local_project import ProjectReply
from .local_specified import run_plan

MAX_REVIEWS = 3
POLICIES = ("guided", "neutral", "guided-then-neutral", "neutral-then-guided")


def _public_failures(last, key, inputs):
    failures = []
    for item in last["evidence"]:
        if (
            item["state"] not in ("PASS", "FAIL")
            or item["artifact_fingerprint"] != "git:" + last["commit"]
        ):
            return None
        if item["state"] == "FAIL":
            case = item["predicate_id"]
            if case != "@public/" + key and case not in inputs["cases"]:
                return None
            failures.append(case)
    if not failures:
        return None
    return failures


def packet(task, result, key, inputs):
    """Whitelist public context and a committed rejection. Never include check logs."""
    contract = task["contract"]
    if (
        contract["contract_id"] != key
        or result["disposition"] != "REJECTED"
        or not result["attempts"]
    ):
        return None
    last = result["attempts"][-1]
    source = last["route"].get("function")
    if not source or len(source) > 16000:
        return None
    failures = _public_failures(last, key, inputs)
    if not failures:
        return None
    helpers = [_signature(signature).name for signature in inputs["helpers"]]
    calls = {
        node.func.id
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    return {
        "objective": contract["objective"],
        "public_contract": contract["context"],
        "failed_cases": failures,
        "helpers": inputs["helpers"],
        **({"required": inputs["required"]} if inputs.get("required") else {}),
        "examples": inputs["examples"],
        "rejected_function": source,
        "uncalled": [name for name in helpers if name not in calls],
    }


def _signature(signature):
    return ast.parse(f"def {signature}:\n    pass").body[0]


def _selection(result, element):
    if isinstance(result, ast.BinOp) and isinstance(result.op, ast.BitOr):
        return _selection(result.left, element) or _selection(result.right, element)
    return result is not None and ast.dump(result) == ast.dump(element)


def _selection_hints(data, plan, target, operation):
    hints = []
    for signature in data["helpers"]:
        helper = _signature(signature)
        returns = helper.returns
        name = helper.name
        if (
            not isinstance(returns, ast.Subscript)
            or ast.unparse(returns.value) != "list"
        ):
            continue
        label = name + "(" + ast.unparse(helper.args) + ")"
        if not operation and _selection(target.returns, returns.slice) and re.search(
            r"\b(select|choose|pick)\b", " ".join(plan.steps), re.IGNORECASE
        ):
            hints.append(
                f"Each item of {label} already has the requested type {ast.unparse(returns.slice)}. "
                "For selection, try returning one element unchanged. Check singleton and empty cases before combining elements."
            )
    return hints


def _string_hints(data, target):
    hints = []
    if isinstance(target.returns, ast.Name) and target.returns.id == "str":
        examples = []
        for example in data["examples"]:
            literal = ast.literal_eval(example["expected"])
            if isinstance(literal, str) and len(literal) <= 100:
                examples.append(repr(literal))
        if examples:
            hints.append(
                "Return a string in every branch. Match the public outputs exactly, including "
                "empty-case text, separator counts and grouping: "
                + " and ".join(examples[:3])
                + "."
            )
    return hints


def _order_hints(data, contract, operation):
    hints = []
    nodes = list(ast.walk(ast.parse(data["rejected_function"])))
    if not operation and re.search(
        r"\b(in order|original order|input order|preserv\w* (?:the )?order)\b",
        contract,
        re.IGNORECASE,
    ) and any(
        isinstance(n, ast.Call)
        and (
            isinstance(n.func, ast.Name)
            and n.func.id == "sorted"
            or isinstance(n.func, ast.Attribute)
            and n.func.attr == "sort"
        )
        for n in nodes
    ):
        hints.append(
            "Check the sort in the rejected edit. Keep the required input order when filtering."
        )
    return hints


def guidance(data, note, plan):
    """Point to observable mismatches without inventing new requirements."""
    contract = data["public_contract"]
    target = _signature(note.signature)
    hints = []
    operation = getattr(plan, "operation", None)
    if operation:
        hints.append(operation.instructions())
        for name in data.get("required", []):
            hints.append(f"Call the existing {name} helper and use its result.")
        hints.extend(f"Check {e.given} => {e.expected}." for e in operation.boundaries)
    hints.extend(_selection_hints(data, plan, target, operation))
    if not operation and data["uncalled"]:
        hints.append(
            "No direct call to these available helpers was found. Reuse those required "
            "by the plan instead of duplicating them: "
            + ", ".join(data["uncalled"])
            + "."
        )
    hints.extend(_order_hints(data, contract, operation))
    hints.extend(_string_hints(data, target))
    if not hints:
        return None
    hints.extend([*plan.steps, plan.invariant])
    text = ""
    for hint in hints:
        candidate = (text + " " + hint).strip()
        if len(candidate) <= 1024:
            text = candidate
    return text or None


def _review(folder, summary, binding, styles=("guided",)):
    request = summary["escalation"]
    key = request["task"]
    if request["reason"] not in ("checks_failed", "repeated_edit", "malformed_retry"):
        return None
    target = folder / key
    result = load_record(target / "result.json")
    inputs = load_record(folder / "review-inputs.json")[key]
    data = packet(load_record(target / "task.json"), result, key, inputs)
    if not data:
        return None
    last = result["attempts"][-1]
    if (
        request["candidate"] != last["commit"]
        or request["failed_cases"] != data["failed_cases"]
    ):
        return None
    for style in styles:
        advice = (
            guidance(data, binding.clarifications[key], binding.design.tasks[key])
            if style == "guided"
            else "Retry this task using the approved specification and plan."
        )
        if advice:
            break
    else:
        return None
    record = {
        "request_id": request["request_id"],
        "commit": last["commit"],
        "input": data,
        "style": style,
        "guidance": advice,
    }
    _json(folder / "review.json", record)
    return ProjectReply(request_id=request["request_id"], guidance=advice)


def supervise(
    git, binding, out, *, limit, session_factory, policy="guided", **options
):
    """Each continuation keeps the original admission, budget per run and independent checks."""
    resume, reply = options.pop("resume", None), options.pop("reply", None)
    design = getattr(binding, "design", None)
    if not design or design.mode != "focused" or not design.worker:
        raise ValueError(
            "automatic review requires a focused project with a measured worker"
        )
    if type(limit) is not int or not 1 <= limit <= MAX_REVIEWS:
        raise ValueError("invalid automatic review limit")
    if policy not in POLICIES:
        raise ValueError("invalid automatic review policy")
    styles = policy.split("-then-")
    remaining = {}
    for index in range(limit + 1):
        folder = out / f"round-{index}"
        folder.mkdir()
        result = run_plan(
            git,
            binding,
            folder,
            session_factory=session_factory,
            resume=resume,
            reply=reply,
            record_review_inputs=True,
            **options,
        )
        summary = {**result, "review_round": index}
        _json(out / "plan-result.json", summary)
        request = result.get("escalation")
        if not request or index == limit:
            break
        key = request["task"]
        # Consume each style at most once per task, skipping guidance when no hint applies.
        # For independently gated projects, hand a persistent blocker back to
        # the supervising agent or human after one local continuation.
        if getattr(design, "task_checks", None) and key in remaining:
            break
        choices = remaining.setdefault(key, iter(styles))
        try:
            reply = _review(folder, result, binding, choices)
        except (
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
            SyntaxError,
        ) as exc:
            _json(folder / "review-error.json", {"error": str(exc)})
            break
        if not reply:
            break
        resume = folder
    return summary


def result_folder(out, summary):
    if "review_round" not in summary:
        return out
    index = summary["review_round"]
    if type(index) is not int or not 0 <= index <= MAX_REVIEWS:
        raise ValueError("invalid review round")
    folder = out / f"round-{index}"
    if digest(load_record(folder / "plan-result.json")) != digest(
        {k: v for k, v in summary.items() if k != "review_round"}
    ):
        raise ValueError("reviewed plan result changed")
    return folder
