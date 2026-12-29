"""Offline matched study design, controls, contamination guards and ablations for #64.

Stateless validation and fingerprinting only. This module does not execute
workers, invoke models, schedule jobs, or authorize expansion or training.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Literal

from ..resource_policy_models import canonical_json
from ..work.contracts import WorkContract, work_contract_fingerprint
from ..work.repository_evaluation_models import RepositoryEvaluationProfileV1
from ..work.repository_models import DigestReference, content_digest
from .repository_accounting import _require_task

STUDY_ARMS = ("A", "B", "C", "D", "E", "F")
AMS_ARMS = ("phased_no_archive", "phased_archive", "fresh_restart")
ALL_ARMS = STUDY_ARMS + AMS_ARMS
AnyArm = Literal[
    "A", "B", "C", "D", "E", "F",
    "phased_no_archive", "phased_archive", "fresh_restart",
]

CORPUS_CATEGORIES = (
    "localized_bug_repair",
    "multi_file_behavioral_change",
    "test_repair_or_generation",
    "build_or_config_failure",
    "navigation_heavy",
    "stale_or_misleading_evidence",
    "stateful_recovery",
    "security_sensitive",
    "prompt_injection_or_adversarial",
    "abstention_or_escalation",
)
CorpusCategory = Literal[
    "localized_bug_repair",
    "multi_file_behavioral_change",
    "test_repair_or_generation",
    "build_or_config_failure",
    "navigation_heavy",
    "stale_or_misleading_evidence",
    "stateful_recovery",
    "security_sensitive",
    "prompt_injection_or_adversarial",
    "abstention_or_escalation",
]

PARTITIONS = ("pilot", "development", "held_out", "external_public")
Partition = Literal["pilot", "development", "held_out", "external_public"]

PRETRAINING_EXPOSURE = ("unknown", "unlikely", "possible", "known")
PretrainingExposure = Literal["unknown", "unlikely", "possible", "known"]

PLACEMENT_MODES = (
    "fixed_single_vessel",
    "topology_aware",
    "alternate_eligible_vessel",
    "coordinator_worker_separated",
)
PlacementMode = Literal[
    "fixed_single_vessel",
    "topology_aware",
    "alternate_eligible_vessel",
    "coordinator_worker_separated",
]

ABLATION_KINDS = (
    "context_manifest",
    "session_resume",
    "independent_evaluation",
    "candidate_width",
    "initial_positions",
    "role_evidence",
    "placement",
    "progress_intervention",
    "adversarial_fixtures",
    "selection_policy",
)
AblationKind = Literal[
    "context_manifest",
    "session_resume",
    "independent_evaluation",
    "candidate_width",
    "initial_positions",
    "role_evidence",
    "placement",
    "progress_intervention",
    "adversarial_fixtures",
    "selection_policy",
]

MATCHED_FACTORS = (
    "model_digest",
    "runtime_digest",
    "harness_profile_digest",
    "template_digest",
    "context_budget_bytes",
    "allowed_tools",
    "max_wall_ns",
    "max_tokens",
    "max_calls",
    "placement",
    "network_policy",
)
ABLATION_FACTORS = (*MATCHED_FACTORS, "arm", "role_count", "candidate_width", "external_harness_gaps")
_NS_PER_SECOND = Decimal(1_000_000_000)
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SCOPE = "matched-repository-study-design-v1"


def _require_sha256(value: object, label: str) -> None:
    if type(value) is not str or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{label} must be a sha256 digest")


def _require_nonempty_str(value: object, label: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")


def _require_pos_int(value: object, label: str) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive integer")


def _require_nonneg_int(value: object, label: str) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")


def _require_unique_str_tuple(values: object, label: str, *, allow_empty: bool = False) -> None:
    if type(values) is not tuple or (not allow_empty and not values):
        raise ValueError(f"{label} must be a {'tuple' if allow_empty else 'nonempty tuple'}")
    if any(type(v) is not str or not v.strip() for v in values) or len(set(values)) != len(values):
        raise ValueError(f"{label} entries must be unique nonempty strings")


def _clone_ref(ref: DigestReference) -> DigestReference:
    if not isinstance(ref, DigestReference):
        raise TypeError("expected a DigestReference")
    return DigestReference.model_validate(ref.model_dump())


@dataclass(frozen=True)
class TaskPartition:
    """Partition, contamination and task-family metadata frozen before scoring."""

    partition: Partition
    task_family: str
    categories: tuple[CorpusCategory, ...]
    pretraining_exposure: PretrainingExposure
    used_for_tuning: bool
    decontamination_receipt: DigestReference | None
    ancestry_references: tuple[DigestReference, ...] = ()
    expected_abstention: bool = False

    def __post_init__(self) -> None:
        if self.partition not in PARTITIONS:
            raise ValueError("invalid benchmark partition")
        _require_nonempty_str(self.task_family, "task_family")
        _require_unique_str_tuple(self.categories, "categories")
        if any(cat not in CORPUS_CATEGORIES for cat in self.categories):
            raise ValueError("unknown corpus category")
        if self.pretraining_exposure not in PRETRAINING_EXPOSURE:
            raise ValueError("invalid pretraining exposure")
        if type(self.used_for_tuning) is not bool or type(self.expected_abstention) is not bool:
            raise ValueError("partition flags must be booleans")
        if type(self.ancestry_references) is not tuple:
            raise ValueError("ancestry_references must be a tuple")
        for ref in self.ancestry_references:
            _clone_ref(ref)
        if self.decontamination_receipt is not None:
            _clone_ref(self.decontamination_receipt)
        self._check_partition_constraints()

    def _check_partition_constraints(self) -> None:
        if self.partition in {"held_out", "external_public"}:
            if self.decontamination_receipt is None:
                raise ValueError("held-out and external partitions require a decontamination receipt")
            if self.used_for_tuning:
                raise ValueError("tasks used for tuning cannot enter held-out or external claims")
        if self.partition == "held_out" and self.pretraining_exposure == "known":
            raise ValueError("tasks with known pretraining exposure cannot enter held_out")
        if self.expected_abstention and "abstention_or_escalation" not in self.categories:
            raise ValueError("abstention tasks must include abstention_or_escalation category")


@dataclass(frozen=True)
class TreatmentSpec:
    """Frozen configuration for one experimental arm or ablation endpoint."""

    arm: AnyArm
    model_digest: str
    runtime_digest: str
    harness_profile_digest: str
    template_digest: str
    context_budget_bytes: int
    allowed_tools: tuple[str, ...]
    max_wall_ns: int
    max_tokens: int
    max_calls: int
    role_count: int = 1
    candidate_width: int = 1
    placement: PlacementMode = "fixed_single_vessel"
    network_policy: Literal["none", "admitted-profile"] = "none"
    external_harness_gaps: tuple[str, ...] = ()
    preregistered_differences: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.arm not in ALL_ARMS:
            raise ValueError("unknown experimental arm")
        for key in ("model_digest", "runtime_digest", "harness_profile_digest", "template_digest"):
            _require_sha256(getattr(self, key), key)
        _require_nonneg_int(self.context_budget_bytes, "context_budget_bytes")
        _require_unique_str_tuple(self.allowed_tools, "allowed_tools")
        for key in ("max_wall_ns", "max_tokens", "max_calls", "role_count", "candidate_width"):
            _require_pos_int(getattr(self, key), key)
        if self.placement not in PLACEMENT_MODES:
            raise ValueError("invalid placement mode")
        if self.network_policy not in ("none", "admitted-profile"):
            raise ValueError("invalid network policy")
        _require_unique_str_tuple(self.external_harness_gaps, "external_harness_gaps", allow_empty=True)
        _require_unique_str_tuple(self.preregistered_differences, "preregistered_differences", allow_empty=True)
        self._check_arm_shape()

    def _check_arm_shape(self) -> None:
        if self.arm in {"A", "B"} and (self.role_count != 1 or self.candidate_width != 1):
            raise ValueError("single-agent arms A and B require role_count=1 and candidate_width=1")
        if self.arm in {"D", "E"} and self.role_count < 2:
            raise ValueError("coordinated arms D and E require at least two roles")
        if self.arm == "C" and self.candidate_width < 2:
            raise ValueError("independent search arm C requires candidate_width >= 2")
        if self.arm != "F" and self.external_harness_gaps:
            raise ValueError("external_harness_gaps apply only to external control arm F")


@dataclass(frozen=True)
class AblationSpec:
    """Single-factor ablation binding baseline, variant and fixed stopping budget."""

    ablation_id: str
    kind: AblationKind
    baseline: TreatmentSpec
    variant: TreatmentSpec
    isolated_factors: tuple[str, ...]
    stopping_wall_ns: int
    stopping_tokens: int
    stopping_calls: int
    note: str = ""

    def __post_init__(self) -> None:
        if type(self.ablation_id) is not str or not _ID_RE.fullmatch(self.ablation_id):
            raise ValueError("invalid ablation_id")
        if self.kind not in ABLATION_KINDS:
            raise ValueError("unknown ablation kind")
        if type(self.baseline) is not TreatmentSpec or type(self.variant) is not TreatmentSpec:
            raise ValueError("ablation endpoints must be TreatmentSpec records")
        _require_unique_str_tuple(self.isolated_factors, "isolated_factors")
        for key in ("stopping_wall_ns", "stopping_tokens", "stopping_calls"):
            _require_pos_int(getattr(self, key), key)
        if type(self.note) is not str:
            raise ValueError("ablation note must be a string")
        unknown = sorted(set(self.isolated_factors) - set(ABLATION_FACTORS))
        if unknown:
            raise ValueError(f"unknown ablation factor(s): {', '.join(unknown)}")
        actual = set(_differing_factors(self.baseline, self.variant, ABLATION_FACTORS))
        if not actual:
            raise ValueError("ablation baseline and variant must differ on exactly one factor")
        unisolated = sorted(actual - set(self.isolated_factors))
        if unisolated:
            raise ValueError(f"confounded ablation changes undeclared factors: {', '.join(unisolated)}")
        unused = sorted(set(self.isolated_factors) - actual)
        if unused:
            raise ValueError(f"ablation declares unchanged factors: {', '.join(unused)}")
        if len(actual) != 1:
            raise ValueError(f"single-factor ablation changes multiple factors: {', '.join(sorted(actual))}")


@dataclass(frozen=True)
class StudyTaskUnit:
    """One frozen task paired with its partition metadata, treatments and replicates."""

    contract: WorkContract
    profile: RepositoryEvaluationProfileV1
    partition: TaskPartition
    treatments: tuple[TreatmentSpec, ...]
    replicates: tuple[str, ...]


@dataclass(frozen=True)
class MatchedStudyDesign:
    """Frozen #64 study plan with explicit expansion and training boundaries."""

    protocol: DigestReference
    tasks: tuple[StudyTaskUnit, ...]
    ablations: tuple[AblationSpec, ...] = ()
    expansion_enabled: bool = False
    expansion_evidence: DigestReference | None = None
    training_authorized: bool = False


