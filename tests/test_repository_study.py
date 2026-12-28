"""Offline tests for #64 matched study design, controls, partitions and ablations."""
from dataclasses import replace

import pytest
from repository_evaluator_fixture import contract, reference
from test_repository_paired_accounting import make_work

from long_haul.experiments.repository_study import (
    ABLATION_KINDS,
    AMS_ARMS,
    CORPUS_CATEGORIES,
    STUDY_ARMS,
    AblationSpec,
    MatchedStudyDesign,
    StudyTaskUnit,
    TaskPartition,
    TreatmentSpec,
    design_coverage,
    study_design_fingerprint,
)
from long_haul.work.repository_models import content_digest

DIGEST_A = content_digest(b"model-a")
DIGEST_B = content_digest(b"model-b")
RUNTIME = content_digest(b"runtime-1")
HARNESS = content_digest(b"harness-1")
TEMPLATE = content_digest(b"template-1")
PROTOCOL = reference("protocol", b"issue-64-study-v1")
DECONTAM = reference("decontam", b"clean-check-v1")
EXPANSION = reference("expansion", b"pilot-headroom-v1")


def _treatment(arm="A", **overrides):
    defaults = {
        "arm": arm,
        "model_digest": DIGEST_A,
        "runtime_digest": RUNTIME,
        "harness_profile_digest": HARNESS,
        "template_digest": TEMPLATE,
        "context_budget_bytes": 8192,
        "allowed_tools": ("read", "edit"),
        "max_wall_ns": 240_000_000_000,
        "max_tokens": 4096,
        "max_calls": 10,
        "role_count": 2 if arm in {"D", "E"} else 1,
        "candidate_width": 2 if arm == "C" else 1,
    }
    defaults.update(overrides)
    return TreatmentSpec(**defaults)


def _partition(partition="held_out", **overrides):
    defaults = {
        "partition": partition,
        "task_family": "fixture-family",
        "categories": ("localized_bug_repair",),
        "pretraining_exposure": "unlikely",
        "used_for_tuning": False,
        "decontamination_receipt": DECONTAM if partition in {"held_out", "external_public"} else None,
    }
    defaults.update(overrides)
    return TaskPartition(**defaults)


def _unit(monkeypatch, label, *, partition=None, treatments=None, replicates=("r1",)):
    source, _, original = make_work(monkeypatch)
    evaluator = original.model_copy(update={"task": reference(label, label.encode())})
    work = contract(None, source.commit, evaluator)
    return StudyTaskUnit(
        contract=work,
        profile=evaluator,
        partition=partition or _partition(),
        treatments=treatments or tuple(_treatment(arm) for arm in (*STUDY_ARMS, *AMS_ARMS)),
        replicates=replicates,
    )


def _ablation(kind, index=0):
    base = _treatment("B")
    if kind == "context_manifest":
        var = replace(base, context_budget_bytes=2048)
        factors = ("context_budget_bytes",)
    elif kind == "candidate_width":
        base = _treatment("A")
        var = _treatment("C", candidate_width=2)
        factors = ("candidate_width",)
    elif kind == "placement":
        var = replace(base, placement="topology_aware")
        factors = ("placement",)
    elif kind in {"initial_positions", "role_evidence"}:
        base = _treatment("D", role_count=2)
        var = _treatment("E", role_count=2)
        factors = ("protocol",)
    else:
        var = replace(base, template_digest=DIGEST_B)
        factors = ("template_digest",)
    return AblationSpec(
        ablation_id=f"abl-{index}-{kind}",
        kind=kind,
        baseline=base,
        variant=var,
        isolated_factors=factors,
        stopping_wall_ns=240_000_000_000,
        stopping_tokens=4096,
        stopping_calls=10,
    )


def test_full_design_covers_arms_categories_and_ablations(monkeypatch):
    units = tuple(
        _unit(monkeypatch, f"task-{i}", partition=_partition(categories=(cat,)))
        for i, cat in enumerate(CORPUS_CATEGORIES)
    )
    ablations = tuple(_ablation(kind, i) for i, kind in enumerate(ABLATION_KINDS))
    design = MatchedStudyDesign(protocol=PROTOCOL, tasks=units, ablations=ablations)
    pin = study_design_fingerprint(design)
    assert pin.startswith("sha256:")
    cov = design_coverage(design)
    assert cov["task_count"] == len(CORPUS_CATEGORIES)
    assert cov["missing_categories"] == []
    assert cov["missing_ablations"] == []
    assert set(cov["arms"]) == {*STUDY_ARMS, *AMS_ARMS}
    assert cov["held_out_eligible"] is True
    assert cov["expansion_enabled"] is False
    assert cov["training_authorized"] is False
    assert cov["declared_non_equivalences"] == {}


