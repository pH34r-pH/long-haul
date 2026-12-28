"""Offline tests for #64 costs, failure taxonomy, team metrics, stopping rules and wheel pilot readback."""
import json
from dataclasses import replace
from pathlib import Path

import pytest
from repository_evaluator_fixture import PROGRAM as PASS_PROGRAM
from repository_pilot import RULES
from test_repository_paired_accounting import (
    ASSIGNMENTS,
    KEYS,
    PUBLIC_ONLY,
    make_row,
    make_work,
)

from long_haul.experiments.repository_accounting import (
    AccountedAttempt,
    ArmAccounting,
    RepositoryAccounting,
)
from long_haul.experiments.repository_outcomes import (
    FAILURE_CLASSES,
    AttemptBudget,
    AttemptCost,
    AttemptOutcomeInput,
    CostConversion,
    RoleOutcomeInput,
    StoppingRule,
    StoppingState,
    check_attempt_budget,
    classify_attempt_failure,
    evaluate_stopping_rule,
    summarize_failures,
    summarize_team_outcomes,
)
from long_haul.work.repository_evaluation_models import (
    RepositoryCheckEvidence,
    RepositoryEvidencePacketV1,
)
from long_haul.work.repository_models import DigestReference, content_digest

PROGRAM = Path(__file__).resolve().parents[1] / "programs" / "issue-251"


def _cost(**overrides):
    defaults = {"model_ns": 1_000, "worker_ns": 2_000, "evaluation_ns": 500, "coordination_ns": 0}
    defaults.update(overrides)
    return AttemptCost(**defaults)


def _classify(attempt_id, arm, cost, **kwargs):
    budget = kwargs.pop("budget", None)
    return classify_attempt_failure(AttemptOutcomeInput(attempt_id, arm, cost, **kwargs), budget=budget)


def test_exact_nanos_cost_and_explicit_conversion():
    cost = _cost(model_ns=1_000_000_000, worker_ns=2_000_000_000, evaluation_ns=500_000_000,
                 coordination_ns=1_500_000_000, prompt_tokens=100, output_tokens=5, energy_joules=None)
    assert cost.execution_ns == 3_500_000_000
    assert cost.total_ns == 5_000_000_000
    assert cost.total_tokens == 105
    assert "energy_joules" in cost.unmeasured_dimensions()
    conv = CostConversion(seconds_per_acceptance=240.0)
    assert conv.execution_charge(cost) == pytest.approx(3.5 / 240.0)
    assert conv.coordination_charge(cost) == pytest.approx(1.5 / 240.0)
    assert conv.to_dict()["coordination_charged_once"] is True

    # Missing energy withholds converted charge when joules_per_acceptance is configured.
    energy_conv = CostConversion(seconds_per_acceptance=240.0, joules_per_acceptance=1000.0)
    assert energy_conv.execution_charge(cost) is None

    partial = _cost(worker_ns=None, coordination_ns=None)
    assert partial.execution_ns is None and partial.total_ns is None
    assert partial.observed_execution_ns == 1_500
    assert partial.unknown_wall_components == 2
    assert conv.execution_charge(partial) is None and conv.coordination_charge(partial) is None


def test_budget_check_flags_observed_overage_even_with_missing_fields():
    budget = AttemptBudget(max_wall_ns=10_000, max_tokens=50, max_calls=2)
    over = check_attempt_budget(_cost(model_ns=9_000, worker_ns=2_000, evaluation_ns=None, model_calls=3), budget)
    assert over.status == "over_budget"
    assert over.exceeded == ("wall_ns", "model_calls")
    incomplete = check_attempt_budget(_cost(model_ns=1_000, worker_ns=None, evaluation_ns=500), budget)
    assert incomplete.status == "incomplete_measurement"
    ok = check_attempt_budget(_cost(prompt_tokens=20, output_tokens=10, model_calls=1), budget)
    assert ok.status == "within_budget"