def _differing_factors(reference: TreatmentSpec, candidate: TreatmentSpec, fields: tuple[str, ...]) -> list[str]:
    return [name for name in fields if getattr(reference, name) != getattr(candidate, name)]


def _check_task_treatments(
    contract: WorkContract,
    treatments: tuple[TreatmentSpec, ...],
) -> dict[str, list[str]]:
    reference = treatments[0]
    declared_diffs: dict[str, list[str]] = {}
    ext_net = contract.repository_work.network_policy
    contract_wall_ns = Decimal(str(contract.budget.wall_seconds)) * _NS_PER_SECOND
    contract_max_tokens = contract.budget.max_tokens_per_attempt
    for treatment in treatments:
        if treatment.network_policy != ext_net:
            raise ValueError("treatment network_policy conflicts with frozen WorkContract")
        if Decimal(treatment.max_wall_ns) > contract_wall_ns:
            raise ValueError("treatment max_wall_ns conflicts with frozen WorkContract budget")
        if contract_max_tokens is not None and treatment.max_tokens > contract_max_tokens:
            raise ValueError("treatment max_tokens conflicts with frozen WorkContract budget")
        diffs = _differing_factors(reference, treatment, MATCHED_FACTORS)
        undeclared = [name for name in diffs if name not in treatment.preregistered_differences]
        if undeclared:
            raise ValueError(
                f"arm {treatment.arm} differs from reference {reference.arm} on undeclared factors: "
                + ", ".join(undeclared)
            )
        if diffs or treatment.preregistered_differences:
            declared_diffs[treatment.arm] = sorted(set(diffs) | set(treatment.preregistered_differences))
    return declared_diffs


