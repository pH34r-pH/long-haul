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
    SupervisorAction,
    SupervisorLiftContext,
    SupervisorSafetyFlags,
    evaluate_supervisor_proposal,
    lift_supervisor_telemetry,
)


def _telemetry(record, store=None):
    intervention = ProgressIntervention(reason="retry", signature="fixture", recent_count=1,
                                        consecutive_count=1, no_progress_steps=1)
    flags = SupervisorSafetyFlags(obs_complete=True, scope_ok=True, lease_valid=True, cleanup_required=False,
                                  active_objection_block=False, retry_budget_remaining=1)
    context = SupervisorLiftContext(decision_record=record, allowed_retry_constraints=("bounded",))
    return lift_supervisor_telemetry("contract", "attempt", intervention, flags=flags,
                                     context=context, decision_store=store)


def _retry(telemetry):
    return evaluate_supervisor_proposal(
        telemetry, '{"diagnosis":"retry","action":"RETRY_CONSTRAINED","target":"bounded"}')


def _ledger(tmp_path, blocked):
    store = EventStore(tmp_path / "events.jsonl")
    record = DecisionRecord(id="d", proposal="p", participants={"A", "B"}, authority_scope="runtime",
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
    lifecycle.resolve("consent", "retry", actor="A", source="fixture")
    assert _retry(_telemetry(lifecycle.record, store)).effective_action is SupervisorAction.RETRY_CONSTRAINED
    assert lifecycle.record.initial_positions[1].position is Position.BLOCK
    with pytest.raises(ValueError, match="differs from current"):
        _telemetry(unresolved, store)


def test_active_objection_blocks_scoped_resolution_in_supervisor(tmp_path):
    store, lifecycle, _objections = _ledger(tmp_path, blocked=False)
    lifecycle.resolve("scoped_authority", "retry", actor="A", source="fixture", authority_holder="A")
    assert _retry(_telemetry(lifecycle.record, store)).effective_action is SupervisorAction.HALT_FOR_HUMAN
