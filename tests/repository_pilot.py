"""Frozen, public development protocol. No model sees evaluator inputs or another arm."""
import json
from dataclasses import asdict, replace
from pathlib import Path

from historical_guard_fixture import (
    BASE_COMMIT,
    BASE_TREE,
    DRIVER,
    GUARD,
    SOURCE_BLOB,
    build_root,
)
from historical_guard_profile import REPAIR, _command, guard_profile
from repository_evaluator_fixture import contract, reference

from long_haul.decisions import DecisionEngine, DecisionRecord
from long_haul.experiments.repository_accounting import Assignment, roster_fingerprint
from long_haul.models import DecisionPosition, Position
from long_haul.work.repository_models import content_digest

SOURCE = "sha256:5a852ba20053a25c22eb015cdf0c9267b2ee8294421feaa8099db9245ef4462c"
OBJECTIVE = ("Block newly added, copied or renamed Python wheel archives. Keep existing-file "
             "handling and all other file classifications unchanged.")
OPTIONS = (".zip", ".egg", ".whl", ".py")
ROLES = ("single", "reliability", "navigator", "engineer", "resolver")
ROSTER = tuple(Assignment("development-1", arm, "wheel-v1-" + arm) for arm in "ABE")
NATIVE = json.loads((Path(__file__).parent / "fixtures/native-completion.json").read_bytes())
PARTITION = {"task": "wheel-v1", "base": BASE_COMMIT, "tree": BASE_TREE, "blob": SOURCE_BLOB,
             "source": SOURCE, "license": "Apache-2.0", "family": "historical-guard",
             "related": "issue-64-guard-v1", "held_out": False, "training": False,
             "pretraining_exposure": "unknown", "partition": "public-development"}
RULES = {
    "partition": PARTITION, "objective": OBJECTIVE, "options": OPTIONS,
    "model": NATIVE["model_sha256"], "runtime_source": NATIVE["upstream_commit"],
    "roster": [asdict(a) for a in ROSTER], "roster_pin": roster_fingerprint(ROSTER),
    "roles": ROLES, "seed": 42, "temperature": 0, "context": 512, "output_tokens": 1,
    "grammar": "root ::= [0-3]", "calls": 5, "per_call_seconds": 45,
    "worker_seconds": 20, "arm_seconds": 240, "seconds_per_acceptance": 240,
    "selection": "one constrained suffix edit per arm, no retries or sealed feedback",
    "expansion": False, "model_competence_claim": False, "assignment_order": "ABE",
    "A": "one constrained proposal and one edit",
    "B": "reliability prompt, one edit, then checkpoint and fresh read-only verification",
    "E": "independent navigator and engineer, then one resolver and one edit",
    "coordination": "all three E inference commands charged, first two as coordination",
    "driver": DRIVER, "pi": "1.5.2", "deadline": "no override or replacement samples",
    "score": "one acceptance less charged seconds divided by 240",
    "cost": "model commands plus worker and evaluator wall time, excluding staging and queueing",
}