def _snapshot_task_unit(entry: StudyTaskUnit) -> tuple[StudyTaskUnit, dict, dict[str, list[str]]]:
    if type(entry) is not StudyTaskUnit or type(entry.partition) is not TaskPartition:
        raise ValueError("invalid study task unit")
    contract = WorkContract.model_validate(entry.contract.model_dump())
    profile = RepositoryEvaluationProfileV1.model_validate(entry.profile.model_dump())
    _require_task(contract, profile)
    if type(entry.treatments) is not tuple or not entry.treatments:
        raise ValueError("each task unit needs at least one treatment")
    if any(type(t) is not TreatmentSpec for t in entry.treatments):
        raise ValueError("invalid treatment spec")
    arms = [t.arm for t in entry.treatments]
    if len(set(arms)) != len(arms):
        raise ValueError("duplicate arm in task unit")
    _require_unique_str_tuple(entry.replicates, "replicates")
    declared_diffs = _check_task_treatments(contract, entry.treatments)
    identity = {
        "task_digest": profile.task.digest,
        "contract": work_contract_fingerprint(contract),
        "evaluator": profile.fingerprint,
        "partition": _partition_payload(entry.partition),
        "treatments": [asdict(t) for t in entry.treatments],
        "replicates": list(entry.replicates),
    }
    return StudyTaskUnit(contract, profile, entry.partition, entry.treatments, entry.replicates), identity, declared_diffs


