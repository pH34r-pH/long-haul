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
        "max_wall_ns": 60_000_000_000,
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
        base = _treatment("D", role_count=2, candidate_width=1)
        var = _treatment("D", role_count=2, candidate_width=2)
        factors = ("candidate_width",)
    elif kind == "placement":
        var = replace(base, placement="topology_aware")
        factors = ("placement",)
    elif kind in {"initial_positions", "role_evidence"}:
        base = _treatment("D", role_count=2)
        var = _treatment("E", role_count=2)
        factors = ("arm",)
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


def test_ablation_expansion_guards_apply_to_both_endpoints(monkeypatch):
    unit = _unit(monkeypatch, "abl-exp")
    wide_abl = AblationSpec(
        ablation_id="abl-wide",
        kind="candidate_width",
        baseline=_treatment("C", candidate_width=2),
        variant=_treatment("C", candidate_width=3),
        isolated_factors=("candidate_width",),
        stopping_wall_ns=60_000_000_000,
        stopping_tokens=4096,
        stopping_calls=10,
    )
    with pytest.raises(ValueError, match="ablation abl-wide.*expansion_enabled"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(unit,), ablations=(wide_abl,)))
    wide_base = replace(wide_abl, baseline=_treatment("C", candidate_width=3), variant=_treatment("C", candidate_width=2))
    with pytest.raises(ValueError, match="ablation abl-wide.*expansion_enabled"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(unit,), ablations=(wide_base,)))
    approved = MatchedStudyDesign(
        protocol=PROTOCOL, tasks=(unit,), ablations=(wide_abl,),
        expansion_enabled=True, expansion_evidence=EXPANSION,
    )
    assert design_coverage(approved)["expansion_enabled"] is True


def test_cross_task_matching_and_contract_budget_conflicts(monkeypatch):
    t1 = _unit(monkeypatch, "match-1", treatments=(_treatment("A"), _treatment("B")))
    t2_arms = _unit(monkeypatch, "match-2", treatments=(_treatment("A"), _treatment("E")))
    with pytest.raises(ValueError, match="unmatched treatment arms"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(t1, t2_arms)))

    t2_spec = _unit(monkeypatch, "match-3", treatments=(
        _treatment("A", context_budget_bytes=4096),
        _treatment("B", context_budget_bytes=4096),
    ))
    with pytest.raises(ValueError, match="unmatched treatment spec for arm A"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(t1, t2_spec)))

    over_wall = _unit(monkeypatch, "wall-conflict", treatments=(_treatment("A", max_wall_ns=60_000_000_001),))
    with pytest.raises(ValueError, match="max_wall_ns conflicts"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(over_wall,)))

    tok_contract = t1.contract.model_copy(
        update={"budget": t1.contract.budget.model_copy(update={"max_tokens_per_attempt": 1024})}
    )
    over_tok = replace(t1, contract=tok_contract)
    with pytest.raises(ValueError, match="max_tokens conflicts"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(over_tok,)))


def _unit_with_source(monkeypatch, label, *, repo_id, commit, tree, partition):
    unit = _unit(monkeypatch, label, partition=partition)
    ext = unit.contract.repository_work
    new_source = ext.source.model_copy(update={"repository_id": repo_id, "commit": commit, "tree": tree})
    new_contract = unit.contract.model_copy(update={"repository_work": ext.model_copy(update={"source": new_source})})
    return replace(unit, contract=new_contract)


