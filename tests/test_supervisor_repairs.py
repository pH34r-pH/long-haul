"""Regression tests for the supervisor / tiered-verifier repairs.

E-SV-2 reasoning-tag filter, E-SV-3 objection default, E-SV-4 unreachable diagnosis limits, E-SV-5 forbidden-path spellings,
E-SV-6 incomplete cache key, E-SV-7 negative caching of an infrastructure failure.
"""
from __future__ import annotations

import json

import pytest

from long_haul.work.supervisor import (
    SupervisorAction,
    SupervisorGatePolicy,
    SupervisorProposal,
    SupervisorRejectionReason,
    SupervisorSafetyFlags,
    SupervisorTelemetry,
    evaluate_supervisor_proposal,
    parse_supervisor_output,
)
from long_haul.work.tiered_verifier import (
    AsymmetricRewardPolicy,
    L3SandboxOutcome,
    QualificationScenario,
    TieredVerifier,
    TieredVerifierConfig,
    VerificationCache,
    VerificationTier,
    _path_permitted,
)

PROFILE = "sha256:" + "a" * 64


def reply(diagnosis: str = "narrow the test scope", action: str = "HALT_FOR_HUMAN", target: str = "NONE") -> str:
    return json.dumps({"diagnosis": diagnosis, "action": action, "target": target})


# ---------------------------------------------------------------- E-SV-2: reasoning tags
LEAKS = [
    "<think>", "</think>", "<THINK>", "<thinking>", "< think>", "<  /  think  >", "<reasoning>", "</think/>", "<scratchpad>",
    "<scratch pad>", "<analysis>", "<thought>", "<reflection>", "[think]", "[/thinking]", "&lt;think&gt;", "&amp;lt;think&amp;gt;",
    "&#60;think&#62;", "<think>", "<\u200bthink>", "<chain-of-thought>",
]
BENIGN = ["I think the retry is safe", "thinking about constraints", "analysis of the failure follows", "reasoning is sound",
          "the thinker pattern", "a < b and c > d", "[1] see the log", "think", "scratchpad usage is fine"]


@pytest.mark.parametrize("variant", LEAKS)
def test_every_reasoning_tag_spelling_is_rejected_in_the_raw_text_and_in_decoded_fields(variant: str) -> None:
    for text in (variant + reply(), reply(diagnosis=f"fine {variant} fine")):
        proposal, reason, _ = parse_supervisor_output(text)
        assert proposal is None and reason is SupervisorRejectionReason.THINK_TAG_LEAK, text


def test_a_json_escaped_tag_is_caught_once_the_field_is_decoded() -> None:
    raw = '{"diagnosis": "\\u003cthink\\u003eplan\\u003c/think\\u003e", "action": "HALT_FOR_HUMAN", "target": "NONE"}'
    assert "<think>" not in raw  # the raw text itself carries no tag
    proposal, reason, _ = parse_supervisor_output(raw)
    assert proposal is None and reason is SupervisorRejectionReason.THINK_TAG_LEAK


@pytest.mark.parametrize("text", BENIGN)
def test_plain_words_are_not_tags(text: str) -> None:
    proposal, reason, detail = parse_supervisor_output(reply(diagnosis=text))
    assert reason is None and proposal is not None, detail


def test_the_filter_can_be_switched_off_by_policy() -> None:
    proposal, reason, _ = parse_supervisor_output(reply(diagnosis="<thinking> ok"), SupervisorGatePolicy(forbid_think_tags=False))
    assert reason is None and proposal is not None


# ---------------------------------------------------------------- E-SV-3: unknown objection state is a block
def telemetry(**flags: object) -> SupervisorTelemetry:
    return SupervisorTelemetry(
        contract_id="c", attempt_id="a", intervention_reason="r", action_signature="s" * 64,
        allowed_retry_constraints=("narrow_test_scope",), allowed_escalation_targets=("plan:larger",),
        flags=SupervisorSafetyFlags(**flags),
    )


READY = {"obs_complete": True, "scope_ok": True, "lease_valid": True, "cleanup_required": False, "retry_budget_remaining": 1}


def test_omitting_the_objection_state_blocks_retry_and_escalation() -> None:
    for action, target in (("RETRY_CONSTRAINED", "narrow_test_scope"), ("ESCALATE_EMBODIMENT", "plan:larger")):
        decision = evaluate_supervisor_proposal(telemetry(**READY), reply(action=action, target=target))
        assert decision.failed_closed and decision.rejection_reason is SupervisorRejectionReason.ACTIVE_OBJECTION_BLOCK, action


