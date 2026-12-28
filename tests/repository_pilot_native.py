"""Operator-side constrained CPU proposal adapter for the public development fixture."""
import json
import os
import re
from time import monotonic_ns

from repository_pilot import (
    ROLES,
    RULES,
    content_digest,
    digest,
    prompt,
    read_proposals,
    reveal,
)


def command(rendered):
    return ["/pilot/completion", "-m", "/pilot/model.gguf", "-p", rendered,
            "-n", str(RULES["output_tokens"]), "--temp", str(RULES["temperature"]),
            "--seed", str(RULES["seed"]), "--ctx-size", str(RULES["context"]),
            "--threads", "1", "--threads-batch", "1", "-ngl", "0",
            "--grammar", RULES["grammar"], "--no-warmup", "--no-conversation",
            "--no-display-prompt", "--no-escape", "--no-context-shift", "--fit", "off"]


def record(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(value, sort_keys=True, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _invoke(role, rendered, invoke):
    started = monotonic_ns()
    out, err = invoke(command(rendered))
    elapsed = monotonic_ns() - started
    match = re.fullmatch(rb"\s*([0-3])\s*", out)
    tokens = re.findall(rb"prompt eval time[^\n]*?/\s*(\d+)\s+tokens?", err)
    if not match or len(tokens) != 1 or not 0 < int(tokens[0]) < RULES["context"]:
        raise ValueError("unverified completion or prompt usage")
    return {"role": role, "prompt": content_digest(rendered.encode()), "choice": int(match[1]),
            "ns": elapsed, "tokens": int(tokens[0]), "stdout": content_digest(out),
            "stderr": content_digest(err)}


def collect(root, source, runtime, invoke):
    """Single-use journal. Every call, including an interrupted one, consumes its slot."""
    root.mkdir(exist_ok=False)
    plan = {"protocol": RULES, "runtime": runtime}
    record(root / "plan.json", plan)
    calls = []
    peers = ()
    for role in ROLES:
        if role == "resolver":
            positions = reveal(calls[2:4]).model_dump(mode="json")
            record(root / "positions.json", positions)
            peers = tuple(c["choice"] for c in calls[2:4])
        rendered = prompt(source, role, peers)
        record(root / (role + ".requested.json"), {"role": role, "prompt": content_digest(rendered.encode())})
        started = monotonic_ns()
        try:
            row = _invoke(role, rendered, invoke)
        except Exception as error:
            record(root / (role + ".failed.json"), {"role": role, "error": type(error).__name__,
                                                    "elapsed_ns": monotonic_ns() - started})
            raise
        record(root / (role + ".json"), row)
        calls.append(row)
    bundle = {"protocol": digest(RULES), "runtime": runtime, "plan": digest(plan),
              "calls": calls, "pre_reveal": digest(positions)}
    read_proposals(source, bundle, digest(bundle))
    record(root / "returns.json", bundle)
    return digest(bundle)