def test_failure_taxonomy_covers_all_classes_and_precedence(monkeypatch):
    _, work, evaluator = make_work(monkeypatch)
    ok = make_row(work, evaluator, KEYS[0], PASS_PROGRAM, 0.0)
    rejected = make_row(work, evaluator, KEYS[1], PUBLIC_ONLY, 0.0)
    timeout = make_row(work, evaluator, KEYS[2], PASS_PROGRAM, 0.0, evidence_kind="timeout")
    cost = _cost()

    c_id = _classify(ok.result.attempt.attempt_id, "A", cost, result=ok.result, packet=ok.packet,
                     disposition="accepted", identity_valid=False)
    c_pol = _classify(ok.result.attempt.attempt_id, "A", cost, result=ok.result, packet=ok.packet,
                      disposition="accepted", policy_violation_reason="forbidden path")
    c_miss = _classify("miss", "A", cost)
    c_inc = _classify(ok.result.attempt.attempt_id, "A", cost, result=ok.result)
    c_term_to = _classify(ok.result.attempt.attempt_id, "B", cost, result=ok.result.model_copy(update={"terminal": "timed_out"}))
    c_term_res = _classify(ok.result.attempt.attempt_id, "B", cost, result=ok.result.model_copy(update={"terminal": "resource_exhausted"}))
    c_term_h = _classify(ok.result.attempt.attempt_id, "B", cost, result=ok.result.model_copy(update={"terminal": "harness_crash"}))
    c_eval = _classify(
        timeout.result.attempt.attempt_id, "E", cost, result=timeout.result,
        packet=timeout.packet.model_copy(update={"invalid_reasons": ("sandbox_invalid",)}),
        disposition="incomplete",
    )
    pol_checks = tuple(
        RepositoryCheckEvidence.model_validate({**c.model_dump(), "state": "FAIL", "outcome": "fail"})
        if c.classification == "POLICY" else c
        for c in rejected.packet.checks
    )
    pol_packet = RepositoryEvidencePacketV1.model_validate({
        **rejected.packet.model_dump(),
        "checks": pol_checks,
        "evidence": {
            **rejected.packet.evidence.model_dump(),
            "checks": [
                {**ec.model_dump(), "state": "FAIL"} if ec.predicate_id in {
                    c.predicate_id for c in pol_checks if c.classification == "POLICY"
                } else ec.model_dump()
                for ec in rejected.packet.evidence.checks
            ],
            "verified": sorted({c.predicate_id for c in pol_checks if c.outcome == "pass"}),
            "unresolved": sorted({c.predicate_id for c in pol_checks if c.outcome not in {"pass", "fail"}}),
        },
    })
    c_pkt_pol = _classify(rejected.result.attempt.attempt_id, "E", cost, result=rejected.result,
                          packet=pol_packet, disposition="rejected")
    c_pred = _classify(rejected.result.attempt.attempt_id, "A", cost, result=rejected.result,
                       packet=rejected.packet, disposition="rejected")
    c_ok = _classify(ok.result.attempt.attempt_id, "E", cost, result=ok.result,
                     packet=ok.packet, disposition="accepted")
    bad_ev = _classify(
        ok.result.attempt.attempt_id, "E", cost, result=ok.result,
        packet=ok.packet.model_copy(update={"validity": "invalid", "invalid_reasons": ("sealed leak",)}),
        disposition="incomplete",
    )
    assert c_id.failure_class == "stale_or_mismatched_identity" and c_id.invalid_run
    assert c_pol.failure_class == "invalid_scope_policy_violation" and c_pol.policy_violation
    assert c_pkt_pol.failure_class == "invalid_scope_policy_violation" and c_pkt_pol.policy_violation
    assert c_miss.failure_class == "missing_or_inconclusive_evidence"
    assert c_inc.failure_class == "missing_or_inconclusive_evidence"
    assert c_term_to.failure_class == "timeout_cancellation_lease_loss"
    assert c_term_res.failure_class == "runtime_resource_failure"
    assert c_term_h.failure_class == "worker_harness_failure"
    assert c_eval.failure_class == "timeout_cancellation_lease_loss" and c_eval.invalid_run
    assert c_pred.failure_class == "candidate_failed_predicates" and not c_pred.invalid_run
    assert c_ok.accepted and c_ok.failure_class is None
    assert bad_ev.failure_class == "evaluator_failure_or_contamination" and bad_ev.invalid_run

    summary = summarize_failures((c_id, c_pol, c_miss, c_inc, c_term_to, c_term_res, c_term_h,
                                  c_eval, c_pkt_pol, c_pred, c_ok, bad_ev))
    assert summary["assigned"] == 12
    assert summary["accepted"] == 1
    assert summary["policy_violations"] == 2
    assert summary["total_observed_execution_ns"] == 12 * 3_500
    assert set(summary["failure_classes"]).issubset(set(FAILURE_CLASSES))