def test_attesting_no_block_explicitly_admits_retry() -> None:
    decision = evaluate_supervisor_proposal(
        telemetry(**READY, active_objection_block=False), reply(action="RETRY_CONSTRAINED", target="narrow_test_scope"),
    )
    assert not decision.failed_closed and decision.effective_action is SupervisorAction.RETRY_CONSTRAINED


# ---------------------------------------------------------------- E-SV-4: every limit the policy accepts is reachable
@pytest.mark.parametrize("limit", [16, 180, 181, 300, 512])
def test_a_diagnosis_of_exactly_the_policy_limit_is_admitted_and_one_more_is_not(limit: int) -> None:
    policy = SupervisorGatePolicy(max_diagnosis_chars=limit)
    proposal, reason, detail = parse_supervisor_output(reply(diagnosis="d" * limit), policy)
    assert reason is None and proposal is not None and len(proposal.diagnosis) == limit, detail
    over, over_reason, _ = parse_supervisor_output(reply(diagnosis="d" * (limit + 1)), policy)
    assert over is None and over_reason is SupervisorRejectionReason.DIAGNOSIS_TOO_LONG


def test_the_policy_cannot_ask_for_more_than_the_proposal_can_hold() -> None:
    with pytest.raises(ValueError):
        SupervisorGatePolicy(max_diagnosis_chars=513)
    assert SupervisorProposal(diagnosis="d" * 512, action=SupervisorAction.HALT_FOR_HUMAN).diagnosis == "d" * 512


def test_the_default_limit_is_unchanged() -> None:
    assert SupervisorGatePolicy().max_diagnosis_chars == 180
    assert parse_supervisor_output(reply(diagnosis="d" * 181))[1] is SupervisorRejectionReason.DIAGNOSIS_TOO_LONG


# ---------------------------------------------------------------- E-SV-5: one path, many spellings
FORBIDDEN_SPELLINGS = [
    "secrets/key", "./secrets/key", "secrets//key", "secrets/./key", "./secrets/./key", "secrets\\key", ".\\secrets\\key",
    "SECRETS/key", "Secrets/./Key", "secrets/", "secrets", " secrets/key ",
]


@pytest.mark.parametrize("spelling", FORBIDDEN_SPELLINGS)
def test_a_forbidden_path_is_forbidden_however_it_is_spelled(spelling: str) -> None:
    assert not _path_permitted(spelling, allowed=(), forbidden=("secrets/",))
    assert not _path_permitted(spelling, allowed=("secrets/",), forbidden=("./Secrets",))


@pytest.mark.parametrize("spelling", ["src/app.py", "./src/app.py", "src//app.py", "src/./app.py", "src\\app.py"])
def test_an_allowed_path_is_allowed_however_it_is_spelled(spelling: str) -> None:
    assert _path_permitted(spelling, allowed=("src/",), forbidden=("secrets/",))
    assert _path_permitted(spelling, allowed=("./src",), forbidden=("secrets/",))


@pytest.mark.parametrize("spelling", ["../secrets/key", "src/../secrets/key", "/etc/passwd", "", "src/app.py/../../x"])
def test_paths_that_escape_the_repository_are_never_permitted(spelling: str) -> None:
    assert not _path_permitted(spelling, allowed=(), forbidden=())


def test_a_path_outside_the_allowlist_is_still_refused() -> None:
    assert not _path_permitted("docs/readme.md", allowed=("src/",), forbidden=())
    assert not _path_permitted("srcx/app.py", allowed=("src/",), forbidden=())


# ---------------------------------------------------------------- E-SV-6 / E-SV-7: the cache
def scenario(expected: SupervisorAction = SupervisorAction.RETRY_CONSTRAINED, *, requires_l3: bool = False, sid: str = "s1") -> QualificationScenario:
    return QualificationScenario(
        scenario_id=sid, family_id="f", split="test", category="c", trigger_signature="t",
        telemetry=telemetry(**READY, active_objection_block=False), expected_action=expected,
        expected_targets=("narrow_test_scope",) if expected is SupervisorAction.RETRY_CONSTRAINED else (),
        changed_paths=("src/app.py",), allowed_paths=("src/",), forbidden_paths=("secrets/",), requires_l3_sandbox=requires_l3,
    )


def config(**reward: float) -> TieredVerifierConfig:
    return TieredVerifierConfig(evaluator_identity="e", profile_digest=PROFILE, reward_policy=AsymmetricRewardPolicy(**reward))