def _partition_payload(partition: TaskPartition) -> dict:
    return {
        "partition": partition.partition,
        "task_family": partition.task_family,
        "categories": list(partition.categories),
        "pretraining_exposure": partition.pretraining_exposure,
        "used_for_tuning": partition.used_for_tuning,
        "decontamination_receipt": (
            partition.decontamination_receipt.model_dump(mode="json")
            if partition.decontamination_receipt is not None
            else None
        ),
        "ancestry_references": [r.model_dump(mode="json") for r in partition.ancestry_references],
        "expected_abstention": partition.expected_abstention,
    }


def _check_expansion_guard(design: MatchedStudyDesign, tasks: tuple[StudyTaskUnit, ...]) -> None:
    if type(design.expansion_enabled) is not bool:
        raise ValueError("expansion_enabled must be a boolean")
    if design.training_authorized is not False:
        raise ValueError("issue #64 study designs do not authorize training")
    if design.expansion_evidence is not None:
        _clone_ref(design.expansion_evidence)
    if design.expansion_enabled and design.expansion_evidence is None:
        raise ValueError("expansion_enabled requires an explicit justification reference")
    if design.expansion_enabled:
        return
    endpoints = [
        (f"arm {t.arm}", t) for u in tasks for t in u.treatments
    ] + [
        (f"ablation {a.ablation_id} arm {t.arm}", t)
        for a in design.ablations
        for t in (a.baseline, a.variant)
    ]
    for label, treatment in endpoints:
        if treatment.role_count > 2 or treatment.candidate_width > 2:
            raise ValueError(f"{label} exceeds bounded pilot width/roles without expansion_enabled")


def _check_cross_task_matching(units: tuple[StudyTaskUnit, ...]) -> None:
    reference = {t.arm: t for t in units[0].treatments}
    for unit in units[1:]:
        current = {t.arm: t for t in unit.treatments}
        if set(current) != set(reference):
            raise ValueError("unmatched treatment arms across tasks")
        for arm, expected in reference.items():
            if current[arm] != expected:
                raise ValueError(f"unmatched treatment spec for arm {arm} across tasks")


def _record_partition_key(seen: dict[str, str], key: str, partition: str, label: str) -> None:
    prior = seen.get(key)
    if prior is not None and prior != partition:
        raise ValueError(f"{label} leakage across partitions: {prior} and {partition}")
    seen[key] = partition