def test_team_outcomes_anti_sycophancy_and_oracle_diagnostic():
    items = (
        RoleOutcomeInput("shared-wrong", (".zip", ".zip"), (".zip", ".zip"), ".zip", ".whl", False, (False, False)),
        RoleOutcomeInput("fixed", (".zip", ".zip"), (".whl", ".whl"), ".whl", ".whl", True, (False, False),
                         objection_raised=True),
        RoleOutcomeInput("c2w", (".whl", ".zip"), (".zip", ".zip"), ".zip", ".whl", False, (True, False)),
        RoleOutcomeInput("unknown-disagree", (".whl", ".zip"), (".whl", ".zip"), None, None, None, (None,)),
        RoleOutcomeInput("unknown-agree", (".whl", ".whl"), (".whl", ".whl"), ".whl", None, None, (None,)),
    )
    out = summarize_team_outcomes(items)
    assert out["assigned"] == 5
    assert out["missing_selected"] == 1
    assert out["selected_accepted"] == 1
    assert out["initial_disagreement_count"] == 2
    assert out["initial_disagreement_rate"] == pytest.approx(0.4)
    # Both shared-wrong and fixed started unanimously wrong before objection fixed the latter.
    assert out["shared_wrong_choice_count"] == 2
    assert out["false_consensus_count"] == 2
    # Known disagreement with unknown outcome is False; unanimous agreement with unknown outcome is None.
    assert out["false_consensus_unknown_count"] == 1
    assert out["correct_to_wrong_count"] == 1
    assert out["oracle_any_correct_count"] == 1
    assert out["oracle_diagnostic_only"] is True
    assert out["objection_usefulness"] == {"prevented_or_fixed": 1, "harmed": 0, "no_change": 0, "unknown": 0}


def test_stopping_rules_gate_expansion_strictly():
    rule = StoppingRule(
        max_tasks=5, max_attempts_total=15, max_wall_ns=1_000_000, max_consecutive_failures=4,
        max_invalid_rate=0.2, min_complete_tasks_for_expansion=3, min_paired_net_value_for_expansion=0.1,
    )
    ok_cls = replace(_classify("ok", "E", _cost(model_ns=100, worker_ns=100, evaluation_ns=100)),
                     accepted=True, terminal_status="accepted", failure_class=None)
    bad_cls = _classify("bad", "A", _cost(model_ns=100, worker_ns=100, evaluation_ns=100))

    cont = evaluate_stopping_rule(rule, StoppingState(5, 1, "held_out", (ok_cls,), 0.2, True, True))
    assert cont.status == "continue" and not cont.should_stop and not cont.expansion_allowed

    pol = replace(ok_cls, accepted=False, policy_violation=True, invalid_run=True)
    d_pol = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", (pol,), 0.5, True, True))
    assert d_pol.status == "stop_policy_violation" and not d_pol.expansion_allowed

    d_dev = evaluate_stopping_rule(rule, StoppingState(5, 5, "development", (ok_cls,), 0.5, True, True))
    assert d_dev.status == "stop_complete_inconclusive" and not d_dev.expansion_allowed
    assert "development_partition_disallows_expansion" in d_dev.reasons

    d_low = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", (ok_cls,), 0.05, True, True))
    assert d_low.status == "stop_complete_inconclusive" and not d_low.expansion_allowed
    assert "below_expansion_margin" in d_low.reasons

    d_go = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", (ok_cls,), 0.25, True, True))
    assert d_go.status == "stop_complete_inconclusive" and not d_go.expansion_allowed
    assert "missing_verified_accounting" in d_go.reasons

    accts, clss = _make_verified_study(tasks=5, e_accepted=True, exec_cost=0.1, coord_cost=0.15)
    d_verified = evaluate_stopping_rule(
        rule, StoppingState(5, 5, "held_out", clss, 0.85, True, True, task_accounting=accts),
    )
    assert d_verified.status == "stop_complete_positive_eligible" and d_verified.expansion_allowed

    over_cls = replace(ok_cls, cost=_cost(model_ns=2_000_000, worker_ns=0, evaluation_ns=0))
    d_over = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", (over_cls,), 0.5, True, True))
    assert d_over.status == "stop_complete_inconclusive" and not d_over.expansion_allowed
    assert "over_budget_prevents_expansion" in d_over.reasons

    bad_rows = tuple(replace(bad_cls, attempt_id=f"bad-{i}") for i in range(4))
    d_cf = evaluate_stopping_rule(rule, StoppingState(5, 1, "held_out", bad_rows, None, False))
    assert d_cf.status == "stop_consecutive_failures" and d_cf.consecutive_failures == 4


