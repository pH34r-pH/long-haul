"""Verified local coding leaves: one bounded task, independent acceptance, or a structured hand back.

State machine::

    Admit → Freeze base → Pack context → Generate → Validate edit → Public checks
          → Optional single repair → Freeze candidate → Independent grading → Accepted / Handed back

The leaf coordinates the existing executor primitives (``LocalTask``, ``implement``, exact-edit replacements, Git
candidate commits) with fail-closed policy (``leaf_policy``), public/sealed separation (``leaf_verification``) and
EventStore observations (``leaf_signals``). It never publishes, pushes, or transmits anything off-host. Model output is
never acceptance evidence: only sealed checks on the frozen candidate bytes can produce ``ACCEPTED``.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Literal, TypedDict, Unpack

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..events.integrity import ReplayError
from ..events.store import EventStore
from ..resource_policy_models import canonical_json
from .contracts import WorkDisposition, work_contract_fingerprint
from .leaf_policy import (
    AdmissionHook,
    EscalationReason,
    LeafBudget,
    PolicyRefusal,
    ProfileRegistry,
    TerminalFacts,
    TrustedProfile,
    admission_request,
    admit,
    effective_budget,
    escalation_reason,
    may_repair,
)
from .leaf_signals import (
    UNKNOWN_COUNTERFACTUAL,
    AttemptSummary,
    EscalationResolution,
    FrontierBaseline,
    LeafOutcome,
    LeafSignalEmitter,
    counterfactual,
    replay_signals,
)
from .leaf_verification import (
    CandidateIdentity,
    CandidateRejected,
    CheckRunner,
    PublicReport,
    SealedGrade,
    SealedLeak,
    VerificationPlan,
    assert_no_sealed_leak,
    check_identity,
    commit_digest,
    freeze_candidate,
    grade_sealed,
    merge_tags,
    run_public_checks,
    validate_plan_programs,
)
from .local_context import Source, TaskContext, implement
from .local_executor import LocalTask, _replacements, _task_context
from .local_git import LocalGit
from .repository_models import content_digest

RECEIPT_VERSION = 1
PATCH_LIMIT = 256 * 1024


class LeafPhase(str, Enum):
    ADMIT = "admit"
    FREEZE_BASE = "freeze_base"
    PACK_CONTEXT = "pack_context"
    GENERATE = "generate"
    VALIDATE_EDIT = "validate_edit"
    PUBLIC_CHECKS = "public_checks"
    REPAIR = "repair"
    FREEZE_CANDIDATE = "freeze_candidate"
    INDEPENDENT_GRADING = "independent_grading"
    ACCEPTED = "accepted"
    HANDED_BACK = "handed_back"


P = LeafPhase
TRANSITIONS: dict[LeafPhase, frozenset[LeafPhase]] = {
    P.ADMIT: frozenset({P.FREEZE_BASE, P.HANDED_BACK}),
    P.FREEZE_BASE: frozenset({P.PACK_CONTEXT, P.HANDED_BACK}),
    P.PACK_CONTEXT: frozenset({P.GENERATE, P.HANDED_BACK}),
    P.GENERATE: frozenset({P.VALIDATE_EDIT, P.HANDED_BACK}),
    P.VALIDATE_EDIT: frozenset({P.PUBLIC_CHECKS, P.HANDED_BACK}),
    P.PUBLIC_CHECKS: frozenset({P.REPAIR, P.FREEZE_CANDIDATE, P.HANDED_BACK}),
    P.REPAIR: frozenset({P.GENERATE, P.HANDED_BACK}),
    P.FREEZE_CANDIDATE: frozenset({P.INDEPENDENT_GRADING, P.HANDED_BACK}),
    P.INDEPENDENT_GRADING: frozenset({P.ACCEPTED, P.HANDED_BACK}),
    P.ACCEPTED: frozenset(),
    P.HANDED_BACK: frozenset(),
}


class IllegalTransition(RuntimeError):
    pass


class _HandBack(Exception):
    """Internal: stop the machine with terminal facts and taxonomy tags."""

    def __init__(self, facts: TerminalFacts, tags: Sequence[str] = (), detail: str = ""):
        super().__init__(detail)
        self.facts = facts
        self.tags = list(tags)
        self.detail = detail


# ---------------------------------------------------------------------------------------------- generators
class FixtureSession:
    """Deterministic offline generator implementing the ``prepare``/``complete`` session protocol."""

    def __init__(self, owner: FixtureGenerator):
        self.owner = owner

    def prepare(self, messages: list[dict]) -> tuple[str, int]:
        prompt = "\n".join(message["content"] for message in messages)
        return prompt, max(1, len(prompt.split()))

    def complete(self, prompt: str, prompt_tokens: int, *, max_output: int | None = None) -> tuple[str, dict]:
        self.owner.prompts.append(prompt)
        try:
            reply = next(self.owner.replies)
        except StopIteration as exc:
            raise RuntimeError("offline fixture has no scripted reply left") from exc
        generated = max(1, len(reply.split()))
        if max_output is not None and generated > max_output:
            raise ValueError("the attempt's generation budget is exhausted")
        return reply, {"generated_tokens": generated, "prompt_tokens": prompt_tokens, "cached_tokens": 0,
                       "finish": "eos"}


class FixtureGenerator:
    """Scripted replies for CPU/offline gates. Every worker-visible prompt is retained for leak audits."""

    backend = "offline-fixture"

    def __init__(self, replies: Sequence[str | dict]):
        self.script = [r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in replies]
        self.replies = iter(self.script)
        self.prompts: list[str] = []

    def preflight(self, profile: TrustedProfile) -> None:
        if profile.backend != self.backend:
            raise PolicyRefusal("offline fixture generator cannot serve a live profile")

    @contextmanager
    def session(self, attempt: Path, deadline: float) -> Iterator[FixtureSession]:
        yield FixtureSession(self)


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


class GatewayGenerator:
    """The real local llama-server gateway, admitted only when binary and model bytes match the trusted profile."""

    backend = "local-gateway"

    def __init__(self, *, llama_server: Path, model: Path, devices: str | None = None, options: Any = None):
        self.llama_server = llama_server
        self.model = model
        self.devices = devices
        self.options = options
        self.profile: TrustedProfile | None = None

    def preflight(self, profile: TrustedProfile) -> None:
        if profile.backend != self.backend:
            raise PolicyRefusal("gateway generator requires a local-gateway profile")
        try:
            runtime, model = _file_digest(self.llama_server), _file_digest(self.model)
        except OSError as exc:
            raise PolicyRefusal(f"gateway inputs are unreadable: {exc}") from exc
        if runtime != profile.runtime_digest:
            raise PolicyRefusal("llama-server binary does not match the trusted runtime digest")
        if model != profile.model_digest:
            raise PolicyRefusal("model file does not match the trusted model digest")
        self.profile = profile

    @contextmanager
    def session(self, attempt: Path, deadline: float) -> Iterator[Any]:
        from ..adapters.local_llama import SingleCudaOptions, local_completion

        if self.profile is None:
            raise RuntimeError("gateway generator was not preflighted")
        options = self.options if self.options is not None else SingleCudaOptions()
        with local_completion(binary=self.llama_server, model=self.model, strategy=self.profile.strategy,
                              devices=self.devices, out=attempt, deadline=deadline, options=options) as session:
            yield session


# ----------------------------------------------------------------------------------------------- receipts
class ReceiptUsage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    wall_ms: int = Field(ge=0)
    attempts: int = Field(ge=0, le=2)
    evaluated_prompt_tokens: int | None
    generation_tokens: int | None


class LeafReceipt(BaseModel):
    """Concise, digest-sealed result for the frontier caller. Contains no sealed definitions or diagnostics."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    receipt_version: Literal[1] = RECEIPT_VERSION
    run_id: str
    caller: str
    terminal: Literal["accepted", "handed_back"]
    disposition: Literal["ACCEPTED", "REJECTED", "INCOMPLETE"]
    escalation_reason: str | None
    detail: str
    phases: list[str]
    profile_id: str | None
    profile_fingerprint: str | None
    admission: dict[str, Any]
    budget: dict[str, Any] | None
    contract_fingerprint: str
    public_plan_fingerprint: str
    sealed_plan_fingerprint: str
    base_commit: str | None
    candidate_commit: str | None
    candidate_identity: CandidateIdentity | None
    candidate_binding: str | None
    patch: str | None
    patch_sha256: str | None
    patch_truncated: bool
    failed_public_rules: list[str]
    public_diagnostics: dict[str, str]
    failed_predicates: list[str]
    failure_tags: list[str]
    sealed_evidence_digest: str | None
    usage: ReceiptUsage
    receipt_digest: str = ""

    def body_digest(self) -> str:
        body = self.model_dump(mode="json", exclude={"receipt_digest"})
        return content_digest(canonical_json(body).encode())

    def sealed(self) -> LeafReceipt:
        return self.model_copy(update={"receipt_digest": self.body_digest()})