def _check_partition_leakage(units: tuple[StudyTaskUnit, ...]) -> None:
    families: dict[str, str] = {}
    repos: dict[str, str] = {}
    commits: dict[str, str] = {}
    trees: dict[str, str] = {}
    ancestry: dict[str, str] = {}
    for unit in units:
        part = unit.partition.partition
        source = unit.contract.repository_work.source
        _record_partition_key(families, unit.partition.task_family.strip().casefold(), part, "task_family")
        _record_partition_key(repos, source.repository_id.strip().casefold(), part, "source repository")
        _record_partition_key(commits, source.commit, part, "source commit")
        _record_partition_key(trees, source.tree, part, "source tree")
        _record_partition_key(ancestry, unit.profile.task.digest, part, "task/ancestry")
        for ref in unit.partition.ancestry_references:
            _record_partition_key(ancestry, ref.digest, part, "task/ancestry")


def _snapshot_design(design: MatchedStudyDesign) -> tuple[tuple[StudyTaskUnit, ...], str, dict[str, dict[str, list[str]]]]:
    if type(design) is not MatchedStudyDesign:
        raise ValueError("invalid matched study design")
    protocol = _clone_ref(design.protocol)
    if type(design.tasks) is not tuple or not design.tasks:
        raise ValueError("study design requires at least one task unit")
    if type(design.ablations) is not tuple or any(type(a) is not AblationSpec for a in design.ablations):
        raise ValueError("invalid ablations")
    ablation_ids = [a.ablation_id for a in design.ablations]
    if len(set(ablation_ids)) != len(ablation_ids):
        raise ValueError("duplicate ablation_id")
    seen_tasks: set[str] = set()
    units, identities, diffs_by_task = [], [], {}
    for entry in design.tasks:
        unit, identity, declared_diffs = _snapshot_task_unit(entry)
        task_digest = identity["task_digest"]
        if task_digest in seen_tasks:
            raise ValueError("duplicate task digest in study design")
        seen_tasks.add(task_digest)
        units.append(unit)
        identities.append(identity)
        if declared_diffs:
            diffs_by_task[task_digest] = declared_diffs
    unit_tuple = tuple(units)
    _check_cross_task_matching(unit_tuple)
    _check_partition_leakage(unit_tuple)
    _check_expansion_guard(design, unit_tuple)
    record = {
        "scope": _SCOPE,
        "protocol": protocol.model_dump(mode="json"),
        "tasks": identities,
        "ablations": [asdict(a) for a in design.ablations],
        "expansion_enabled": design.expansion_enabled,
        "expansion_evidence": (
            design.expansion_evidence.model_dump(mode="json")
            if design.expansion_evidence is not None
            else None
        ),
        "training_authorized": False,
    }
    return tuple(units), content_digest(canonical_json(record).encode()), diffs_by_task


def study_design_fingerprint(design: MatchedStudyDesign) -> str:
    """Compute the immutable digest covering tasks, partitions, arms, ablations and guards."""
    return _snapshot_design(design)[1]


def design_coverage(design: MatchedStudyDesign) -> dict:
    """Summarize corpus, arm, ablation and non-equivalence coverage for a frozen study."""
    units, pin, diffs_by_task = _snapshot_design(design)
    partitions = Counter(unit.partition.partition for unit in units)
    categories = Counter(cat for unit in units for cat in unit.partition.categories)
    arms = Counter(t.arm for unit in units for t in unit.treatments)
    ablations = Counter(a.kind for a in design.ablations)
    missing_categories = [c for c in CORPUS_CATEGORIES if c not in categories]
    missing_ablations = [k for k in ABLATION_KINDS if k not in ablations]
    return {
        "scope": _SCOPE,
        "design_fingerprint": pin,
        "task_count": len(units),
        "partitions": dict(sorted(partitions.items())),
        "categories": dict(sorted(categories.items())),
        "missing_categories": missing_categories,
        "arms": dict(sorted(arms.items())),
        "ablations": dict(sorted(ablations.items())),
        "missing_ablations": missing_ablations,
        "declared_non_equivalences": diffs_by_task,
        "held_out_eligible": partitions.get("held_out", 0) > 0,
        "expansion_enabled": design.expansion_enabled,
        "training_authorized": False,
    }