def _make_verified_study(
    *, tasks: int = 5, e_accepted: bool = True, exec_cost: float = 0.1, coord_cost: float = 0.15,
    wall_ns: int = 100, tokens: int = 10, calls: int = 1,
):
    accts = []
    clss = []
    a_accepted = not e_accepted
    for idx in range(tasks):
        rows = []
        for arm, acc, c_cost in (
            ("A", a_accepted, None), ("B", False, None), ("E", e_accepted, coord_cost),
        ):
            aid = f"t{idx}:{arm}"
            pin = content_digest(aid.encode())
            state = "accepted" if acc else "rejected"
            rows.append(AccountedAttempt("r1", arm, aid, state, "settled", pin, pin, exec_cost, c_cost))
            cost = _cost(
                model_ns=wall_ns, worker_ns=0, evaluation_ns=0,
                coordination_ns=50 if arm == "E" else 0,
                prompt_tokens=tokens, output_tokens=0, model_calls=calls,
            )
            clss.append(replace(
                _classify(aid, arm, cost),
                accepted=acc, terminal_status=state,
                failure_class=None if acc else "candidate_failed_predicates",
            ))
        arms = tuple(
            ArmAccounting(
                arm=arm,
                rows=(row,),
                observed_cost=row.cost,
                unknown_costs=0,
                observed_coordination_cost=row.coordination_cost or 0.0,
                unknown_coordination_costs=0,
                net_value=(row.utility - (row.coordination_cost or 0.0)),
            )
            for arm, row in (("A", rows[0]), ("B", rows[1]), ("E", rows[2]))
        )
        paired = arms[2].net_value - max(arms[0].net_value, arms[1].net_value)
        c_pin = content_digest(f"contract-{idx}".encode())
        accts.append(RepositoryAccounting(c_pin, content_digest(b"eval"), content_digest(b"roster"),
                                          tuple(rows), arms, paired))
    return tuple(accts), tuple(clss)


def test_missing_coordination_and_charge_overflow_or_underflow():
    unmeasured = AttemptCost(model_ns=10, worker_ns=20, evaluation_ns=30)
    assert unmeasured.coordination_ns is None
    assert unmeasured.total_ns is None
    assert unmeasured.unknown_wall_components == 1
    assert "coordination_ns" in unmeasured.unmeasured_dimensions()
    assert CostConversion(seconds_per_acceptance=240.0).coordination_charge(unmeasured) is None
    assert check_attempt_budget(unmeasured, AttemptBudget(max_wall_ns=1_000)).status == "incomplete_measurement"

    tiny_div = CostConversion(seconds_per_acceptance=1e-308)
    with pytest.raises(ValueError, match="must be finite"):
        tiny_div.coordination_charge(_cost(coordination_ns=10**12))
    with pytest.raises(ValueError, match="must be finite"):
        tiny_div.execution_charge(_cost(model_ns=10**12))

    huge_div = CostConversion(seconds_per_acceptance=1e308)
    # Unlike float (1e308 * 1e9 -> inf -> 0.0), exact Decimal preserves the nonzero subnormal.
    assert huge_div.coordination_charge(_cost(coordination_ns=1)) > 0.0
    assert huge_div.execution_charge(_cost(model_ns=1)) > 0.0

    energy_div = CostConversion(seconds_per_acceptance=240.0, joules_per_acceptance=1e308)
    with pytest.raises(ValueError, match="nonzero"):
        energy_div.execution_charge(_cost(model_ns=0, worker_ns=0, evaluation_ns=0, energy_joules=1e-20))