@dataclass(frozen=True)
class LeafRequest:
    run_id: str
    task: LocalTask
    plan: VerificationPlan
    profile_id: str
    caller: str = "frontier"
    task_family: str = "general"
    slot_owner: str = "long-haul-leaf"
    mode: str = "auto"
    vessel_snapshot: str | None = None
    baseline: FrontierBaseline | None = None
    frontier_spec_tokens: int | None = None
    frontier_spec_usd: float | None = None
    review_worktree: bool = False


@dataclass
class _Attempt:
    index: int
    started: float
    proposal: Any = None
    route: dict = field(default_factory=dict)
    core_tokens: int | None = None
    evidence_tokens: int | None = None
    commit: str | None = None
    patch: bytes | None = None
    public: PublicReport | None = None
    tags: list[str] = field(default_factory=list)
    independent: str = "NOT_RUN"
    ended: float | None = None
    emitted: bool = False

    def tokens(self, key: str) -> int | None:
        calls = self.route.get("calls") or []
        values = [call.get(key) for call in calls]
        if not calls or any(not isinstance(v, int) for v in values):
            return None
        return sum(values)


def _json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def _packet_text(context: TaskContext) -> str:
    return "\n".join([context.specification, *(s.label + "\n" + s.text for s in [*context.core, *context.evidence]),
                      *context.research])