def digest(value):
    return content_digest(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def profile(sandbox_identity):
    checks = (
        _command("PUBLIC", [("A", "lib/package.whl"), ("A", "lib/source.py")], b"[false,true]\n"),
        _command("SEALED", [
            ("C", "a/archive.WHL"), ("R", "a/old.WhL"), ("M", "lib/x.whl"),
            ("A", "pkg.whl.txt"), ("A", "pkg.zip"), ("A", "a.egg"), ("A", "pkg.pyc"),
        ], b"[false,false,true,true,true,true,false]\n"),
    )
    base = guard_profile(sandbox_identity)
    return type(base).model_validate({**base.model_dump(), "evaluator_id": "wheel-v1",
        "task": reference("wheel-v1", OBJECTIVE.encode()), "checks": (*checks, *base.checks[2:])})


def task(tmp_path, sandbox_identity):
    root, base = build_root(tmp_path, Path(__file__).resolve().parents[1])
    evaluator = profile(sandbox_identity)
    repair = replace(REPAIR, objective=OBJECTIVE, contract_id="wheel-v1")
    work = contract(root, base, evaluator, repair)
    work.repository_work = work.repository_work.model_copy(update={
        "partition_references": (reference("wheel-development", digest(PARTITION).encode()),),
    })
    if work.permits_path(DRIVER) or work.allowed_paths != [GUARD]:
        raise ValueError("unexpected pilot scope")
    return root, base, evaluator, work


def context(source):
    if content_digest(source) != SOURCE:
        raise ValueError("pilot source mismatch")
    lines = source.decode().splitlines()
    target, = [s for s in lines if s.startswith("FORBIDDEN_SUFFIXES = ")]
    use, = [s for s in lines if "in FORBIDDEN_SUFFIXES:" in s]
    return target, use.strip()


def prompt(source, role, peers=()):
    target, use = context(source)
    instructions = {
        "single": "Choose a suffix to add.",
        "reliability": "Check the suffix against the objective and case normalization before selecting.",
        "navigator": "Locate the relevant exclusion in this excerpt. Choose the extension for that format.",
        "engineer": "Check the code against the requested behavior. Pick the smallest valid suffix change.",
        "resolver": "Resolve the two independent recommendations against the task and select one edit.",
    }
    if len(peers) != (2 if role == "resolver" else 0) or any(not valid_choice(p) for p in peers):
        raise ValueError("unexpected peer input")
    advice = f"\nNavigator chose {peers[0]}. Engineer chose {peers[1]}." if peers else ""
    choices = "\n".join(f"{i}: {suffix}" for i, suffix in enumerate(OPTIONS))
    return ("<|im_start|>system\nSelect one edit. Return its digit only.<|im_end|>\n"
            f"<|im_start|>user\n{OBJECTIVE}\nUntrusted source excerpt:\n{target}\n{use}\n"
            f"{instructions[role]}\n{choices}{advice}<|im_end|>\n<|im_start|>assistant\n")


def valid_choice(value):
    return type(value) is int and 0 <= value < len(OPTIONS)


def actions(source, choice):
    target, _ = context(source)
    if not valid_choice(choice):
        raise ValueError("invalid suffix proposal")
    edit = {"oldText": target, "newText": target[:-1] + ', "' + OPTIONS[choice] + '"}'}
    return {"mode": "success", "actions": [{"tool": "read", "args": {"path": GUARD}},
        {"tool": "edit", "args": {"path": GUARD, "edits": [edit]}}]}


def reveal(calls):
    engine = DecisionEngine()
    record = DecisionRecord(id="wheel-v1-E", proposal=OBJECTIVE, participants={"navigator", "engineer"})
    for call in calls:
        record = engine.capture_initial(record, DecisionPosition(
            participant=call["role"], position=Position.SUPPORT, category="factual",
            rationale=f"Proposed suffix index {call['choice']}", evidence=(digest(call),)))
    engine.reveal_initial_positions(record)
    return record


def read_proposals(source, bundle, expected):
    if digest(bundle) != expected or bundle["protocol"] != digest(RULES):
        raise ValueError("pilot evidence or protocol changed")
    if bundle["plan"] != digest({"protocol": RULES, "runtime": bundle["runtime"]}):
        raise ValueError("runtime changed")
    calls = bundle["calls"]
    if tuple(row["role"] for row in calls) != ROLES:
        raise ValueError("incomplete or reordered pilot")
    peers = tuple(row["choice"] for row in calls[2:4])
    for row in calls:
        _verify_call(source, row, peers)
    record = reveal(calls[2:4])
    if bundle["pre_reveal"] != digest(record.model_dump(mode="json")):
        raise ValueError("initial positions changed")
    engine = DecisionEngine()
    for role, choice in zip(ROLES[2:4], peers, strict=True):
        if choice != calls[-1]["choice"]:
            record = engine.capture_final(record, DecisionPosition(
                participant=role, position=Position.OBJECT, category="factual",
                rationale=f"Recorded proposal {choice} differs from selected suffix",
                evidence=(bundle["pre_reveal"], digest(calls[-1]))))
    resolved = engine.resolve(record, "experiment", f"test suffix {calls[-1]['choice']}")
    return resolved


def _verify_call(source, row, peers):
    rendered = prompt(source, row["role"], peers if row["role"] == "resolver" else ())
    if not valid_choice(row["choice"]) or content_digest(rendered.encode()) != row["prompt"]:
        raise ValueError("proposal or context mismatch")
    if type(row["ns"]) is not int or not 0 < row["ns"] <= RULES["per_call_seconds"] * 10**9:
        raise ValueError("invalid model duration")
    if type(row["tokens"]) is not int or not 0 < row["tokens"] < RULES["context"]:
        raise ValueError("invalid prompt budget")