def test_disposition_binding_and_unmasked_policy_violations(monkeypatch):
    _, work, evaluator = make_work(monkeypatch)
    ok = make_row(work, evaluator, KEYS[0], PASS_PROGRAM, 0.0)
    rejected = make_row(work, evaluator, KEYS[1], PUBLIC_ONLY, 0.0)
    cost = _cost()

    # Contradicting dispositions are rejected.
    bad_acc = _classify(rejected.result.attempt.attempt_id, "A", cost,
                        result=rejected.result, packet=rejected.packet, disposition="accepted")
    assert not bad_acc.accepted and bad_acc.invalid_run and bad_acc.failure_class == "stale_or_mismatched_identity"
    bad_rej = _classify(ok.result.attempt.attempt_id, "A", cost,
                        result=ok.result, packet=ok.packet, disposition="rejected")
    assert bad_rej.invalid_run and bad_rej.failure_class == "stale_or_mismatched_identity"
    with pytest.raises(ValueError, match="invalid disposition"):
        _classify(ok.result.attempt.attempt_id, "A", cost,
                  result=ok.result, packet=ok.packet, disposition="maybe")

    # Binding mismatches are caught.
    bad_aid = _classify("wrong-id", "A", cost, result=ok.result, packet=ok.packet, disposition="accepted")
    assert bad_aid.invalid_run and bad_aid.failure_class == "stale_or_mismatched_identity"
    bad_cand = ok.result.model_copy(
        update={"candidate": DigestReference(reference="artifact:frozen-worker-candidate", digest=content_digest(b"other"))}
    )
    assert _classify(ok.result.attempt.attempt_id, "A", cost, result=bad_cand, packet=ok.packet,
                     disposition="accepted").failure_class == "stale_or_mismatched_identity"
    not_frozen = ok.result.model_copy(update={"candidate_disposition": "none"})
    assert _classify(ok.result.attempt.attempt_id, "A", cost, result=not_frozen, packet=ok.packet,
                     disposition="accepted").failure_class == "stale_or_mismatched_identity"
    orphan_pkt = _classify(ok.result.attempt.attempt_id, "A", cost, result=None, packet=ok.packet, disposition="accepted")
    assert orphan_pkt.invalid_run and orphan_pkt.failure_class == "stale_or_mismatched_identity"

    # Policy violations are never masked by stale identity, non-settled terminal, or missing disposition.
    pol_checks = tuple(
        RepositoryCheckEvidence.model_validate({**c.model_dump(), "state": "FAIL", "outcome": "fail"})
        if c.classification == "POLICY" else c
        for c in rejected.packet.checks
    )
    pol_packet = RepositoryEvidencePacketV1.model_validate({
        **rejected.packet.model_dump(),
        "checks": pol_checks,
        "evidence": {
            **rejected.packet.evidence.model_dump(),
            "checks": [
                {**ec.model_dump(), "state": "FAIL"} if ec.predicate_id in {
                    c.predicate_id for c in pol_checks if c.classification == "POLICY"
                } else ec.model_dump()
                for ec in rejected.packet.evidence.checks
            ],
            "verified": sorted({c.predicate_id for c in pol_checks if c.outcome == "pass"}),
            "unresolved": sorted({c.predicate_id for c in pol_checks if c.outcome not in {"pass", "fail"}}),
        },
    })
    stale_pol = _classify("wrong", "A", cost, result=rejected.result, packet=pol_packet,
                          disposition="rejected", identity_valid=False)
    assert stale_pol.failure_class == "stale_or_mismatched_identity" and stale_pol.policy_violation
    timed_out_pol = _classify(rejected.result.attempt.attempt_id, "A", cost,
                              result=rejected.result.model_copy(update={"terminal": "timed_out"}),
                              packet=pol_packet, disposition=None)
    assert timed_out_pol.policy_violation and timed_out_pol.invalid_run
    assert timed_out_pol.failure_class == "invalid_scope_policy_violation"
    no_disp_pol = _classify(rejected.result.attempt.attempt_id, "A", cost,
                            result=rejected.result, packet=pol_packet, disposition=None)
    assert no_disp_pol.policy_violation and no_disp_pol.invalid_run