# ------------------------------------------------------------------------------------------------ runner
class _RunnerOptions(TypedDict, total=False):
    emitter: LeafSignalEmitter | None
    clock: Callable[[], float]


class LeafRunner:
    def __init__(self, git: LocalGit, *, registry: ProfileRegistry, admission_hook: AdmissionHook | None,
                 generator: FixtureGenerator | GatewayGenerator, check_runner: CheckRunner,
                 **options: Unpack[_RunnerOptions]):
        self.git = git
        self.registry = registry
        self.admission_hook = admission_hook
        self.generator = generator
        self.check_runner = check_runner
        self.emitter = options.get("emitter")
        self.clock = options.get("clock", time.monotonic)

    # -- state ------------------------------------------------------------------------------------------
    def _to(self, phase: LeafPhase) -> None:
        if phase not in TRANSITIONS[self.phase]:
            raise IllegalTransition(f"{self.phase.value} -> {phase.value}")
        self.phase = phase
        self.phases.append(phase.value)

    def _remaining(self) -> float:
        return self.deadline - self.clock()

    def _require_time(self, what: str) -> None:
        if self._remaining() <= 0:
            raise _HandBack(TerminalFacts(budget_exhausted=True), ["timeout"], f"wall budget expired before {what}")

    # -- run --------------------------------------------------------------------------------------------
    def _begin(self, request: LeafRequest, out: Path) -> None:
        if out.exists() and any(out.iterdir()):
            raise ValueError("leaf output directory must be new or empty")
        out.mkdir(parents=True, exist_ok=True)
        self.phase, self.phases = P.ADMIT, [P.ADMIT.value]
        self.started = self.clock()
        self.deadline = self.started + request.task.contract.budget.wall_seconds
        self.attempts: list[_Attempt] = []
        self.profile: TrustedProfile | None = None
        self.budget: LeafBudget | None = None
        self.admission: dict[str, Any] = {}
        self.base: str | None = None
        self.identity: CandidateIdentity | None = None
        self.grade: SealedGrade | None = None
        _json(out / "task.json", request.task.model_dump(mode="json"))
        _json(out / "plan-public.json", {"public_plan_fingerprint": request.plan.public_fingerprint(),
                                         "checks": request.plan.worker_projection()})

    def _attempt_until_public_pass(self, request: LeafRequest, entries: dict, context: TaskContext, out: Path) -> _Attempt:
        """Generate, validate and publicly check attempts (with bounded repair) until one passes."""
        initial = context
        mode = request.mode
        while True:
            attempt = _Attempt(index=len(self.attempts) + 1, started=self.clock())
            self.attempts.append(attempt)
            self._generate(request, attempt, context, mode, out)
            self._to(P.VALIDATE_EDIT)
            self._validate_edit(request, attempt, entries, out)
            self._to(P.PUBLIC_CHECKS)
            self._public(request, attempt, out)
            if attempt.public.state in {"PASS", "SKIPPED"}:
                return attempt
            if attempt.public.state == "UNKNOWN":
                raise _HandBack(TerminalFacts(verifier_unavailable=True), attempt.public.failure_tags,
                                "public checks could not decide")
            feedback = attempt.public.repair_feedback()
            if not may_repair(attempt=attempt.index, budget=self.budget, public_state=attempt.public.state,
                              has_public_diagnostics=bool(feedback.strip()), seconds_left=self._remaining()):
                raise _HandBack(TerminalFacts(budget_exhausted=True), attempt.public.failure_tags,
                                "public checks failed and no repair remains")
            self._to(P.REPAIR)
            attempt.ended = self.clock()
            context = self._repair_context(request, initial, attempt, feedback)
            self._emit_attempt(request, attempt, escalated=False)
            mode = "auto"

    def run(self, request: LeafRequest, out: Path) -> LeafReceipt:
        out = out.resolve()
        self._begin(request, out)
        try:
            self._admit(request)
            entries = self._freeze_base(request)
            context = self._pack(request, entries)
            attempt = self._attempt_until_public_pass(request, entries, context, out)
            self._to(P.FREEZE_CANDIDATE)
            self._freeze_candidate(request, attempt, out)
            self._to(P.INDEPENDENT_GRADING)
            self._grade(request, attempt, out)
            facts = TerminalFacts(acceptance=self.grade.disposition.value)
            reason = escalation_reason(facts)
            if reason is not None:
                raise _HandBack(facts, self.grade.failure_tags, "sealed acceptance did not pass")
            self._to(P.ACCEPTED)
            if request.review_worktree:
                self.git.review_worktree(attempt.commit, out / "worktree")
            return self._finish(request, out, None, [], "accepted by sealed grading")
        except _HandBack as stop:
            if self.phase not in {P.ACCEPTED, P.HANDED_BACK}:
                self._to(P.HANDED_BACK)
            reason = escalation_reason(stop.facts)
            return self._finish(request, out, reason, stop.tags, stop.detail, facts=stop.facts)

    # -- phases -----------------------------------------------------------------------------------------
    def _admit(self, request: LeafRequest) -> None:
        contract = request.task.contract
        try:
            if contract.repository_work is not None or contract.flash_execution is not None:
                raise PolicyRefusal("leaves accept local work contracts with locally defined checks only")
            self.profile = self.registry.get(request.profile_id)
            self.generator.preflight(self.profile)
            self.budget = effective_budget(contract, self.profile, output_reserve=request.task.output_reserve)
            self.deadline = self.started + self.budget.wall_seconds
            decision = admit(admission_request(request.run_id, self.profile, self.budget,
                                               slot_owner=request.slot_owner), self.admission_hook)
            self.admission = decision.model_dump(mode="json")
            if not decision.admitted:
                raise PolicyRefusal(decision.reason)
        except PolicyRefusal as refusal:
            self.admission = self.admission or {"admitted": False, "reason": refusal.reason}
            raise _HandBack(TerminalFacts(policy_refused=True), [], refusal.reason) from refusal
        self._to(P.FREEZE_BASE)

    def _freeze_base(self, request: LeafRequest) -> dict:
        contract = request.task.contract
        try:
            self.base = self.git.require_commit(request.task.revision)
        except ValueError as exc:
            raise _HandBack(TerminalFacts(candidate_stale=True), [], str(exc)) from exc
        entries = {path: (mode, oid) for path, mode, oid in self.git.entries(self.base)}
        try:
            request.plan.bind(contract)
            validate_plan_programs(request.plan, contract, entries)
        except ValueError as exc:
            raise _HandBack(TerminalFacts(policy_refused=True), [], str(exc)) from exc
        self._to(P.PACK_CONTEXT)
        return entries

    def _pack(self, request: LeafRequest, entries: dict) -> TaskContext:
        try:
            context = _task_context(self.git, request.task, entries)
        except ValueError as exc:
            raise _HandBack(TerminalFacts(policy_refused=True), [], str(exc)) from exc
        public = request.plan.worker_projection()
        if public:
            context = replace(context, specification=context.specification + "\nPublic checks:\n" +
                              "\n".join(f"- {c['check_id']}: {c['description']}" for c in public))
        try:
            assert_no_sealed_leak(_packet_text(context), request.plan)
        except SealedLeak as exc:
            raise _HandBack(TerminalFacts(policy_refused=True), [], "worker packet would expose sealed checks") from exc
        self._to(P.GENERATE)
        return context

    def _generate(self, request: LeafRequest, attempt: _Attempt, context: TaskContext, mode: str, out: Path) -> None:
        if self.phase is not P.GENERATE:
            self._to(P.GENERATE)
        self._require_time("generation")
        directory = out / f"attempt-{attempt.index}"
        directory.mkdir()
        try:
            with self.generator.session(directory, self.deadline) as session:
                core = session.prepare(context.messages([]))[1]
                attempt.core_tokens = core
                if context.evidence:
                    attempt.evidence_tokens = max(0, session.prepare(context.messages(context.evidence))[1] - core)
                else:
                    attempt.evidence_tokens = 0
                attempt.proposal, attempt.route = implement(
                    session, context, mode=mode, reserve=self.budget.output_reserve,
                    max_tokens=self.budget.max_tokens_per_attempt)
        except json.JSONDecodeError as exc:
            attempt.tags = ["delivery"]
            raise _HandBack(TerminalFacts(edit_ambiguous=True), ["delivery"], f"unparsable proposal: {exc.msg}") from exc
        except ValueError as exc:
            message = str(exc)
            if "budget" in message or "exhausted" in message:
                attempt.tags = ["resource"]
                raise _HandBack(TerminalFacts(budget_exhausted=True), ["resource"], message) from exc
            attempt.tags = ["delivery"]
            raise _HandBack(TerminalFacts(edit_ambiguous=True), ["delivery"], message) from exc
        except (RuntimeError, OSError) as exc:
            attempt.tags = ["infrastructure"]
            raise _HandBack(TerminalFacts(infrastructure_failed=True), ["infrastructure"], str(exc)) from exc
        finally:
            attempt.ended = self.clock()
        _json(directory / "proposal.json", attempt.proposal)
        _json(directory / "route.json", attempt.route)

    def _validate_edit(self, request: LeafRequest, attempt: _Attempt, entries: dict, out: Path) -> None:
        contract = request.task.contract
        directory = out / f"attempt-{attempt.index}"
        try:
            replacements = _replacements(self.git, contract, entries, attempt.proposal)
        except (ValueError, ValidationError) as exc:
            tag = "scope" if "out of scope" in str(exc) or "overwrite a tracked path" in str(exc) else "delivery"
            attempt.tags = [tag]
            raise _HandBack(TerminalFacts(edit_ambiguous=True), [tag], str(exc).splitlines()[0]) from exc
        commit = self.git.commit(self.base, replacements, directory / "candidate.index")
        if self.git.changed(self.base, commit) != replacements.keys():
            attempt.tags = ["scope"]
            raise _HandBack(TerminalFacts(edit_ambiguous=True), ["scope"], "Git commit differs from the exact edits")
        attempt.commit = commit
        attempt.patch = self.git.run("diff", "--binary", "--no-ext-diff", "--no-textconv", self.base, commit)
        (directory / "candidate.patch").write_bytes(attempt.patch)

    def _public(self, request: LeafRequest, attempt: _Attempt, out: Path) -> None:
        self._require_time("public checks")
        with tempfile.TemporaryDirectory(prefix="leaf-public-") as directory:
            arena = Path(directory)
            candidate = arena / "candidate"
            candidate.mkdir()
            self.git.materialize(attempt.commit, candidate)
            attempt.public = run_public_checks(request.plan, candidate, arena, self.check_runner, deadline=self.deadline)
        attempt.tags = attempt.public.failure_tags
        _json(out / f"attempt-{attempt.index}" / "public.json", attempt.public.model_dump(mode="json"))

    def _repair_context(self, request: LeafRequest, initial: TaskContext, attempt: _Attempt, feedback: str) -> TaskContext:
        context = replace(initial,
                          specification=initial.specification + "\n\nPublic check diagnostics for the previous candidate:\n"
                          + feedback,
                          core=[*initial.core, Source("previous candidate edit",
                                                      json.dumps(attempt.proposal, ensure_ascii=False))],
                          research=[])
        try:
            assert_no_sealed_leak(_packet_text(context), request.plan, public=attempt.public)
        except SealedLeak as exc:
            raise _HandBack(TerminalFacts(policy_refused=True), [], "repair packet would expose sealed checks") from exc
        return context

    def _freeze_candidate(self, request: LeafRequest, attempt: _Attempt, out: Path) -> None:
        try:
            identity = freeze_candidate(self.git, base=self.base, commit=attempt.commit, contract=request.task.contract,
                                        plan=request.plan)
            check_identity(identity, contract=request.task.contract, plan=request.plan, base=self.base,
                           observed_tree=attempt.public.tree_sha256)
        except CandidateRejected as exc:
            attempt.tags = merge_tags(attempt.tags, ["infrastructure"])
            raise _HandBack(TerminalFacts(candidate_stale=True), attempt.tags, str(exc)) from exc
        self.identity = identity
        _json(out / "candidate.json", {"identity": identity.model_dump(mode="json"), "binding": identity.binding})

    def _grade(self, request: LeafRequest, attempt: _Attempt, out: Path) -> None:
        try:
            self.grade = grade_sealed(self.git, self.identity, request.task.contract, request.plan, self.check_runner,
                                      deadline=self.deadline, base=self.base)
        except CandidateRejected as exc:
            attempt.independent = "UNKNOWN"
            raise _HandBack(TerminalFacts(candidate_stale=True), ["infrastructure"], str(exc)) from exc
        attempt.independent = {"ACCEPTED": "PASS", "REJECTED": "FAIL"}.get(self.grade.disposition.value, "UNKNOWN")
        attempt.tags = merge_tags(attempt.tags, self.grade.failure_tags)
        sealed = out / "sealed"
        sealed.mkdir()
        # Owner-side only: sealed diagnostics stay here and never enter prompts or receipts.
        _json(sealed / "grade.json", {"summary": self.grade.summary(),
                                      "evaluation": self.grade.evaluation.model_dump(mode="json"),
                                      "private_diagnostics": self.grade.private_diagnostics})

    # -- terminal ---------------------------------------------------------------------------------------
    def _final_disposition(self, reason: EscalationReason | None, facts: TerminalFacts | None,
                           last: _Attempt | None) -> str:
        if self.grade is not None and reason is None:
            disposition = WorkDisposition.ACCEPTED.value
        elif self.grade is not None:
            disposition = self.grade.disposition.value
        elif facts is not None and (facts.budget_exhausted or facts.edit_ambiguous) and last and last.public                 and last.public.state == "FAIL":
            disposition = WorkDisposition.REJECTED.value
        else:
            disposition = WorkDisposition.INCOMPLETE.value
        if reason is not None and disposition == WorkDisposition.ACCEPTED.value:
            disposition = WorkDisposition.INCOMPLETE.value
        return disposition

    def _receipt_usage(self) -> ReceiptUsage:
        generation = [a.tokens("generated_tokens") for a in self.attempts]
        evaluated = [a.tokens("input_tokens") for a in self.attempts]
        return ReceiptUsage(
            wall_ms=int(max(0.0, self.clock() - self.started) * 1000), attempts=len(self.attempts),
            evaluated_prompt_tokens=None if not evaluated or None in evaluated else sum(evaluated),
            generation_tokens=None if not generation or None in generation else sum(generation))

    def _profile_fields(self) -> dict[str, Any]:
        return {"profile_id": None if self.profile is None else self.profile.profile_id,
                "profile_fingerprint": None if self.profile is None else self.profile.fingerprint(),
                "admission": self.admission, "budget": None if self.budget is None else self.budget.as_dict()}

    def _candidate_fields(self, last: _Attempt | None) -> dict[str, Any]:
        patch = last.patch if last is not None else None
        public = last.public if last is not None else None
        return {
            "candidate_commit": None if last is None else last.commit,
            "candidate_identity": self.identity,
            "candidate_binding": None if self.identity is None else self.identity.binding,
            "patch": None if patch is None else patch[:PATCH_LIMIT].decode("utf-8", errors="replace"),
            "patch_sha256": None if patch is None else content_digest(patch),
            "patch_truncated": bool(patch is not None and len(patch) > PATCH_LIMIT),
            "failed_public_rules": [] if public is None else public.failed_rules,
            "public_diagnostics": {} if public is None else {o.check_id: o.diagnostic for o in public.observations
                                                             if o.state.value == "FAIL"},
            "failed_predicates": [] if self.grade is None else self.grade.failed_predicates,
            "sealed_evidence_digest": None if self.grade is None else self.grade.evidence_digest(),
        }

    def _finish(self, request: LeafRequest, out: Path, reason: EscalationReason | None, tags: Sequence[str],
                detail: str, *, facts: TerminalFacts | None = None) -> LeafReceipt:
        contract = request.task.contract
        last = self.attempts[-1] if self.attempts else None
        receipt = LeafReceipt(
            run_id=request.run_id, caller=request.caller,
            terminal="accepted" if reason is None else "handed_back",
            disposition=self._final_disposition(reason, facts, last),
            escalation_reason=None if reason is None else reason.value, detail=detail[:2000],
            phases=list(self.phases), **self._profile_fields(),
            contract_fingerprint=work_contract_fingerprint(contract),
            public_plan_fingerprint=request.plan.public_fingerprint(),
            sealed_plan_fingerprint=request.plan.sealed_fingerprint(),
            base_commit=self.base, **self._candidate_fields(last),
            failure_tags=merge_tags(tags, [] if last is None else last.tags),
            usage=self._receipt_usage(),
        ).sealed()
        _json(out / "receipt.json", receipt.model_dump(mode="json"))
        if last is not None and not last.emitted:
            last.ended = self.clock()
            self._emit_attempt(request, last, escalated=reason is not None)
        self._emit_outcome(request, receipt)
        return receipt

    # -- signals ----------------------------------------------------------------------------------------
    def _emit_attempt(self, request: LeafRequest, attempt: _Attempt, *, escalated: bool) -> None:
        attempt.emitted = True
        if self.emitter is None or self.profile is None:
            return
        contract = request.task.contract
        tree = attempt.public.tree_sha256 if attempt.public is not None else None
        evidence = content_digest(canonical_json({
            "proposal": attempt.proposal, "route": attempt.route,
            "patch": None if attempt.patch is None else content_digest(attempt.patch),
            "public": None if attempt.public is None else attempt.public.model_dump(mode="json"),
            "independent": attempt.independent,
            "sealed": None if self.grade is None or attempt is not self.attempts[-1] else self.grade.evidence_digest(),
        }).encode())
        summary = AttemptSummary.model_validate({
            "signal_version": 1, "kind": "attempt_summary", "run_id": request.run_id,
            "attempt_id": f"{request.run_id}-{attempt.index}",
            "contract_fingerprint": work_contract_fingerprint(contract), "candidate_fingerprint": tree,
            "task": {"family": request.task_family, "files": len(contract.allowed_paths),
                     "context_mode": attempt.route.get("mode", "unknown") if attempt.route else "unknown",
                     "core_tokens": attempt.core_tokens, "evidence_tokens": attempt.evidence_tokens},
            "execution": {"model_digest": self.profile.model_digest, "runtime_digest": self.profile.runtime_digest,
                          "profile": self.profile.profile_id, "vessel_snapshot": request.vessel_snapshot,
                          "protocol_digest": self.profile.protocol_digest},
            "verification": {"pass": attempt.index,
                             "public": attempt.public.state if attempt.public is not None else "UNKNOWN",
                             "independent": attempt.independent, "failure_tags": merge_tags(attempt.tags),
                             "stop_mode": "off", "triggered": False, "post_trigger_requests": None,
                             "escalated": escalated},
            "usage": {"wall_ms": int(max(0.0, (attempt.ended or self.clock()) - attempt.started) * 1000),
                      "evaluated_prompt_tokens": attempt.tokens("input_tokens"),
                      "cached_prompt_tokens": attempt.tokens("cached_tokens"),
                      "generation_tokens": attempt.tokens("generated_tokens"),
                      "peak_vram_mib_by_device": [], "incremental_energy_wh": None},
            "counterfactual": UNKNOWN_COUNTERFACTUAL.model_dump(mode="json"),
            "evidence_digest": evidence,
        })
        self.emitter.emit(summary)

    def _emit_outcome(self, request: LeafRequest, receipt: LeafReceipt) -> None:
        if self.emitter is None:
            return

        def outcome(attempt: _Attempt | None) -> dict[str, str] | None:
            if attempt is None:
                return None
            return {"public": attempt.public.state if attempt.public is not None else "UNKNOWN",
                    "independent": attempt.independent}

        escalated = receipt.terminal == "handed_back"
        # An accepted leaf's frontier cost is the specification (and any review) cost; an escalation's is pending.
        savings = (counterfactual(request.baseline, actual_frontier_tokens=request.frontier_spec_tokens,
                                  actual_frontier_usd=request.frontier_spec_usd) if not escalated
                   else counterfactual(request.baseline, actual_frontier_tokens=None, actual_frontier_usd=None))
        first = self.attempts[0] if self.attempts else None
        signal = LeafOutcome.model_validate({
            "signal_version": 1, "kind": "leaf_outcome", "run_id": request.run_id,
            "contract_fingerprint": receipt.contract_fingerprint,
            "candidate_fingerprint": None if receipt.candidate_identity is None else receipt.candidate_identity.tree_sha256,
            "first_pass": outcome(first) or {"public": "NOT_RUN", "independent": "NOT_RUN"},
            "repair": outcome(self.attempts[1]) if len(self.attempts) > 1 else None,
            "final": {"disposition": receipt.disposition, "terminal": receipt.terminal,
                      "failure_tags": receipt.failure_tags, "receipt_digest": receipt.receipt_digest},
            "escalation": {"escalated": escalated, "reason": receipt.escalation_reason,
                           "caller": request.caller if escalated else None,
                           "eventual_outcome": "pending" if escalated else "not_applicable"},
            "usage": {"wall_ms": receipt.usage.wall_ms, "attempts": receipt.usage.attempts,
                      "generation_tokens": receipt.usage.generation_tokens},
            "counterfactual": savings.model_dump(mode="json"),
            "evidence_digest": content_digest(canonical_json({"receipt": receipt.receipt_digest,
                                                              "sealed": receipt.sealed_evidence_digest}).encode()),
        })
        self.emitter.emit(signal)