def test_partition_and_contamination_guards():
    with pytest.raises(ValueError, match="decontamination receipt"):
        _partition("held_out", decontamination_receipt=None)
    with pytest.raises(ValueError, match="tuning"):
        _partition("held_out", used_for_tuning=True)
    with pytest.raises(ValueError, match="external"):
        _partition("external_public", used_for_tuning=True)
    with pytest.raises(ValueError, match="known pretraining exposure"):
        _partition("held_out", pretraining_exposure="known")
    with pytest.raises(ValueError, match="abstention_or_escalation"):
        _partition("development", expected_abstention=True, categories=("localized_bug_repair",))
    # Development partition may explicitly carry unknown exposure and no receipt.
    dev = _partition("development", pretraining_exposure="unknown", used_for_tuning=True, decontamination_receipt=None)
    assert dev.partition == "development"


def test_arm_shape_and_external_control_gaps():
    with pytest.raises(ValueError, match="single-agent"):
        _treatment("A", role_count=2)
    with pytest.raises(ValueError, match="single-agent"):
        _treatment("B", candidate_width=2)
    with pytest.raises(ValueError, match="two roles"):
        _treatment("E", role_count=1)
    with pytest.raises(ValueError, match="two roles"):
        _treatment("D", role_count=1)
    with pytest.raises(ValueError, match="candidate_width >= 2"):
        _treatment("C", candidate_width=1)
    with pytest.raises(ValueError, match="arm F"):
        _treatment("A", external_harness_gaps=("no-checkpoint",))
    ext = _treatment("F", external_harness_gaps=("no-typed-dissent",))
    assert ext.external_harness_gaps == ("no-typed-dissent",)


def test_matching_requires_declared_non_equivalence(monkeypatch):
    bad = _unit(monkeypatch, "mismatched", treatments=(
        _treatment("A"),
        _treatment("E", context_budget_bytes=4096),
    ))
    with pytest.raises(ValueError, match="undeclared factors: context_budget_bytes"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(bad,)))

    good = _unit(monkeypatch, "declared", treatments=(
        _treatment("A"),
        _treatment("E", context_budget_bytes=4096, preregistered_differences=("context_budget_bytes",)),
    ))
    cov = design_coverage(MatchedStudyDesign(protocol=PROTOCOL, tasks=(good,)))
    assert list(cov["declared_non_equivalences"].values()) == [{"E": ["context_budget_bytes"]}]


def test_network_policy_conflict_is_rejected(monkeypatch):
    unit = _unit(monkeypatch, "net-conflict", treatments=(_treatment("A", network_policy="admitted-profile"),))
    with pytest.raises(ValueError, match="network_policy"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(unit,)))


def test_ablation_rejects_confounded_changes():
    base = _treatment("B")
    var = replace(base, context_budget_bytes=1024, max_tokens=2048)
    with pytest.raises(ValueError, match="confounded ablation.*max_tokens"):
        AblationSpec(
            ablation_id="confounded",
            kind="context_manifest",
            baseline=base,
            variant=var,
            isolated_factors=("context_budget_bytes",),
            stopping_wall_ns=240_000_000_000,
            stopping_tokens=4096,
            stopping_calls=10,
        )


def test_expansion_and_training_boundaries(monkeypatch):
    wide = _unit(monkeypatch, "wide-e", treatments=(_treatment("E", role_count=3),))
    with pytest.raises(ValueError, match="expansion_enabled"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(wide,)))
    with pytest.raises(ValueError, match="justification"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(wide,), expansion_enabled=True))
    approved = MatchedStudyDesign(
        protocol=PROTOCOL, tasks=(wide,), expansion_enabled=True, expansion_evidence=EXPANSION,
    )
    assert design_coverage(approved)["expansion_enabled"] is True

    unit = _unit(monkeypatch, "no-train")
    with pytest.raises(ValueError, match="do not authorize training"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(unit,), training_authorized=True))


def test_fingerprint_changes_on_mutation_and_rejects_duplicate_tasks(monkeypatch):
    u1 = _unit(monkeypatch, "t1", partition=_partition("development", decontamination_receipt=None))
    u2 = _unit(monkeypatch, "t1", partition=_partition("development", decontamination_receipt=None))
    d1 = MatchedStudyDesign(protocol=PROTOCOL, tasks=(u1,))
    with pytest.raises(ValueError, match="duplicate task digest"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(u1, u2)))
    d2 = MatchedStudyDesign(protocol=PROTOCOL, tasks=(replace(u1, replicates=("r1", "r2")),))
    assert study_design_fingerprint(d1) != study_design_fingerprint(d2)
    assert design_coverage(d1)["held_out_eligible"] is False
