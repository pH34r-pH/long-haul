"""Public feedback versus sealed acceptance, candidate identity binding and a grader-driven failure taxonomy.

Two channels never mix:

* Public checks are worker-visible. Their exact, bounded diagnostics may drive the single repair.
* Sealed checks are controller-owned. Their definitions and diagnostics stay owner-side; only a disposition,
  failed predicate identifiers and taxonomy tags leave this module.

Acceptance reuses ``WorkContract``/``evaluate_work``: exactly one observation per predicate, all bound to the frozen
candidate's tree digest. Evidence whose fingerprint differs from the frozen candidate is invalidated (UNKNOWN), so a
mutated, stale or incomplete candidate can never be ACCEPTED.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..resource_policy_models import canonical_json
from .contracts import (
    EvidenceState,
    PredicateEvidence,
    WorkContract,
    WorkDisposition,
    WorkEvaluation,
    evaluate_work,
    work_contract_fingerprint,
)
from .local_git import LocalGit, windows_path
from .repository_models import content_digest

FailureTag = Literal["boundary", "ordering", "syntax", "timeout", "hallucinated-symbol", "scope", "delivery",
                     "stall", "resource", "infrastructure", "unknown"]
FAILURE_TAGS: tuple[str, ...] = get_args(FailureTag)

DIAGNOSTIC_LIMIT = 3500
_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_TREE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Graders opt into classification by printing an explicit tag line. Anything else stays unknown.
_TAG_MARKER = re.compile(r"(?m)^LONG_HAUL_FAILURE_TAG[:=][ \t]*([A-Za-z-]+)[ \t]*\r?$")
_EXCEPTION = re.compile(r"(?m)^([A-Za-z_][\w.]*(?:Error|Exception|Exit)):")
_SYNTAX = {"SyntaxError", "IndentationError", "TabError"}
_SYMBOL = {"NameError", "AttributeError", "ImportError", "ModuleNotFoundError", "UnboundLocalError"}


class CandidateRejected(ValueError):
    """A candidate failed an identity gate: ``stale``, ``mutated`` or ``incomplete``."""

    def __init__(self, kind: Literal["stale", "mutated", "incomplete"], detail: str):
        super().__init__(f"{kind} candidate: {detail}")
        self.kind = kind
        self.detail = detail


class SealedLeak(AssertionError):
    """Sealed grader material was about to enter worker-visible text."""


# ------------------------------------------------------------------------------------------------------ plans
def _command(value: list[str]) -> list[str]:
    if len(value) < 2 or value[0] != "python":
        raise ValueError("leaf checks require a pinned Python entry point: ['python', 'path.py', ...]")
    windows_path(value[1])
    return value


class PublicCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    check_id: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1)
    command: list[str]

    @model_validator(mode="after")
    def _valid(self) -> PublicCheck:
        _command(self.command)
        return self


class SealedCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    predicate_id: str = Field(min_length=1)
    command: list[str]

    @model_validator(mode="after")
    def _valid(self) -> SealedCheck:
        _command(self.command)
        return self


class GraderIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    grader_id: str = Field(min_length=1)
    version: str = Field(min_length=1)


class VerificationPlan(BaseModel):
    """Controller-owned check binding. Only ``worker_projection`` may reach a model."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    plan_version: Literal[1] = 1
    public: list[PublicCheck] = Field(default_factory=list)
    sealed: list[SealedCheck] = Field(min_length=1)
    grader: GraderIdentity

    @model_validator(mode="after")
    def _unique(self) -> VerificationPlan:
        if len({c.check_id for c in self.public}) != len(self.public):
            raise ValueError("public check ids must be unique")
        if len({c.predicate_id for c in self.sealed}) != len(self.sealed):
            raise ValueError("sealed checks must observe each predicate exactly once")
        return self

    def bind(self, contract: WorkContract) -> VerificationPlan:
        expected = sorted(p.predicate_id for p in contract.success_predicates)
        if sorted(c.predicate_id for c in self.sealed) != expected:
            raise ValueError("sealed checks must cover exactly the contract's success predicates")
        return self

    def public_fingerprint(self) -> str:
        return content_digest(canonical_json([c.model_dump(mode="json") for c in self.public]).encode())

    def sealed_fingerprint(self) -> str:
        return content_digest(canonical_json({"grader": self.grader.model_dump(mode="json"),
                                              "sealed": [c.model_dump(mode="json") for c in self.sealed]}).encode())

    def worker_projection(self) -> list[dict[str, str]]:
        return [{"check_id": c.check_id, "description": c.description} for c in self.public]

    def programs(self) -> set[str]:
        return {c.command[1] for c in [*self.public, *self.sealed]}