class _ResolutionFacts(TypedDict):
    """What the frontier caller actually spent, the baseline it is compared against, and its evidence."""

    frontier_tokens: int | None
    frontier_usd: float | None
    baseline: FrontierBaseline | None
    evidence: bytes


def record_resolution(emitter: LeafSignalEmitter, *, run_id: str, caller: str,
                      eventual_outcome: Literal["frontier_accepted", "frontier_rejected", "abandoned"],
                      **facts: Unpack[_ResolutionFacts]) -> None:
    """Record the frontier caller's eventual outcome for a handed-back leaf (fallback provenance)."""
    frontier_tokens, frontier_usd = facts["frontier_tokens"], facts["frontier_usd"]
    baseline, evidence = facts["baseline"], facts["evidence"]
    emitter.emit(EscalationResolution.model_validate({
        "signal_version": 1, "kind": "escalation_resolution", "run_id": run_id, "caller": caller,
        "eventual_outcome": eventual_outcome, "frontier_tokens": frontier_tokens, "frontier_usd": frontier_usd,
        "counterfactual": counterfactual(baseline, actual_frontier_tokens=frontier_tokens,
                                         actual_frontier_usd=frontier_usd).model_dump(mode="json"),
        "evidence_digest": content_digest(evidence),
    }))


# ------------------------------------------------------------------------------------------- verification
@dataclass
class ReceiptVerification:
    ok: bool
    receipt_digest: str | None
    checks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "receipt_digest": self.receipt_digest, "checks": self.checks, "errors": self.errors}


