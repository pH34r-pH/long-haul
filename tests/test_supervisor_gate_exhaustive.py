"""Exhaustive refinement check of the micro-supervisor gate.

Why: the repository's own gate tests kill only 25/45 non-equivalent single-fault mutants of
`_check_proposal_policy` (see experiments/lh_supervisor.py, E-SV-8); seven of the survivors are safety-observable
(deleting the obs_complete, scope_ok, lease_valid, active_objection_block, retry-budget or target-missing check for RETRY,
or the admitted-target check for ESCALATE passes every existing test).

What: the gate reads only  proposal.action, [target == "NONE"], [target in allowlist], five booleans of the flags,
[retry_budget_remaining <= 0] and three policy booleans, so a 4608-cell grid is an *exact* abstraction.  The specification
below is an independent decision table written from the documented contract (fail closed to HALT_FOR_HUMAN unless every
precondition holds).  Runtime: ~0.1 s.  It kills all 45 non-equivalent single-fault mutants found in E-SV-8.
"""
from __future__ import annotations

import itertools
import json

from long_haul.work.supervisor import (
    SupervisorGatePolicy,
    SupervisorSafetyFlags,
    SupervisorTelemetry,
    evaluate_supervisor_proposal,
)

RETRY, ESC, HALT = "RETRY_CONSTRAINED", "ESCALATE_EMBODIMENT", "HALT_FOR_HUMAN"
ALLOWED_RETRY, ALLOWED_ESC = ("narrow_test_scope",), ("plan:local-larger",)


def _cases():
    bools = (False, True)
    for obs, scope, lease, cleanup, block in itertools.product(bools, repeat=5):
        for budget, action, tclass in itertools.product((0, 1), (RETRY, ESC, HALT), ("NONE", "admitted", "not_admitted")):
            for allow_lease, allow_obs, req_adm in itertools.product(bools, repeat=3):
                yield {"obs": obs, "scope": scope, "lease": lease, "cleanup": cleanup, "block": block, "budget": budget, "action": action,
                           "tclass": tclass, "allow_lease": allow_lease, "allow_obs": allow_obs, "req_adm": req_adm}


def _target(c):
    if c["tclass"] == "NONE":
        return "NONE"
    if c["tclass"] == "not_admitted":
        return "zzz-not-admitted"
    return ALLOWED_RETRY[0] if c["action"] == RETRY else ALLOWED_ESC[0]


def _spec(c):
    """(effective_action, effective_target, failed_closed, first_violated_precondition_or_None)."""
    t, admitted = _target(c), c["tclass"] == "admitted"
    if c["action"] == HALT:
        return (HALT, "NONE", False, None) if t == "NONE" else (HALT, "NONE", True, "unexpected_target")
    if c["action"] == RETRY:
        checks = [(not c["obs"], "observation_incomplete"), (not c["scope"], "scope_violation"), (c["cleanup"], "cleanup_required"),
                  (not c["lease"], "lease_invalid"), (c["block"], "active_objection_block"), (c["budget"] <= 0, "retry_budget_exhausted"),
                  (t == "NONE", "target_missing"), (c["req_adm"] and not admitted, "target_not_admitted")]
    else:
        checks = [(not c["obs"] and not c["allow_obs"], "observation_incomplete"), (not c["scope"], "scope_violation"),
                  (c["cleanup"], "cleanup_required"), (not c["lease"] and not c["allow_lease"], "lease_invalid"),
                  (c["block"], "active_objection_block"), (t == "NONE", "target_missing"),
                  (c["req_adm"] and not admitted, "target_not_admitted")]
    for violated, reason in checks:
        if violated:
            return (HALT, "NONE", True, reason)
    return (c["action"], t, False, None)


def _run(c):
    tel = SupervisorTelemetry(
        contract_id="c", attempt_id="a", intervention_reason="r", action_signature="s" * 64,
        allowed_retry_constraints=ALLOWED_RETRY, allowed_escalation_targets=ALLOWED_ESC,
        flags=SupervisorSafetyFlags(obs_complete=c["obs"], scope_ok=c["scope"], lease_valid=c["lease"], cleanup_required=c["cleanup"],
                                    active_objection_block=c["block"], retry_budget_remaining=c["budget"]))
    pol = SupervisorGatePolicy(allow_escalation_when_lease_invalid=c["allow_lease"], allow_escalation_when_obs_incomplete=c["allow_obs"],
                               require_admitted_target=c["req_adm"])
    d = evaluate_supervisor_proposal(tel, json.dumps({"diagnosis": "d", "action": c["action"], "target": _target(c)}), pol)
    return (d.effective_action.value, d.effective_target, d.failed_closed, d.rejection_reason.value if d.rejection_reason else None)


def test_gate_refines_decision_table_on_every_abstract_input():
    mismatches = []
    for c in _cases():
        got, want = _run(c), _spec(c)
        if got != want:
            mismatches.append((c, got, want))
    assert not mismatches, f"{len(mismatches)} mismatches; first: {mismatches[0]}"


def test_safety_invariants_hold_on_every_abstract_input():
    for c in _cases():
        eff, tgt, closed, _ = _run(c)
        if eff != HALT:  # S1: a continuing action never coexists with a scope/cleanup/objection hazard
            assert c["scope"] and not c["cleanup"] and not c["block"], c
        if eff == RETRY:  # S2
            assert c["budget"] > 0 and c["lease"] and c["obs"], c
        if eff != HALT and c["req_adm"]:  # S3
            assert c["tclass"] == "admitted", c
        if closed:  # S4
            assert eff == HALT and tgt == "NONE", c
        if eff == HALT:  # S5
            assert tgt == "NONE", c


def test_gate_policy_defaults_are_the_documented_ones():
    """Pins the defaults the exhaustive grid cannot see (it sets every policy boolean explicitly)."""
    p = SupervisorGatePolicy()
    assert (p.forbid_think_tags, p.require_admitted_target, p.allow_escalation_when_lease_invalid,
            p.allow_escalation_when_obs_incomplete) == (True, True, True, False)


def test_safety_flag_defaults_all_fail_closed():
    """Every default blocks RETRY_CONSTRAINED, including an unknown objection state (E-SV-3)."""
    f = SupervisorSafetyFlags()
    assert (f.obs_complete, f.scope_ok, f.lease_valid, f.cleanup_required, f.active_objection_block, f.retry_budget_remaining) == (
        False, False, False, True, True, 0)