def plan_from_contract(contract: WorkContract, *, public: Sequence[PublicCheck] = (),
                       grader: GraderIdentity | None = None) -> VerificationPlan:
    """Default sealed checks are the contract's own predicate commands, evaluated by the controller."""
    sealed = [SealedCheck(predicate_id=p.predicate_id, command=list(p.command)) for p in contract.success_predicates]
    return VerificationPlan(public=list(public), sealed=sealed,
                            grader=grader or GraderIdentity(grader_id="contract-predicates", version="1")).bind(contract)


def validate_plan_programs(plan: VerificationPlan, contract: WorkContract, entries: Mapping[str, tuple[str, str]]) -> None:
    """Every checker is a tracked regular file that the candidate cannot edit."""
    for program in sorted(plan.programs()):
        path = windows_path(program)
        if path not in entries or entries[path][0] not in {"100644", "100755"} or contract.permits_path(path):
            raise ValueError(f"checker must be a tracked file outside candidate edit scope: {path}")


# --------------------------------------------------------------------------------------------- tree identity
def tree_digest(files: Mapping[str, bytes]) -> str:
    """Canonical SHA-256 over sorted ``[path, sha256(bytes)]`` pairs (the E2 snapshot digest, prefixed)."""
    pairs = sorted([path, hashlib.sha256(data).hexdigest()] for path, data in files.items())
    return "sha256:" + hashlib.sha256(json.dumps(pairs, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def directory_files(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for current, directories, names in os.walk(root, followlinks=False):
        directories.sort()
        for name in sorted(names):
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                raise CandidateRejected("mutated", f"non-regular file in candidate: {path.relative_to(root).as_posix()}")
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def directory_digest(root: Path) -> str:
    return tree_digest(directory_files(root))


def commit_digest(git: LocalGit, commit: str) -> str:
    with tempfile.TemporaryDirectory(prefix="leaf-tree-") as directory:
        target = Path(directory) / "tree"
        target.mkdir()
        git.materialize(commit, target)
        return directory_digest(target)


class CandidateIdentity(BaseModel):
    """What acceptance is bound to. Any change to any field changes ``binding``."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    identity_version: Literal[1] = 1
    base_commit: str
    candidate_commit: str
    tree_sha256: str
    predicate_ids: tuple[str, ...]
    contract_fingerprint: str
    public_plan_fingerprint: str
    sealed_plan_fingerprint: str

    @model_validator(mode="after")
    def _shape(self) -> CandidateIdentity:
        if not _COMMIT.fullmatch(self.base_commit) or not _COMMIT.fullmatch(self.candidate_commit):
            raise ValueError("candidate identity requires full Git object ids")
        if not _TREE.fullmatch(self.tree_sha256):
            raise ValueError("candidate tree digest must be sha256:<64 hex>")
        if list(self.predicate_ids) != sorted(set(self.predicate_ids)) or not self.predicate_ids:
            raise ValueError("predicate ids must be a sorted, unique, non-empty tuple")
        return self

    @property
    def binding(self) -> str:
        return content_digest(canonical_json(self.model_dump(mode="json")).encode())


def freeze_candidate(git: LocalGit, *, base: str, commit: str, contract: WorkContract,
                     plan: VerificationPlan) -> CandidateIdentity:
    if git.run("rev-parse", "--verify", commit + "^{commit}").decode().strip() != commit:
        raise CandidateRejected("incomplete", "candidate is not an exact commit")
    parents = git.run("rev-list", "--parents", "-n", "1", commit).decode().split()
    if parents[1:] != [base]:
        raise CandidateRejected("stale", "candidate commit does not descend directly from the frozen base")
    return CandidateIdentity(
        base_commit=base, candidate_commit=commit, tree_sha256=commit_digest(git, commit),
        predicate_ids=tuple(sorted(p.predicate_id for p in contract.success_predicates)),
        contract_fingerprint=work_contract_fingerprint(contract),
        public_plan_fingerprint=plan.public_fingerprint(), sealed_plan_fingerprint=plan.sealed_fingerprint(),
    )


def check_identity(identity: CandidateIdentity, *, contract: WorkContract, plan: VerificationPlan,
                   base: str | None = None, observed_tree: str | None = None) -> None:
    """Refuse a candidate whose bindings no longer match the caller's current contract, plan, base or bytes."""
    if identity.contract_fingerprint != work_contract_fingerprint(contract):
        raise CandidateRejected("stale", "contract changed since the candidate was frozen")
    if identity.predicate_ids != tuple(sorted(p.predicate_id for p in contract.success_predicates)):
        raise CandidateRejected("stale", "predicate set changed since the candidate was frozen")
    if (identity.public_plan_fingerprint, identity.sealed_plan_fingerprint) != (plan.public_fingerprint(),
                                                                                plan.sealed_fingerprint()):
        raise CandidateRejected("stale", "check plan changed since the candidate was frozen")
    if base is not None and identity.base_commit != base:
        raise CandidateRejected("stale", "base revision moved")
    if observed_tree is not None and observed_tree != identity.tree_sha256:
        raise CandidateRejected("mutated", "candidate bytes differ from the frozen digest")


# ------------------------------------------------------------------------------------------------ check runners
@dataclass(frozen=True)
class CheckOutcome:
    status: Literal["completed", "timeout", "output_limit", "resource_exhausted", "error"]
    returncode: int | None
    stdout: bytes
    stderr: bytes


class CheckRunner(Protocol):
    identity: str

    def run(self, arena: Path, candidate: Path, command: list[str], *, timeout: float) -> CheckOutcome: ...


class SubprocessCheckRunner:
    """Plain isolated-mode interpreter for offline fixtures. Not a security boundary; never for untrusted code."""

    identity = "subprocess-python-isolated-v1"

    def __init__(self, python: str | None = None):
        self.python = python or sys.executable

    def run(self, arena: Path, candidate: Path, command: list[str], *, timeout: float) -> CheckOutcome:
        _, program, *arguments = _command(command)
        env = {"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
        if os.name == "nt":
            env["SystemRoot"] = os.environ.get("SystemRoot", r"C:\Windows")
        bootstrap = "import runpy,sys;sys.path.insert(0,'.');sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')"
        try:
            result = subprocess.run([self.python, "-I", "-B", "-X", "utf8", "-c", bootstrap, program, *arguments],
                                    cwd=candidate, env=env, capture_output=True, timeout=max(.001, timeout),
                                    stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired as exc:
            return CheckOutcome("timeout", None, exc.stdout or b"", exc.stderr or b"")
        except OSError as exc:
            return CheckOutcome("error", None, b"", str(exc).encode())
        return CheckOutcome("completed", result.returncode, result.stdout[-1048576:], result.stderr[-1048576:])


class AppContainerCheckRunner:
    """Windows AppContainer execution reusing the local executor's qualified check path."""

    identity = "windows-appcontainer-python-v1"

    def run(self, arena: Path, candidate: Path, command: list[str], *, timeout: float) -> CheckOutcome:
        from .windows_local_check import python_check

        _, program, *arguments = _command(command)
        try:
            result = python_check(arena, candidate, program, arguments, timeout=max(.001, timeout))
        except (OSError, RuntimeError, ValueError) as exc:
            return CheckOutcome("error", None, b"", str(exc).encode())
        status = result.status if result.status in {"completed", "timeout", "output_limit"} else "error"
        return CheckOutcome(status, result.returncode, result.stdout, result.stderr)


# ------------------------------------------------------------------------------------------------ taxonomy
def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def classify_outcome(outcome: CheckOutcome) -> list[str]:
    """Tags derived only from the runner status and explicit grader diagnostics; otherwise ``unknown``."""
    if outcome.status == "timeout":
        return ["timeout"]
    if outcome.status in {"output_limit", "resource_exhausted"}:
        return ["resource"]
    if outcome.status != "completed" or outcome.returncode is None:
        return ["infrastructure"]
    if outcome.returncode == 0:
        return []
    text = _text(outcome.stdout) + "\n" + _text(outcome.stderr)
    explicit = [tag.lower() for tag in _TAG_MARKER.findall(text)]
    if explicit:
        return sorted({tag if tag in FAILURE_TAGS else "unknown" for tag in explicit})
    exceptions = _EXCEPTION.findall(_text(outcome.stderr))
    if exceptions:
        last = exceptions[-1].rsplit(".", 1)[-1]
        if last in _SYNTAX:
            return ["syntax"]
        if last in _SYMBOL:
            return ["hallucinated-symbol"]
    return ["unknown"]


def merge_tags(*groups: Sequence[str]) -> list[str]:
    tags = {tag for group in groups for tag in group}
    if tags - set(FAILURE_TAGS):
        raise ValueError(f"unsupported failure tags: {sorted(tags - set(FAILURE_TAGS))}")
    return sorted(tags)


def _diagnostic(outcome: CheckOutcome) -> str:
    if outcome.status != "completed":
        return f"check {outcome.status}"
    text = _text((outcome.stderr or outcome.stdout)[-DIAGNOSTIC_LIMIT:]).strip()
    return f"exit {outcome.returncode}\n{text}".strip()


def _state(outcome: CheckOutcome) -> EvidenceState:
    if outcome.status != "completed" or outcome.returncode is None:
        return EvidenceState.UNKNOWN
    return EvidenceState.PASS if outcome.returncode == 0 else EvidenceState.FAIL


# ------------------------------------------------------------------------------------------------ public checks
class PublicObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    check_id: str
    state: EvidenceState
    diagnostic: str = ""
    failure_tags: list[str] = Field(default_factory=list)


class PublicReport(BaseModel):
    """Worker-visible check results for one exact candidate tree."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    tree_sha256: str
    observations: list[PublicObservation]
    state: Literal["PASS", "FAIL", "UNKNOWN", "SKIPPED"]

    @property
    def failed_rules(self) -> list[str]:
        return [o.check_id for o in self.observations if o.state is EvidenceState.FAIL]

    @property
    def failure_tags(self) -> list[str]:
        return merge_tags(*(o.failure_tags for o in self.observations))

    def repair_feedback(self) -> str:
        """Exact public diagnostics for the failed checks; the only feedback a repair may see."""
        return "\n\n".join(f"[{o.check_id}] {o.diagnostic}" for o in self.observations if o.state is EvidenceState.FAIL)


def run_public_checks(plan: VerificationPlan, candidate: Path, arena: Path, runner: CheckRunner, *,
                      deadline: float) -> PublicReport:
    before = directory_digest(candidate)
    observations = []
    for check in plan.public:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            observations.append(PublicObservation(check_id=check.check_id, state=EvidenceState.UNKNOWN,
                                                  diagnostic="wall budget expired before check",
                                                  failure_tags=["timeout"]))
            continue
        outcome = runner.run(arena, candidate, list(check.command), timeout=remaining)
        observations.append(PublicObservation(check_id=check.check_id, state=_state(outcome),
                                              diagnostic=_diagnostic(outcome), failure_tags=classify_outcome(outcome)))
    if directory_digest(candidate) != before:
        observations = [o.model_copy(update={"state": EvidenceState.UNKNOWN, "failure_tags": ["infrastructure"]})
                        for o in observations]
    if not observations:
        state = "SKIPPED"
    elif any(o.state is EvidenceState.FAIL for o in observations):
        state = "FAIL"
    elif any(o.state is EvidenceState.UNKNOWN for o in observations):
        state = "UNKNOWN"
    else:
        state = "PASS"
    return PublicReport(tree_sha256=before, observations=observations, state=state)


# ------------------------------------------------------------------------------------------------ sealed grading
@dataclass(frozen=True)
class SealedGrade:
    """Owner-side result. ``private_diagnostics`` must never reach a worker or a frontier receipt."""

    identity: CandidateIdentity
    evaluation: WorkEvaluation
    failure_tags: list[str]
    runner: str
    private_diagnostics: dict[str, str] = field(repr=False)

    @property
    def disposition(self) -> WorkDisposition:
        return self.evaluation.disposition

    @property
    def failed_predicates(self) -> list[str]:
        return sorted(e.predicate_id for e in self.evaluation.evidence if e.state is EvidenceState.FAIL)

    def evidence_digest(self) -> str:
        return content_digest(canonical_json({
            "binding": self.identity.binding, "evaluation": self.evaluation.model_dump(mode="json"),
            "failure_tags": self.failure_tags, "runner": self.runner,
        }).encode())

    def summary(self) -> dict[str, Any]:
        """The only sealed projection that leaves the owner side."""
        return {"disposition": self.disposition.value, "failed_predicates": self.failed_predicates,
                "failure_tags": self.failure_tags, "candidate_binding": self.identity.binding,
                "evidence_digest": self.evidence_digest()}


def bound_evaluation(contract: WorkContract, identity: CandidateIdentity,
                     evidence: Sequence[PredicateEvidence]) -> WorkEvaluation:
    """``evaluate_work`` after invalidating any observation not bound to the frozen candidate bytes."""
    expected = "candidate:" + identity.tree_sha256
    bound = [item if item.artifact_fingerprint == expected else
             item.model_copy(update={"state": EvidenceState.UNKNOWN,
                                     "detail": "evidence is not bound to the frozen candidate"})
             for item in evidence]
    return evaluate_work(contract, bound)


def grade_sealed(git: LocalGit, identity: CandidateIdentity, contract: WorkContract, plan: VerificationPlan,
                 runner: CheckRunner, *, deadline: float, base: str | None = None) -> SealedGrade:
    """Re-materialize the exact commit, prove its bytes, run every sealed check once, and evaluate."""
    check_identity(identity, contract=contract, plan=plan, base=base)
    source = f"sealed:{plan.grader.grader_id}@{plan.grader.version}"
    fingerprint = "candidate:" + identity.tree_sha256
    private: dict[str, str] = {}
    tags: list[list[str]] = []
    evidence: list[PredicateEvidence] = []
    with tempfile.TemporaryDirectory(prefix="leaf-sealed-") as directory:
        arena = Path(directory)
        candidate = arena / "candidate"
        candidate.mkdir()
        git.materialize(identity.candidate_commit, candidate)
        observed = directory_digest(candidate)
        check_identity(identity, contract=contract, plan=plan, observed_tree=observed)
        for check in plan.sealed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                outcome = CheckOutcome("timeout", None, b"", b"wall budget expired before sealed check")
            else:
                outcome = runner.run(arena, candidate, list(check.command), timeout=remaining)
            private[check.predicate_id] = _diagnostic(outcome)
            tags.append(classify_outcome(outcome))
            state = _state(outcome)
            evidence.append(PredicateEvidence(predicate_id=check.predicate_id, state=state, source=source,
                                              detail="sealed check " + state.value.lower(),
                                              artifact_fingerprint=fingerprint))
        after = directory_digest(candidate)
    if after != observed:
        # The candidate changed under the grader: no observation is bound to the frozen bytes any more.
        evidence = [e.model_copy(update={"artifact_fingerprint": "candidate:" + after}) for e in evidence]
        tags.append(["infrastructure"])
    evaluation = bound_evaluation(contract, identity, evidence)
    return SealedGrade(identity=identity, evaluation=evaluation, failure_tags=merge_tags(*tags),
                       runner=runner.identity, private_diagnostics=private)


# ------------------------------------------------------------------------------------------------ leak guard
def sealed_markers(plan: VerificationPlan, grade: SealedGrade | None = None) -> list[str]:
    public_parts = {part for check in plan.public for part in check.command}
    markers = []
    for check in plan.sealed:
        markers.append(" ".join(check.command))
        markers.extend(part for part in check.command[1:] if part not in public_parts and len(part) >= 4)
    if grade is not None:
        markers.extend(text.strip() for text in grade.private_diagnostics.values()
                       if len(text.strip()) >= 12 and text.strip().startswith("exit ") and "\n" in text.strip())
    return sorted(set(markers))


def assert_no_sealed_leak(text: str, plan: VerificationPlan, grade: SealedGrade | None = None,
                          *, public: PublicReport | None = None) -> None:
    """Raise if any sealed definition or a sealed diagnostic block appears in worker-visible text.

    A block that the public channel legitimately produced (identical public diagnostic) is not a leak.
    """
    allowed = set()
    if public is not None:
        allowed = {o.diagnostic.strip() for o in public.observations}
    for marker in sealed_markers(plan, grade):
        if marker and marker not in allowed and marker in text:
            raise SealedLeak("sealed grader material in worker-visible text")


# ------------------------------------------------------------------------------- stop-rule ledger reconciliation
def _green_check_digest(call: Mapping[str, Any], act: Mapping[str, Any], seen: set[str], initial: str) -> str | None:
    """The unchanged-tree digest when this single tool call is a fresh, complete, passing public check."""
    receipt = act.get("receipt") or {}
    if (call.get("id") not in seen and call.get("name") == "bash" and call.get("arguments") == {"check": "public"}
            and act.get("check") == "public" and act.get("exit") == 0 and not act.get("error")
            and act.get("before") == act.get("after") != initial and receipt.get("passed") is True
            and receipt.get("digest") == act.get("after")):
        return act["after"]
    return None


def reconcile_stop_transcript(turns: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]],
                              initial: str) -> list[str]:
    """Independent Python reconstruction of E2.1 stop triggers from a Pi transcript and tool ledger.

    Mirrors ``driver.py`` audit: it does not import or execute the JavaScript rule, so agreement between the two is
    evidence rather than tautology. Returns the triggering tool-call ids.
    """
    cursor, previous, streak, hits = 0, None, 0, []
    seen: set[str] = set()
    for message in turns:
        batch = [c for c in message.get("content", []) if c.get("type") == "toolCall"]
        activity = list(tools[cursor:cursor + len(batch)])
        if [c.get("id") for c in batch] != [t.get("id") for t in activity]:
            raise ValueError("tool call ledger mismatch")
        cursor += len(batch)
        key = None
        if len(batch) == 1 and message.get("stopReason") == "toolUse":
            key = _green_check_digest(batch[0], activity[0], seen, initial)
        for call in batch:
            seen.add(call.get("id"))
        streak = 0 if key is None else streak + 1 if key == previous else 1
        if streak == 2:
            hits.append(batch[0]["id"])
        previous = key
    if cursor != len(tools):
        raise ValueError("tool ledger has entries without transcript calls")
    return hits