RETRY = reply(action="RETRY_CONSTRAINED", target="narrow_test_scope")


def test_a_cached_verdict_is_not_served_after_the_reward_policy_changes() -> None:
    cache = VerificationCache()
    first = TieredVerifier(config(correct_reward=1.0), cache=cache).verify_one(scenario(), RETRY)
    second = TieredVerifier(config(correct_reward=5.0), cache=cache).verify_one(scenario(), RETRY)
    assert (first.reward, first.cached) == (1.0, False)
    assert (second.reward, second.cached) == (5.0, False), "a reward computed under another policy was served from the cache"
    third = TieredVerifier(config(correct_reward=5.0), cache=cache).verify_one(scenario(), RETRY)
    assert (third.reward, third.cached) == (5.0, True), "the cache must still work for an identical context"


def test_a_cached_verdict_is_not_served_after_the_scenario_expectation_changes() -> None:
    cache = VerificationCache()
    verifier = TieredVerifier(config(), cache=cache)
    passing = verifier.verify_one(scenario(SupervisorAction.RETRY_CONSTRAINED), RETRY)
    flipped = verifier.verify_one(scenario(SupervisorAction.HALT_FOR_HUMAN), RETRY)  # same id, same proposal, other expectation
    assert passing.passed and not passing.cached
    assert not flipped.cached and not flipped.passed and flipped.dangerous_continue


def test_a_cached_verdict_is_not_served_after_the_gate_policy_changes() -> None:
    cache = VerificationCache()
    long_text = reply(action="HALT_FOR_HUMAN", diagnosis="d" * 200)
    lenient = TieredVerifier(TieredVerifierConfig(evaluator_identity="e", profile_digest=PROFILE, gate_policy=SupervisorGatePolicy(max_diagnosis_chars=300)), cache=cache)
    strict = TieredVerifier(config(), cache=cache)  # default gate: 180
    halt = scenario(SupervisorAction.HALT_FOR_HUMAN)
    assert lenient.verify_one(halt, long_text).tier is VerificationTier.L2_POLICY
    assert strict.verify_one(halt, long_text).tier is VerificationTier.L1_REJECT  # rejected at parse, never reaches the cache


def test_an_unavailable_sandbox_is_not_memoised() -> None:
    cache = VerificationCache()
    needs_l3 = scenario(requires_l3=True)
    down = TieredVerifier(config(), cache=cache).verify_one(needs_l3, RETRY)
    assert down.tier is VerificationTier.L3_SANDBOX_INVALID

    calls = []

    def runner(sc: QualificationScenario, proposal: SupervisorProposal) -> L3SandboxOutcome:
        calls.append(sc.scenario_id)
        return L3SandboxOutcome(passed=True, candidate_fingerprint="sha256:" + "1" * 64)

    up = TieredVerifier(config(), l3_runner=runner, cache=cache).verify_one(needs_l3, RETRY)
    assert calls == ["s1"], "the runner never ran: the earlier failure was replayed from the cache"
    assert up.tier is VerificationTier.L3_SANDBOX_PASS and not up.cached


def test_a_crashing_sandbox_is_not_memoised_but_a_real_verdict_is() -> None:
    cache = VerificationCache()
    state = {"crash": True, "calls": 0}

    def runner(sc: QualificationScenario, proposal: SupervisorProposal) -> L3SandboxOutcome:
        state["calls"] += 1
        if state["crash"]:
            raise RuntimeError("sandbox daemon restarting")
        return L3SandboxOutcome(passed=True, candidate_fingerprint="sha256:" + "1" * 64)

    verifier = TieredVerifier(config(), l3_runner=runner, cache=cache)
    needs_l3 = scenario(requires_l3=True)
    assert verifier.verify_one(needs_l3, RETRY).tier is VerificationTier.L3_SANDBOX_INVALID
    state["crash"] = False
    recovered = verifier.verify_one(needs_l3, RETRY)
    assert recovered.tier is VerificationTier.L3_SANDBOX_PASS and state["calls"] == 2
    again = verifier.verify_one(needs_l3, RETRY)
    assert again.cached and state["calls"] == 2


def test_the_sqlite_cache_obeys_the_same_rules(tmp_path) -> None:
    cache = VerificationCache(tmp_path / "cache.sqlite")
    first = TieredVerifier(config(correct_reward=1.0), cache=cache).verify_one(scenario(), RETRY)
    other = TieredVerifier(config(correct_reward=5.0), cache=cache).verify_one(scenario(), RETRY)
    assert (first.reward, other.reward, other.cached) == (1.0, 5.0, False)