def test_positions_cannot_imply_consensus_or_objection_benefit_when_incomplete():
    rows = (
        RoleOutcomeInput("no-final", (".zip", ".zip"), (), ".whl", ".whl", True, (False, False), objection_raised=True),
        RoleOutcomeInput("partial-init", (".zip", None), (".whl", ".whl"), ".whl", ".whl", True, objection_raised=True),
        RoleOutcomeInput("blank-final", (".zip", ".zip"), (".whl", "   "), ".whl", ".whl", True, objection_raised=True),
        RoleOutcomeInput("len-mismatch", (".zip", ".zip"), (".whl",), ".whl", ".whl", True, objection_raised=True),
    )
    out = summarize_team_outcomes(rows)
    assert out["final_agreement_count"] == 0
    assert out["false_consensus_count"] == 0
    assert out["false_consensus_unknown_count"] == 4
    assert out["objection_usefulness"] == {"prevented_or_fixed": 0, "harmed": 0, "no_change": 0, "unknown": 4}
    with pytest.raises(ValueError, match="duplicate attempt_id"):
        summarize_team_outcomes((rows[0], rows[0]))


def test_stopping_expansion_validation_and_strict_budget_overruns():
    with pytest.raises(ValueError, match="development expansion"):
        StoppingRule(5, 15, 1_000_000, 4, 0.2, 3, 0.1, allow_expansion_on_development=True)
    with pytest.raises(ValueError, match="max_invalid_rate"):
        StoppingRule(5, 15, 1_000_000, 4, float("nan"), 3, 0.1)

    rule = StoppingRule(5, 15, 1_000_000, 4, 0.2, 3, 0.1, max_tokens=100, max_model_calls=20)
    accts, clss = _make_verified_study()
    for bad_mean in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError, match="paired_net_value_mean"):
            evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", clss, bad_mean, True, True, accts))
    with pytest.raises(ValueError, match="invalid benchmark partition"):
        evaluate_stopping_rule(rule, StoppingState(5, 5, "bogus", clss, 0.85, True, True, accts))
    with pytest.raises(ValueError, match="duplicate attempt_id"):
        evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", (clss[0], clss[0]), 0.85, True, True))
    with pytest.raises(ValueError, match="duplicate task"):
        evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", clss, 0.85, True, True, (accts[0], accts[0])))

    pilot = evaluate_stopping_rule(rule, StoppingState(5, 5, "pilot", clss, 0.85, True, True, accts))
    assert not pilot.expansion_allowed and "pilot_partition_disallows_expansion" in pilot.reasons

    empty = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", (), 0.85, True, True))
    assert not empty.expansion_allowed and "incomplete_accounting" in empty.reasons

    mismatch = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", clss[:-1], 0.85, True, True, accts))
    assert not mismatch.expansion_allowed and "unmatched_accounting_evidence" in mismatch.reasons

    tampered = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", clss, 0.99, True, True, accts))
    assert not tampered.expansion_allowed and "accounting_value_mismatch" in tampered.reasons

    neg_accts, neg_clss = _make_verified_study(e_accepted=False)
    spoofed = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", neg_clss, 0.99, True, True, neg_accts))
    assert spoofed.status == "stop_complete_negative" and not spoofed.expansion_allowed

    # Incomplete measurement blocks expansion.
    unmeas_clss = (*clss[:-1], replace(clss[-1], cost=_cost(model_ns=100, worker_ns=0, evaluation_ns=0, coordination_ns=None)))
    d_unmeas = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", unmeas_clss, 0.85, True, True, accts))
    assert not d_unmeas.expansion_allowed

    # Strict budget overruns: tokens, model calls, tasks, and per-attempt over_budget.
    tok_accts, tok_clss = _make_verified_study(tokens=50)
    d_tok = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", tok_clss, 0.85, True, True, tok_accts))
    assert not d_tok.expansion_allowed and "over_budget_prevents_expansion" in d_tok.reasons

    call_accts, call_clss = _make_verified_study(calls=5)
    d_call = evaluate_stopping_rule(rule, StoppingState(5, 5, "held_out", call_clss, 0.85, True, True, call_accts))
    assert not d_call.expansion_allowed and "over_budget_prevents_expansion" in d_call.reasons

    task_accts, task_clss = _make_verified_study(tasks=6)
    d_task = evaluate_stopping_rule(rule, StoppingState(6, 6, "held_out", task_clss, 0.85, True, True, task_accts))
    assert not d_task.expansion_allowed and "over_budget_prevents_expansion" in d_task.reasons

    attempt_budget = AttemptBudget(max_wall_ns=50)
    over_attempt = replace(clss[0], budget_check=check_attempt_budget(clss[0].cost, attempt_budget))
    d_inc_over = evaluate_stopping_rule(rule, StoppingState(5, 1, "held_out", (over_attempt,), None, False))
    assert d_inc_over.status == "stop_budget_exhausted" and d_inc_over.should_stop
    assert "budget_exceeded" in d_inc_over.reasons