def _gate(result: ReceiptVerification, ok: bool, name: str, error: str) -> None:
    (result.checks if ok else result.errors).append(name if ok else error)


def _verify_identity(result: ReceiptVerification, receipt: LeafReceipt, task: LocalTask,
                     plan: VerificationPlan | None, expected_base: str | None) -> None:
    identity = receipt.candidate_identity
    if receipt.terminal == "accepted":
        _gate(result, identity is not None and receipt.sealed_evidence_digest is not None
              and not receipt.failed_predicates,
              "acceptance-evidence", "accepted receipt lacks a frozen candidate and sealed evidence")
    if identity is None:
        return
    _gate(result, identity.binding == receipt.candidate_binding and identity.candidate_commit == receipt.candidate_commit
          and identity.base_commit == receipt.base_commit
          and identity.contract_fingerprint == receipt.contract_fingerprint
          and (identity.public_plan_fingerprint, identity.sealed_plan_fingerprint)
          == (receipt.public_plan_fingerprint, receipt.sealed_plan_fingerprint),
          "identity-binding", "candidate identity does not match receipt bindings")
    if plan is not None:
        try:
            check_identity(identity, contract=task.contract, plan=plan, base=expected_base)
            result.checks.append("identity-current")
        except CandidateRejected as exc:
            result.errors.append(str(exc))


