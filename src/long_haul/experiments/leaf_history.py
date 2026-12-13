"""Import retained Phase E and Anchorage receipts as ``coding-leaf-v1`` observations.

Every event is a blueprint ``attempt_summary`` (or, for the E2.1 offline replay, a ``replay_observation``) in one
hash-chained :class:`EventStore`. The importer is strict and deterministic:

* Source bytes are read once, digested with SHA-256 and parsed from those same bytes. Each event records the digests of
  every receipt it was derived from. A missing receipt, malformed cell or unknown identity raises; nothing is guessed.
* Event ids are derived from the observation identity, and timestamps come from the receipts, so a rebuild from the same
  sources yields the same payloads.
* Failure tags come only from explicit ledger outcomes and sealed-grader diagnostics through the versioned
  ``GRADER_TAG_MAP``. Anything the map does not recognise stays ``unknown``.
* Replay observations (``kind="replay_observation"``) never count as assignments. Exclusion is structural: the model
  refuses ``counts_as_assignment=True`` for a replay, and the store validator refuses a replay of an unknown run.
* Usage is stored once per run on its terminal attempt (``scope="run_total"``). Earlier passes carry nulls because the
  ledgers cannot attribute usage to a pass.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from typing_extensions import Annotated

from ..events.store import Event, EventStore
from ..models import canonical_json

SOURCE = "coding-leaf-v1"
SIGNAL_VERSION = 1
IMPORTER_ACTOR = "leaf-history-importer/v1"
CLASSIFIER_VERSION = "historical-grader-map-v1"

FAILURE_TAGS = ("boundary", "ordering", "syntax", "timeout", "hallucinated-symbol", "scope", "delivery", "stall",
                "resource", "infrastructure", "unknown")
Tag = Literal["boundary", "ordering", "syntax", "timeout", "hallucinated-symbol", "scope", "delivery", "stall",
              "resource", "infrastructure", "unknown"]
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:-]+$")]
Status = Literal["PASS", "FAIL", "UNKNOWN", "SKIPPED", "NOT_RUN"]
NonNegative = Annotated[int, Field(ge=0)]

# Sealed-grader diagnostics that name a failure class explicitly. Keys are grader check ids or sealed test ids; anything
# not listed here (or recognised as a Python exception name below) is left ``unknown``.
GRADER_TAG_MAP: dict[str, Tag] = {
    "test_max_length": "boundary",                   # exact-fit separator at the length limit
    "test_punctuation_runs_and_edges": "boundary",   # leading/trailing separator edges
}
_EXCEPTION_TAGS: dict[str, Tag] = {
    "SyntaxError": "syntax", "IndentationError": "syntax", "TabError": "syntax",
    "NameError": "hallucinated-symbol", "AttributeError": "hallucinated-symbol", "ImportError": "hallucinated-symbol",
    "ModuleNotFoundError": "hallucinated-symbol", "UnboundLocalError": "hallucinated-symbol",
}
_EXCEPTION = re.compile(r"\b([A-Za-z_]\w*(?:Error|Exception))\b")
_FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (\w+)", re.MULTILINE)
_TOOK = re.compile(r"items took [0-9.]+ s")


# --------------------------------------------------------------------------------------------------- payload schema
_STRICT = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class Task(BaseModel):
    model_config = _STRICT
    family: Identifier
    files: NonNegative
    context_mode: Literal["direct", "deterministic", "rlm", "unknown"]
    core_tokens: NonNegative | None
    evidence_tokens: NonNegative | None


class Execution(BaseModel):
    """Exact identities. A receipt that does not record one leaves it ``None``; the cohort label is then ``unknown``."""

    model_config = _STRICT
    model_digest: Digest | None
    runtime_digest: Digest | None
    profile: Identifier
    vessel_snapshot: Digest | None
    protocol_digest: Digest | None


class Verification(BaseModel):
    model_config = _STRICT
    pass_: Literal[1, 2] = Field(alias="pass")
    public: Status
    independent: Status
    failure_tags: list[Tag]
    stop_mode: Literal["off", "shadow", "enabled"]
    triggered: bool
    post_trigger_requests: NonNegative | None
    post_trigger_wall_ms: NonNegative | None = None
    post_trigger_generation_tokens: NonNegative | None = None
    duplicate_green_checks: NonNegative | None = None
    escalated: bool

    @model_validator(mode="after")
    def _tags(self) -> Verification:
        if self.failure_tags != sorted(set(self.failure_tags)):
            raise ValueError("failure_tags must be sorted and unique")
        if self.stop_mode == "off" and self.triggered:
            raise ValueError("a stop rule that is off cannot trigger")
        return self


class Usage(BaseModel):
    """``scope`` says what the numbers cover: one ``attempt``, the ``run_total`` (on the terminal attempt) or nothing."""

    model_config = _STRICT
    scope: Literal["attempt", "run_total", "unattributed"]
    wall_ms: NonNegative | None
    evaluated_prompt_tokens: NonNegative | None
    cached_prompt_tokens: NonNegative | None
    generation_tokens: NonNegative | None
    peak_vram_mib_by_device: list[NonNegative] = Field(default_factory=list)
    incremental_energy_wh: float | None = None
    min_free_vram_mib: NonNegative | None = None
    min_free_ram_mib: NonNegative | None = None
    allocation_failure: bool | None = None
    context_exhausted: bool | None = None
    usage_complete: bool | None = None


class Counterfactual(BaseModel):
    """Savings against a versioned matched frontier baseline. Negative values are kept; no baseline means ``None``."""

    model_config = _STRICT
    baseline_digest: Digest | None = None
    frontier_tokens_saved: int | None = None
    frontier_usd_saved: float | None = None

    @model_validator(mode="after")
    def _baseline(self) -> Counterfactual:
        if self.baseline_digest is None and (self.frontier_tokens_saved is not None or self.frontier_usd_saved is not None):
            raise ValueError("savings without a versioned baseline are not evidence")
        return self


class SourceRef(BaseModel):
    model_config = _STRICT
    role: Identifier
    name: str = Field(min_length=1)
    sha256: Digest


Scalar = str | int | float | bool | None


class Historical(BaseModel):
    """Where an imported observation came from and whether it may count as an independent assignment."""

    model_config = _STRICT
    importer: Literal["leaf-history-importer/v1"] = IMPORTER_ACTOR  # type: ignore[assignment]
    classifier: Literal["historical-grader-map-v1"] = CLASSIFIER_VERSION  # type: ignore[assignment]
    stage: Literal["E1", "E2", "E2.1", "E2.1-replay", "anchorage-qwen4-matrix"]
    arm: Identifier
    fixture: Identifier
    model_id: Identifier
    outcome: str
    terminal: bool
    counts_as_assignment: bool
    replay_of_run_id: Identifier | None = None
    sources: list[SourceRef]
    detail: dict[str, Scalar] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _replay(self) -> Historical:
        if (self.stage == "E2.1-replay") != (not self.counts_as_assignment):
            raise ValueError("only E2.1 replay observations are excluded from assignments")
        if (self.replay_of_run_id is not None) != (self.stage == "E2.1-replay"):
            raise ValueError("replay_of_run_id identifies exactly the replay observations")
        names = [(ref.role, ref.name) for ref in self.sources]
        if not self.sources or names != sorted(set(names)):
            raise ValueError("sources must be a nonempty, sorted, unique list")
        return self


class Observation(BaseModel):
    """Blueprint ``attempt_summary`` payload, extended with ``historical`` and run-level usage scope."""

    model_config = _STRICT
    signal_version: Literal[1] = SIGNAL_VERSION  # type: ignore[assignment]
    kind: Literal["attempt_summary", "replay_observation"]
    run_id: Identifier
    attempt_id: Identifier
    contract_fingerprint: Digest
    candidate_fingerprint: Digest | None
    task: Task
    execution: Execution
    verification: Verification
    usage: Usage
    counterfactual: Counterfactual = Field(default_factory=Counterfactual)
    evidence_digest: Digest
    historical: Historical

    @model_validator(mode="after")
    def _identity(self) -> Observation:
        if self.attempt_id != f"{self.run_id}-{self.verification.pass_}":
            raise ValueError("attempt_id must be <run_id>-<pass>")
        if (self.kind == "replay_observation") != (self.historical.stage == "E2.1-replay"):
            raise ValueError("kind and historical stage disagree about replay")
        return self

    @property
    def is_assignment(self) -> bool:
        return self.kind == "attempt_summary" and self.historical.counts_as_assignment

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


def parse_observation(payload: dict[str, Any]) -> Observation:
    return Observation.model_validate(payload)


# --------------------------------------------------------------------------------------------------- source reading
def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical_digest(value: Any) -> str:
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def _digest(raw: Any, what: str) -> str:
    if isinstance(raw, str):
        text = raw.strip().lower().removeprefix("sha256:")
        if re.fullmatch(r"[0-9a-f]{64}", text):
            return "sha256:" + text
    raise ValueError(f"{what}: expected a SHA-256 digest, got {raw!r}")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key in historical receipt")
    return fields


@dataclass
class _Source:
    """One receipt: its parsed content plus the digest of the exact bytes it was parsed from."""

    path: Path
    data: bytes
    ref: SourceRef

    @classmethod
    def read(cls, path: Path, role: str, base: Path) -> _Source:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"missing or irregular historical receipt: {path}")
        data = path.read_bytes()
        name = path.relative_to(base).as_posix()
        return cls(path, data, SourceRef(role=role, name=name, sha256=sha256_bytes(data)))

    def json(self) -> Any:
        return json.loads(self.data.decode("utf-8"), object_pairs_hook=_unique)

    def rows(self) -> list[dict[str, str]]:
        return list(csv.DictReader(io.StringIO(self.data.decode("utf-8"), newline="")))


def _flag(cell: str | None) -> bool | None:
    text = (cell or "").strip()
    if not text:
        return None
    if text in {"True", "1"}:
        return True
    if text in {"False", "0"}:
        return False
    raise ValueError(f"unexpected boolean cell {cell!r}")


def _flags(cell: str) -> list[bool]:
    parsed = json.loads(cell.strip().replace("True", "true").replace("False", "false"))
    if not isinstance(parsed, list) or not all(isinstance(item, bool) for item in parsed):
        raise ValueError(f"expected a boolean list, got {cell!r}")
    return parsed


def _int(cell: str | None) -> int | None:
    text = (cell or "").strip()
    return int(text) if text else None


def _ms(seconds: str | float | None) -> int | None:
    if seconds is None or str(seconds).strip() == "":
        return None
    return round(float(seconds) * 1000)


def _when(raw: str) -> datetime:
    return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).astimezone(UTC)


def _status(value: bool | None) -> Status:
    return "UNKNOWN" if value is None else ("PASS" if value else "FAIL")


# ------------------------------------------------------------------------------------------------ failure taxonomy
def classify_checks(checks: list[dict[str, Any]]) -> set[Tag]:
    """Tags for the failed checks of one sealed-grader receipt, from explicit diagnostics only."""
    tags: set[Tag] = set()
    for check in checks:
        if check.get("passed", True):
            continue
        name, detail = str(check.get("check", "")), str(check.get("detail", ""))
        if name == "kit_cli" and "printed" in detail and "expected" in detail:
            tags.add("boundary")                        # literal output differs from the exact expectation
        elif name == "kit_speed" and ("timed out" in detail or _TOOK.search(detail)):
            tags.add("timeout")
        elif name == "implementation" and "unchanged" in detail:
            tags.add("delivery")
        for test in _FAILED_TEST.findall(detail):
            if test in GRADER_TAG_MAP:
                tags.add(GRADER_TAG_MAP[test])
        for test, tag in GRADER_TAG_MAP.items():
            if re.search(rf"\b{re.escape(test)}\b", detail):
                tags.add(tag)
        for exception in _EXCEPTION.findall(detail):
            if exception in _EXCEPTION_TAGS:
                tags.add(_EXCEPTION_TAGS[exception])
    return tags


def failure_tags(public: Status, independent: Status, *, checks: list[dict[str, Any]] | None = None,
                 outcome: str = "settled", terminal: bool = True, extra: set[Tag] | None = None) -> list[Tag]:
    """Sorted tags for one attempt; empty only when everything that ran passed and the run settled."""
    tags = set(extra or ())
    if terminal and outcome == "stalled":
        tags.add("stall")
    if terminal and outcome == "capped":
        tags.add("timeout")
    tags |= classify_checks(checks or [])
    failed = "FAIL" in (public, independent) or independent in {"NOT_RUN", "UNKNOWN"} and terminal
    if failed and not tags:
        tags.add("unknown")
    return sorted(tags)  # type: ignore[return-value]


# ------------------------------------------------------------------------------------------------------- building
def _event_id(kind: str, run_id: str, attempt_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"https://long-haul.local/coding-leaf-v1/{kind}/{run_id}/{attempt_id}"))


def _event(obs: Observation, when: datetime) -> Event:
    return Event(id=_event_id(obs.kind, obs.run_id, obs.attempt_id), timestamp=when, event_type="observation",
                 actor=IMPORTER_ACTOR, source=SOURCE, payload=obs.to_payload())


def _contract(trial: dict[str, Any]) -> str:
    """The task contract: statement, starting tree and sealed grader kit, as recorded for the trial."""
    return canonical_digest({"initial": _digest(trial["initial"], "initial"), "kit": _digest(trial["kit"], "kit"),
                             "prompt": _digest(trial["prompt_sha"], "prompt_sha")})


def _builds(source: _Source) -> dict[str, dict[str, str]]:
    return {model_id: {"model": _digest(spec["model"]["sha256"], model_id),
                       "runtime": _digest(spec["server"]["sha256"], model_id), "profile": spec["profile"]}
            for model_id, spec in source.json().items()}


@dataclass
class _Context:
    """Receipts shared by every trial of one stage."""

    stage: str
    root: Path
    builds: dict[str, dict[str, str]]
    builds_ref: SourceRef
    ledger_ref: SourceRef
    events: list[tuple[datetime, Event]] = field(default_factory=list)

    def execution(self, model_id: str, protocol: str | None) -> Execution:
        build = self.builds[model_id]
        return Execution(model_digest=build["model"], runtime_digest=build["runtime"], profile=build["profile"],
                         vessel_snapshot=None, protocol_digest=None if protocol is None else _digest(protocol, "protocol"))

    def add(self, obs: Observation, when: datetime) -> None:
        self.events.append((when, _event(obs, when)))


def _origin(ctx: _Context, *, stage: str, arm: str, fixture: str, model_id: str, outcome: str, terminal: bool,
            sources: list[SourceRef], detail: dict[str, Scalar], replay_of: str | None = None) -> Historical:
    refs = sorted({(ref.role, ref.name): ref for ref in [ctx.ledger_ref, ctx.builds_ref, *sources]}.values(),
                  key=lambda ref: (ref.role, ref.name))
    return Historical(stage=stage, arm=arm, fixture=fixture, model_id=model_id, outcome=outcome, terminal=terminal,  # type: ignore[arg-type]
                      counts_as_assignment=replay_of is None, replay_of_run_id=replay_of, sources=refs, detail=detail)


def _run_usage(terminal: bool, **values: Any) -> Usage:
    if not terminal:
        return Usage(scope="unattributed", wall_ms=None, evaluated_prompt_tokens=None, cached_prompt_tokens=None,
                     generation_tokens=None)
    return Usage(scope="run_total", **values)


def import_e1(root: Path) -> list[tuple[datetime, Event]]:
    """E1: 16 trials; each submission is one pass (the second is the single repair)."""
    base = root
    ctx, ledger_src = _context("E1", base, base / "E1-trials.csv", base / "e2" / "model-builds.json")
    for row in ledger_src.rows():
        evidence = base / "evidence" / row["evidence"]
        trial_src = _Source.read(evidence / "trial.json", "trial", base)
        score_src = _Source.read(evidence / "score.json", "receipt", base)
        trial, score = trial_src.json(), score_src.json()
        model_id, run_id = trial["model"], row["trial"]
        public, hidden = _flags(row["public"]), _flags(row["hidden"])
        if len(public) != len(hidden) or len(public) != int(row["sub"]) or len(public) > 2:
            raise ValueError(f"{run_id}: inconsistent submission lists")
        snapshots = score["snapshots"]
        eval_tokens, prompt = int(row["prefill"]), int(row["prompt"])
        for index in range(max(1, len(public))):
            terminal = index == max(1, len(public)) - 1
            pub = _status(public[index]) if public else "SKIPPED"
            ind = _status(hidden[index]) if hidden else "NOT_RUN"
            snap = snapshots[index] if index < len(snapshots) else {}
            checks = (snap.get("hidden") or {}).get("checks", [])
            candidate = (snap.get("hidden") or {}).get("digest")
            ctx.add(Observation(
                kind="attempt_summary", run_id=run_id, attempt_id=f"{run_id}-{index + 1}",
                contract_fingerprint=_contract(trial),
                candidate_fingerprint=None if candidate is None else _digest(candidate, "candidate"),
                task=Task(family=trial["family"], files=len(trial["files"]), context_mode="unknown", core_tokens=None,
                          evidence_tokens=None),
                execution=ctx.execution(model_id, score["protocol"]),
                verification=Verification(pass_=index + 1, public=pub, independent=ind,
                                          failure_tags=failure_tags(pub, ind, checks=checks, outcome=row["outcome"], terminal=terminal),
                                          stop_mode="off", triggered=False, post_trigger_requests=None, escalated=False),
                usage=_run_usage(terminal, wall_ms=_ms(row["wall"]), evaluated_prompt_tokens=eval_tokens,
                                 cached_prompt_tokens=prompt - eval_tokens, generation_tokens=int(row["completion"]),
                                 usage_complete=True),
                evidence_digest=score_src.ref.sha256,
                historical=_origin(ctx, stage="E1", arm=row["arm"], fixture=trial["fixture"], model_id=model_id,
                                   outcome=row["outcome"], terminal=terminal, sources=[trial_src.ref, score_src.ref],
                                   detail={"order": int(row["order"]), "block": int(row["block"]),
                                           "submissions": len(public)}),
            ), _when(trial["prepared"]))
    return ctx.events


def _context(stage: str, root: Path, ledger: Path, builds: Path) -> tuple[_Context, _Source]:
    ledger_src = _Source.read(ledger, "ledger", root)
    builds_src = _Source.read(builds, "model-builds", root)
    return _Context(stage, root, _builds(builds_src), builds_src.ref, ledger_src.ref), ledger_src


def import_e2(root: Path) -> list[tuple[datetime, Event]]:
    """E2: 24 independent assignments across tools/structured arms; zero, one or two submissions each."""
    base = root
    ctx, ledger_src = _context("E2", base, base / "e2" / "E2-trials.csv", base / "e2" / "model-builds.json")
    for row in ledger_src.rows():
        evidence = base / "e2" / "evidence" / row["evidence"]
        trial_src = _Source.read(evidence / "trial.json", "trial", base)
        score_src = _Source.read(evidence / "score.json", "receipt", base)
        trial, score = trial_src.json(), score_src.json()
        run_id, outcome, subs = row["trial"], row["outcome"], int(row["submissions"])
        first_ind, final_ind = _flag(row["first"]), _flag(row["passed"])
        first_pub, final_pub = _flag(row["first_public"]), _flag(row["final_public"])
        if subs > 2 or (subs == 1 and first_ind != final_ind):
            raise ValueError(f"{run_id}: inconsistent submission accounting")
        compactions = int(row["compactions"])
        for index in range(max(1, subs)):
            terminal = index == max(1, subs) - 1
            if subs == 0:
                pub, ind = "SKIPPED", "NOT_RUN"
            else:
                pub = _status(first_pub if subs == 2 and index == 0 else final_pub)
                ind = _status(first_ind if subs == 2 and index == 0 else final_ind)
            snap = score["snapshots"][index] if index < len(score["snapshots"]) else {}
            checks = (snap.get("hidden") or {}).get("checks", [])
            candidate = (snap.get("hidden") or {}).get("digest")
            ctx.add(Observation(
                kind="attempt_summary", run_id=run_id, attempt_id=f"{run_id}-{index + 1}",
                contract_fingerprint=_contract(trial),
                candidate_fingerprint=None if candidate is None else _digest(candidate, "candidate"),
                task=Task(family=trial["family"], files=len(trial["files"]), context_mode="unknown", core_tokens=None,
                          evidence_tokens=None),
                execution=ctx.execution(trial["model"], row["protocol"]),
                verification=Verification(pass_=index + 1, public=pub, independent=ind,
                                          failure_tags=failure_tags(pub, ind, checks=checks, outcome=outcome, terminal=terminal),
                                          stop_mode="off", triggered=False, post_trigger_requests=None, escalated=False),
                usage=_run_usage(terminal, wall_ms=_ms(row["wall_s"]), evaluated_prompt_tokens=int(row["prompt_evaluated"]),
                                 cached_prompt_tokens=int(row["prompt_cached"]), generation_tokens=int(row["completion_tokens"]),
                                 context_exhausted=compactions > 0, usage_complete=_flag(row["tokens_lower_bound"]) is not True),
                evidence_digest=score_src.ref.sha256,
                historical=_origin(ctx, stage="E2", arm=row["arm"], fixture=trial["fixture"], model_id=trial["model"],
                                   outcome=outcome, terminal=terminal, sources=[trial_src.ref, score_src.ref],
                                   detail={"order": int(row["order"]), "block": int(row["block"]), "submissions": subs,
                                           "compactions": compactions, "max_context": int(row["max_context"]),
                                           "typed_checks": int(row["typed_checks"]),
                                           "check_failures": int(row["check_failures"])}),
            ), _when(row["end"]))
    return ctx.events


def import_e21(root: Path) -> list[tuple[datetime, Event]]:
    """E2.1: eight live trials with the completion rule observed (``off``, shadow) or enforced (``on``)."""
    base = root
    ctx, ledger_src = _context("E2.1", base, base / "e21" / "E21-trials.csv", base / "e21" / "model-builds.json")
    for row in ledger_src.rows():
        evidence = base / "e21" / "evidence" / row["evidence"]
        trial_src = _Source.read(evidence / "trial.json", "trial", base)
        verdict_src = _Source.read(evidence / "verdict.json", "receipt", base)
        trial, verdict = trial_src.json(), verdict_src.json()
        run_id = row["trial"]
        if _flag(row["retry"]) is not False:
            raise ValueError(f"{run_id}: E2.1 repairs are not part of the retained ledger")
        pub, ind = _status(_flag(row["public"])), _status(_flag(row["passed"]))
        triggered = int(row["triggers"]) > 0
        ctx.add(Observation(
            kind="attempt_summary", run_id=run_id, attempt_id=f"{run_id}-1", contract_fingerprint=_contract(trial),
            candidate_fingerprint=_digest(row["digest"], "candidate"),
            task=Task(family=trial["family"], files=len(trial["files"]), context_mode="unknown", core_tokens=None,
                      evidence_tokens=None),
            execution=ctx.execution(trial["model"], row["protocol"]),
            verification=Verification(
                pass_=1, public=pub, independent=ind,
                failure_tags=failure_tags(pub, ind, checks=verdict["checks"], outcome=row["outcome"]),
                stop_mode="enabled" if row["completion"] == "on" else "shadow", triggered=triggered,
                post_trigger_requests=_int(row["post_trigger_requests"]),
                post_trigger_wall_ms=_ms(row["post_trigger_s"]), post_trigger_generation_tokens=_int(row["post_trigger_output"]),
                duplicate_green_checks=int(row["duplicate_green"]), escalated=False),
            usage=_run_usage(True, wall_ms=_ms(row["wall_s"]), evaluated_prompt_tokens=int(row["prompt_evaluated"]),
                             cached_prompt_tokens=int(row["prompt_cached"]), generation_tokens=int(row["completion_tokens"]),
                             usage_complete=_flag(row["usage_partial"]) is not True),
            evidence_digest=verdict_src.ref.sha256,
            historical=_origin(ctx, stage="E2.1", arm=f"completion-{row['completion']}", fixture=trial["fixture"],
                               model_id=trial["model"], outcome=row["outcome"], terminal=True,
                               sources=[trial_src.ref, verdict_src.ref],
                               detail={"order": int(row["order"]), "block": int(row["block"]), "green": int(row["green"]),
                                       "triggers": int(row["triggers"])}),
        ), _when(row["end"]))
    return ctx.events


def import_e21_replay(root: Path, e2_events: list[tuple[datetime, Event]]) -> list[tuple[datetime, Event]]:
    """The 24 offline replays of archived E2 traces through the E2.1 stop rule. Never assignments."""
    base = root
    ctx, _ = _context("E2.1-replay", base, base / "e2" / "E2-trials.csv", base / "e2" / "model-builds.json")
    replay_src = _Source.read(base / "e21" / "replay.json", "replay", base)
    preflight_src = _Source.read(base / "e21" / "preflight.json", "preflight", base)
    replay, preflight = replay_src.json(), preflight_src.json()
    rule = _digest(replay["rule_sha256"], "rule_sha256")
    ledger = _digest(replay["e2_ledger_sha256"], "e2_ledger_sha256")
    when = _when(preflight["at"])
    contracts = {}
    for _, event in e2_events:
        payload = event.payload
        contracts[payload["run_id"]] = (payload["contract_fingerprint"], payload["task"], payload["historical"]["fixture"])
    for row in replay["trials"]:
        origin_run = row["trial"]
        contract, task, fixture = contracts[origin_run]
        trigger = row["first_trigger"]
        triggered = trigger is not None
        run_id = f"E21-replay-{origin_run}"
        independent: Status = _status(trigger["independent_pass"]) if triggered else "NOT_RUN"
        ctx.add(Observation(
            kind="replay_observation", run_id=run_id, attempt_id=f"{run_id}-1", contract_fingerprint=contract,
            candidate_fingerprint=_digest(trigger["digest"], "candidate") if triggered else None,
            task=Task(**task),
            execution=ctx.execution(row["model"], rule),
            verification=Verification(
                pass_=1, public="PASS" if triggered else "NOT_RUN", independent=independent,
                failure_tags=failure_tags("PASS" if triggered else "NOT_RUN", independent, terminal=triggered),
                stop_mode="shadow", triggered=triggered, post_trigger_requests=None,
                post_trigger_wall_ms=_ms(trigger["remaining_s"]) if triggered else None, escalated=False),
            usage=_run_usage(False),
            evidence_digest=replay_src.ref.sha256,
            historical=_origin(ctx, stage="E2.1-replay", arm=row["arm"], fixture=fixture, model_id=row["model"],
                               outcome=row["original_outcome"], terminal=True, sources=[replay_src.ref, preflight_src.ref],
                               replay_of=origin_run,
                               detail={"eligible": bool(row["eligible"]), "turns": row["turns"], "tools": row["tools"],
                                       "original_pass": bool(row["original_pass"]), "e2_ledger_sha256": ledger,
                                       "later_tool_calls": trigger["later_tool_calls"] if triggered else None,
                                       "later_success_lost": trigger["later_success_lost"] if triggered else None}),
        ), when)
    return ctx.events


def import_anchorage(directory: Path) -> list[tuple[datetime, Event]]:
    """The Anchorage Qwen4 placement matrix: one independently graded attempt per profile, repetition and case."""
    results_src = _Source.read(directory / "results.jsonl", "ledger", directory)
    metrics_src = _Source.read(directory / "metrics.json", "metrics", directory)
    rows = [json.loads(line, object_pairs_hook=_unique) for line in results_src.data.decode("utf-8").splitlines() if line.strip()]
    metrics = {(item["profile"], item["rep"]): item for item in metrics_src.json()}
    grades = {(r["profile"], r["repetition"], r["case"]): r for r in rows if r["stage"] == "grade"}
    events: list[tuple[datetime, Event]] = []
    for row in (r for r in rows if r["stage"] == "task"):
        key = (row["profile"], row["repetition"], row["case"])
        grade, rep = grades[key]["grade"], metrics[(row["profile"], row["repetition"])]
        run_id = f"anchorage-qwen4-matrix:{row['profile']}:r{row['repetition']}:{row['case']}"
        ind: Status = "PASS" if grade["correct"] else "FAIL"
        checks = [{"check": "judge", "passed": grade["correct"], "detail": " ".join([grade["judge"], *grade["failures"]])}]
        tags = {"syntax"} if grade["judge"] == "syntax error" else set()
        free = list(rep["vram_free_mib"].values())
        ref_sources = [results_src.ref, metrics_src.ref]
        obs = Observation(
            kind="attempt_summary", run_id=run_id, attempt_id=f"{run_id}-1",
            contract_fingerprint=canonical_digest({"benchmark": "anchorage-qwen4-matrix", "case": row["case"]}),
            candidate_fingerprint=sha256_bytes(row["final_text"].encode("utf-8")),
            task=Task(family=row["case"], files=1, context_mode="direct", core_tokens=row["prompt_tokens"],
                      evidence_tokens=None),
            execution=Execution(model_digest=None, runtime_digest=None, profile=row["profile"],
                                vessel_snapshot=canonical_digest({"gpu_uuids": sorted(rep["vram_free_mib"])}),
                                protocol_digest=None),
            verification=Verification(pass_=1, public="SKIPPED", independent=ind,
                                      failure_tags=failure_tags("SKIPPED", ind, checks=checks, extra=tags),
                                      stop_mode="off", triggered=False, post_trigger_requests=None, escalated=False),
            usage=Usage(scope="run_total", wall_ms=_ms(row["seconds"]), evaluated_prompt_tokens=row["timings"]["prompt_n"],
                        cached_prompt_tokens=row["timings"]["cache_n"], generation_tokens=row["generated_tokens"],
                        min_free_vram_mib=min(free), min_free_ram_mib=row["available_ram_mib"],
                        allocation_failure=bool(rep["error"]), context_exhausted=row["finish"] == "length",
                        usage_complete=True),
            evidence_digest=canonical_digest({"task": row, "grade": grades[key]}),
            historical=Historical(
                stage="anchorage-qwen4-matrix", arm=row["profile"], fixture=row["case"], model_id="qwen4-35b-a3b-ud-iq2-xxs",
                outcome="settled" if row["finish"] == "stop" else row["finish"], terminal=True, counts_as_assignment=True,
                sources=sorted(ref_sources, key=lambda ref: (ref.role, ref.name)),
                detail={"repetition": row["repetition"], "tests_passed": grade["tests_passed"],
                        "tests_total": grade["tests_total"], "judge": grade["judge"]}),
        )
        events.append((_when(row["ended_utc"]), _event(obs, _when(row["ended_utc"]))))
    return events


STAGE_ORDER = ("E1", "E2", "E2.1", "E2.1-replay", "anchorage-qwen4-matrix")


def build_events(phase_e: Path, anchorage: Path | None = None) -> list[Event]:
    """All historical observations in canonical import order (stage, then ledger order, then pass)."""
    e2 = import_e2(phase_e)
    groups = [import_e1(phase_e), e2, import_e21(phase_e), import_e21_replay(phase_e, e2)]
    if anchorage is not None:
        groups.append(import_anchorage(anchorage))
    return [event for group in groups for _, event in group]


# ------------------------------------------------------------------------------------------------------ store writes
def _is_historical_observation(event: Event) -> bool:
    return (
        event.event_type == "observation"
        and event.source == SOURCE
        and isinstance(event.payload, dict)
        and "historical" in event.payload
    )


def validate_append(history: list[Event], candidate: Event) -> None:
    """Writer-lock validator: strict schema, unique identity, ordered passes, and replays only of known assignments."""
    if not _is_historical_observation(candidate):
        raise ValueError("only historical coding-leaf-v1 observations are accepted")
    new = parse_observation(candidate.payload)
    prior = [parse_observation(e.payload) for e in history if _is_historical_observation(e)]
    if any((o.kind, o.run_id, o.attempt_id) == (new.kind, new.run_id, new.attempt_id) for o in prior):
        raise ValueError(f"duplicate observation identity {new.kind}/{new.attempt_id}")
    if new.verification.pass_ == 2 and not any(o.run_id == new.run_id and o.verification.pass_ == 1 for o in prior):
        raise ValueError("repair recorded without a first pass")
    if new.kind == "replay_observation" and not any(o.is_assignment and o.run_id == new.historical.replay_of_run_id for o in prior):
        raise ValueError(f"replay of unknown assignment {new.historical.replay_of_run_id}")


@dataclass(frozen=True)
class ImportReport:
    appended: int
    already_present: int

    def as_dict(self) -> dict[str, int]:
        return {"appended": self.appended, "already_present": self.already_present}


def import_history(store: EventStore, phase_e: Path, anchorage: Path | None = None) -> ImportReport:
    """Append the historical observations. Idempotent; an existing identity whose payload differs is a hard error."""
    existing: dict[tuple[str, str], dict[str, Any]] = {}
    if store.path.exists():
        for event in store.read_replay(strict=True).events:
            if _is_historical_observation(event):
                payload = event.payload
                existing[(payload["kind"], payload["attempt_id"])] = payload
    appended = present = 0
    for event in build_events(phase_e, anchorage):
        key = (event.payload["kind"], event.payload["attempt_id"])
        if key in existing:
            if existing[key] != event.payload:
                raise ValueError(f"historical source changed for {key[1]}; imported observations are immutable")
            present += 1
            continue
        store.append_validated(event, validate_append)
        appended += 1
    return ImportReport(appended, present)