def test_partition_leakage_guards(monkeypatch):
    dev = _unit_with_source(
        monkeypatch, "leak-dev", repo_id="repo/dev", commit="1" * 40, tree="2" * 40,
        partition=_partition("development", task_family="Fam-Alpha", ancestry_references=(reference("anc", b"shared-anc"),)),
    )
    clean_held = _unit_with_source(
        monkeypatch, "leak-held-ok", repo_id="repo/held", commit="3" * 40, tree="4" * 40,
        partition=_partition("held_out", task_family="Fam-Beta"),
    )
    assert study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(dev, clean_held))).startswith("sha256:")

    same_fam = _unit_with_source(
        monkeypatch, "leak-fam", repo_id="repo/held", commit="3" * 40, tree="4" * 40,
        partition=_partition("held_out", task_family=" fam-alpha "),
    )
    with pytest.raises(ValueError, match="task_family leakage"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(dev, same_fam)))

    same_repo = _unit_with_source(
        monkeypatch, "leak-repo", repo_id="REPO/DEV", commit="3" * 40, tree="4" * 40,
        partition=_partition("held_out", task_family="Fam-Beta"),
    )
    with pytest.raises(ValueError, match="source repository leakage"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(dev, same_repo)))

    same_commit = _unit_with_source(
        monkeypatch, "leak-commit", repo_id="repo/other", commit="1" * 40, tree="4" * 40,
        partition=_partition("held_out", task_family="Fam-Beta"),
    )
    with pytest.raises(ValueError, match="source commit leakage"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(dev, same_commit)))

    same_tree = _unit_with_source(
        monkeypatch, "leak-tree", repo_id="repo/other", commit="3" * 40, tree="2" * 40,
        partition=_partition("held_out", task_family="Fam-Beta"),
    )
    with pytest.raises(ValueError, match="source tree leakage"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(dev, same_tree)))

    same_anc = _unit_with_source(
        monkeypatch, "leak-anc", repo_id="repo/other", commit="3" * 40, tree="4" * 40,
        partition=_partition("held_out", task_family="Fam-Beta", ancestry_references=(reference("anc2", b"shared-anc"),)),
    )
    with pytest.raises(ValueError, match="task/ancestry leakage"):
        study_design_fingerprint(MatchedStudyDesign(protocol=PROTOCOL, tasks=(dev, same_anc)))


def test_ablation_validates_named_single_factor_including_arm_and_gaps():
    base = _treatment("B")
    with pytest.raises(ValueError, match="unknown ablation factor.*protocol"):
        AblationSpec("bad-name", "role_evidence", _treatment("D"), _treatment("E"),
                     ("protocol",), 60_000_000_000, 4096, 10)
    with pytest.raises(ValueError, match="must differ on exactly one factor"):
        AblationSpec("noop", "context_manifest", base, base,
                     ("context_budget_bytes",), 60_000_000_000, 4096, 10)
    with pytest.raises(ValueError, match="unchanged factors: max_tokens"):
        AblationSpec("unused", "context_manifest", base, replace(base, context_budget_bytes=2048),
                     ("context_budget_bytes", "max_tokens"), 60_000_000_000, 4096, 10)
    with pytest.raises(ValueError, match="changes multiple factors"):
        AblationSpec("multi", "context_manifest", base, replace(base, context_budget_bytes=2048, max_tokens=2048),
                     ("context_budget_bytes", "max_tokens"), 60_000_000_000, 4096, 10)
    with pytest.raises(ValueError, match="undeclared factors: arm"):
        AblationSpec("arm-hidden", "candidate_width", _treatment("A"), _treatment("C", candidate_width=2),
                     ("candidate_width",), 60_000_000_000, 4096, 10)
    with pytest.raises(ValueError, match="changes multiple factors"):
        AblationSpec("arm-and-width", "candidate_width", _treatment("A"), _treatment("C", candidate_width=2),
                     ("arm", "candidate_width"), 60_000_000_000, 4096, 10)

    ext_a = _treatment("F", external_harness_gaps=("no-checkpoint",))
    ext_b = _treatment("F", external_harness_gaps=("no-typed-dissent",))
    with pytest.raises(ValueError, match="undeclared factors: external_harness_gaps"):
        AblationSpec("gap-hidden", "role_evidence", ext_a, ext_b,
                     ("template_digest",), 60_000_000_000, 4096, 10)
    ok = AblationSpec("gap-ok", "role_evidence", ext_a, ext_b,
                      ("external_harness_gaps",), 60_000_000_000, 4096, 10)
    assert ok.isolated_factors == ("external_harness_gaps",)