def _verify_candidate(result: ReceiptVerification, receipt: LeafReceipt, git: LocalGit) -> None:
    identity = receipt.candidate_identity
    try:
        parents = git.run("rev-list", "--parents", "-n", "1", receipt.candidate_commit).decode().split()
        _gate(result, parents[1:] == [receipt.base_commit], "candidate-parent",
              "stale candidate: parent is not the base")
        patch = git.run("diff", "--binary", "--no-ext-diff", "--no-textconv", receipt.base_commit,
                        receipt.candidate_commit)
        _gate(result, content_digest(patch) == receipt.patch_sha256, "patch-digest",
              "patch differs from the candidate")
        if identity is not None:
            _gate(result, commit_digest(git, receipt.candidate_commit) == identity.tree_sha256, "candidate-tree",
                  "mutated candidate: tree digest differs")
    except ValueError as exc:
        result.errors.append(f"candidate unavailable: {exc}")


def _verify_event_history(result: ReceiptVerification, receipt: LeafReceipt, store: EventStore, anchor: Any) -> None:
    identity = receipt.candidate_identity
    try:
        signals = replay_signals(store, anchor=anchor)
        outcomes = [s for s in signals if isinstance(s, LeafOutcome) and s.run_id == receipt.run_id]
        _gate(result, len(outcomes) == 1 and outcomes[0].final.receipt_digest == receipt.receipt_digest
              and outcomes[0].final.disposition == receipt.disposition
              and outcomes[0].candidate_fingerprint == (None if identity is None else identity.tree_sha256),
              "event-history", "receipt is not the recorded leaf outcome")
    except (ReplayError, ValueError) as exc:
        result.errors.append(f"event history rejected: {exc}")