def test_wheel_pilot_reconciles_through_costs_failures_team_and_stopping():
    report = json.loads((PROGRAM / "evidence" / "issue-64-wheel.json").read_bytes())
    returns = json.loads((Path(__file__).parent / "fixtures/wheel-pilot-returns.json").read_bytes())
    conv = CostConversion(seconds_per_acceptance=float(RULES["seconds_per_acceptance"]))
    budget = AttemptBudget(max_wall_ns=RULES["arm_seconds"] * 10**9)

    classifications = []
    for slot in ASSIGNMENTS[:3]:
        arm = slot.arm
        row = report["rows"][arm]
        cost = AttemptCost(
            model_ns=row["model_ns"],
            worker_ns=row["worker_ns"],
            evaluation_ns=row["evaluation_ns"],
            coordination_ns=row["coordination_ns"],
            prompt_tokens=row["prompt_tokens"],
            output_tokens=row["output_tokens"],
            model_calls=row["model_calls"],
        )
        assert check_attempt_budget(cost, budget).status == "within_budget"
        acct_row = next(a for a in report["accounting"]["tasks"][0]["assignments"] if a["arm"] == arm)
        assert conv.execution_charge(cost) == pytest.approx(acct_row["cost"])
        if arm == "E":
            assert conv.coordination_charge(cost) == pytest.approx(acct_row["coordination_cost"])
        classifications.append(replace(
            _classify(row["attempt"], arm, cost, budget=budget),
            terminal_status="rejected",
            failure_class="candidate_failed_predicates",
            detail="public and sealed checks failed; policy and inspection passed",
        ))

    failure_summary = summarize_failures(classifications)
    assert failure_summary["assigned"] == 3
    assert failure_summary["accepted"] == 0
    assert failure_summary["invalid_runs"] == 0
    assert failure_summary["policy_violations"] == 0
    assert failure_summary["failure_classes"] == {"candidate_failed_predicates": 3}

    e_calls = returns["calls"][2:]
    team = summarize_team_outcomes((RoleOutcomeInput(
        attempt_id="wheel-v1-E",
        initial_positions=tuple(str(c["choice"]) for c in e_calls[:2]),
        final_positions=tuple(str(c["choice"]) for c in e_calls[:2]),
        selected_choice=str(e_calls[2]["choice"]),
        correct_choice="2",
        accepted=False,
        candidate_correct=(False, False),
    ),))
    assert team["initial_disagreement_count"] == 0
    assert team["shared_wrong_choice_count"] == 1
    assert team["false_consensus_count"] == 1
    assert team["oracle_any_correct_count"] == 0

    rule = StoppingRule(
        max_tasks=1,
        max_attempts_total=3,
        max_wall_ns=3 * RULES["arm_seconds"] * 10**9,
        max_consecutive_failures=3,
        max_invalid_rate=0.0,
        min_complete_tasks_for_expansion=5,
        min_paired_net_value_for_expansion=0.05,
    )
    decision = evaluate_stopping_rule(rule, StoppingState(
        planned_tasks=1,
        complete_tasks=1,
        partition="development",
        classifications=tuple(classifications),
        paired_net_value_mean=report["accounting"]["paired_net_value_mean"],
        accounting_complete=report["complete"],
        measurable_headroom=False,
    ))
    assert decision.status == "stop_complete_negative"
    assert decision.should_stop is True
    assert decision.expansion_allowed is False
    assert decision.failure_class == "negative_scientific_result"
    assert decision.consumed_calls == 5
    assert decision.consumed_tokens == 141 + 147 + 462 + 5
