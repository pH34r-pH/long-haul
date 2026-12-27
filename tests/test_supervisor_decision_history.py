"""Supervisor telemetry cannot infer objection clearance from a snapshot alone."""
import pytest

from long_haul.decisions import (
    AssessObjectionCommand,
    DecisionLifecycle,
    DecisionRecord,
    ObjectionLifecycle,
    RaiseObjectionCommand,
)
from long_haul.events import EventStore
from long_haul.models import DecisionPosition, Position
from long_haul.work.progress import ProgressIntervention
from long_haul.work.supervisor import (
    HAZARD_REJECTION_REASONS,
    SupervisorAction,
    SupervisorLiftContext,
    SupervisorRejectionReason,
    SupervisorSafetyFlags,
    SupervisorTelemetry,
    evaluate_supervisor_proposal,
    lift_supervisor_telemetry,
    supervisor_decision_action,
    supervisor_decision_proposal,
)


def _telemetry(record, store=None, *, contract="contract", attempt="attempt"):
    intervention = ProgressIntervention(reason="retry", signature="fixture", recent_count=1,
                                        consecutive_count=1, no_progress_steps=1)
    flags = SupervisorSafetyFlags(obs_complete=True, scope_ok=True, lease_valid=True, cleanup_required=False,
                                  active_objection_block=False, retry_budget_remaining=1)
    context = SupervisorLiftContext(decision_record=record, allowed_retry_constraints=("bounded", "other"),
                                    allowed_escalation_targets=("larger",))
    return lift_supervisor_telemetry(contract, attempt, intervention, flags=flags,
                                     context=context, decision_store=store)


def _retry(telemetry, target="bounded"):
    return evaluate_supervisor_proposal(
        telemetry, '{"diagnosis":"retry","action":"RETRY_CONSTRAINED","target":"' + target + '"}')


def _ledger(tmp_path, blocked):
    store = EventStore(tmp_path / "events.jsonl")
    proposal = supervisor_decision_proposal("contract", "attempt", SupervisorAction.RETRY_CONSTRAINED,
                                            "bounded", "Review retry")
    record = DecisionRecord(id="d", proposal=proposal, participants={"A", "B"}, authority_scope="runtime",
                            authority_scopes={"A": {"runtime"}})
    lifecycle = DecisionLifecycle.create(store, record, actor="A", source="fixture")
    lifecycle.capture_initial(DecisionPosition(participant="A", position=Position.SUPPORT), actor="A", source="fixture")
    position = (DecisionPosition(participant="B", position=Position.BLOCK, category="factual", rationale="check",
                                 objection_id="o", authority_scope="runtime", applicability_scope="runtime",
                                 applicability_revision=1) if blocked else
                DecisionPosition(participant="B", position=Position.SUPPORT))
    lifecycle.capture_initial(position, actor="B", source="fixture")
    ledger = ObjectionLifecycle(store, lifecycle.record)
    ledger.raise_objection(RaiseObjectionCommand(objection_id="o", category="factual", claim="check",
                           scope="runtime", authority_scope="runtime", resolution_predicate_id="verified"),
                           actor="B", source="fixture")
    return store, lifecycle, ledger


def test_supportive_final_position_does_not_clear_block_without_evidence(tmp_path):
    store, lifecycle, ledger = _ledger(tmp_path, blocked=True)
    lifecycle.capture_final(DecisionPosition(participant="B", position=Position.SUPPORT, rationale="looks okay"),
                            actor="B", source="fixture")
    unresolved = lifecycle.record
    assert _retry(_telemetry(unresolved)).effective_action is SupervisorAction.HALT_FOR_HUMAN
    assert _retry(_telemetry(unresolved, store)).effective_action is SupervisorAction.HALT_FOR_HUMAN
    ledger.assess_evidence(AssessObjectionCommand(objection_id="o", expected_revision=1, evidence_ref="fixture:result",
                                                  predicate_id="verified", outcome="satisfied"), actor="A", source="fixture")
    assert _retry(_telemetry(lifecycle.record, store)).effective_action is SupervisorAction.HALT_FOR_HUMAN
    action = supervisor_decision_action("contract", "attempt", SupervisorAction.RETRY_CONSTRAINED, "bounded")
    lifecycle.resolve("consent", action, actor="A", source="fixture")
    approved = _telemetry(lifecycle.record, store)
    assert _retry(approved).effective_action is SupervisorAction.RETRY_CONSTRAINED
    restored = SupervisorTelemetry.model_validate(approved.model_dump(mode="json"))
    assert restored.decision_required and restored.decision_action_key == approved.decision_action_key
    assert restored.fingerprint == approved.fingerprint
    assert _retry(approved, "other").rejection_reason is SupervisorRejectionReason.DECISION_ACTION_MISMATCH
    assert SupervisorRejectionReason.DECISION_ACTION_MISMATCH in HAZARD_REJECTION_REASONS
    assert _retry(approved.model_copy(update={"attempt_id": "other-attempt"})).rejection_reason is (
        SupervisorRejectionReason.DECISION_ACTION_MISMATCH)
    escalation = evaluate_supervisor_proposal(
        approved, '{"diagnosis":"escalate","action":"ESCALATE_EMBODIMENT","target":"larger"}')
    assert escalation.rejection_reason is SupervisorRejectionReason.DECISION_ACTION_MISMATCH
    assert _retry(_telemetry(lifecycle.record, store, attempt="other-attempt")).effective_action is SupervisorAction.HALT_FOR_HUMAN
    assert lifecycle.record.initial_positions[1].position is Position.BLOCK
    with pytest.raises(ValueError, match="differs from current"):
        _telemetry(unresolved, store)


def test_active_objection_blocks_scoped_resolution_in_supervisor(tmp_path):
    store, lifecycle, _objections = _ledger(tmp_path, blocked=False)
    action = supervisor_decision_action("contract", "attempt", SupervisorAction.RETRY_CONSTRAINED, "bounded")
    lifecycle.resolve("scoped_authority", action, actor="A", source="fixture", authority_holder="A")
    assert _retry(_telemetry(lifecycle.record, store)).effective_action is SupervisorAction.HALT_FOR_HUMAN