def verify_run(run_dir: Path, *, git: LocalGit | None = None, plan: VerificationPlan | None = None,
               expected_base: str | None = None, store: EventStore | None = None,
               anchor: Any = None) -> ReceiptVerification:
    """Independently re-derive every receipt claim. Any mismatch fails closed with a named reason."""
    result = ReceiptVerification(ok=False, receipt_digest=None)
    try:
        receipt = LeafReceipt.model_validate_json((run_dir / "receipt.json").read_bytes())
        task = LocalTask.model_validate_json((run_dir / "task.json").read_bytes())
    except (OSError, ValidationError, ValueError) as exc:
        result.errors.append(f"unreadable receipt: {type(exc).__name__}")
        return result
    result.receipt_digest = receipt.receipt_digest

    _gate(result, receipt.body_digest() == receipt.receipt_digest, "receipt-digest",
          "mutated receipt: digest mismatch")
    _gate(result, work_contract_fingerprint(task.contract) == receipt.contract_fingerprint, "contract-binding",
          "stale receipt: contract fingerprint differs from the run's task")
    if expected_base is not None:
        _gate(result, receipt.base_commit == expected_base, "base-current", "stale receipt: base revision moved")
    if plan is not None:
        _gate(result, (plan.public_fingerprint(), plan.sealed_fingerprint()) ==
              (receipt.public_plan_fingerprint, receipt.sealed_plan_fingerprint), "plan-binding",
              "stale receipt: check plan changed")
    accepted = receipt.terminal == "accepted"
    _gate(result, accepted == (receipt.disposition == "ACCEPTED") and accepted == (receipt.escalation_reason is None),
          "terminal-consistency", "inconsistent terminal, disposition and escalation")
    _verify_identity(result, receipt, task, plan, expected_base)
    if git is not None and receipt.candidate_commit is not None:
        _verify_candidate(result, receipt, git)
    if store is not None:
        _verify_event_history(result, receipt, store, anchor)
    result.ok = not result.errors
    return result
