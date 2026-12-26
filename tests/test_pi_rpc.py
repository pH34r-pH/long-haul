import pytest

from long_haul.adapters.pi_rpc import (
    PI_PACKAGE_NAME,
    PI_PACKAGE_VERSION,
    PI_SOURCE_ARCHIVE_SHA256,
    PI_UPSTREAM_REPOSITORY,
    PI_UPSTREAM_REVISION,
    attempt_step_from_pi_event,
    pi_prompt,
    pi_tools_for_contract,
)
from long_haul.work import (
    AcceptancePredicate,
    PredicateKind,
    ProgressKind,
    ProgressMonitor,
    ProgressPolicy,
    TaskDigest,
    WorkBudget,
    WorkContract,
)


def contract(capabilities):
    return WorkContract(
        contract_id="wc-pi",
        mission_id="mission-pi",
        objective="repair the bounded fixture",
        context="preserve public behavior",
        allowed_paths=["fixture"],
        capabilities=capabilities,
        budget=WorkBudget(wall_seconds=60),
        success_predicates=[
            AcceptancePredicate(
                predicate_id="tests",
                kind=PredicateKind.TEST,
                description="fixture tests pass",
                command=["pytest"],
            )
        ],
    )


def test_pi_pin_is_explicit():
    assert PI_PACKAGE_NAME == "@earendil-works/pi-coding-agent"
    assert PI_PACKAGE_VERSION == "1.5.2"
    assert PI_UPSTREAM_REPOSITORY == "https://github.com/earendil-works/pi"
    assert PI_UPSTREAM_REVISION == "b4afdddf44e059c67ccf5097e5317d913521b470"
    assert (
        PI_SOURCE_ARCHIVE_SHA256
        == "da14b72e5d674959b64fc541e4a9241ac9fcdfa243431479119d3edb598b2231"
    )


def test_capabilities_map_to_native_pi_allowlist():
    assert pi_tools_for_contract(contract([])) == []
    assert pi_tools_for_contract(contract(["read"])) == ["read"]
    assert pi_tools_for_contract(contract(["read", "edit"])) == ["edit", "write", "read"]
    for capability in ("test", "shell"):
        with pytest.raises(ValueError):
            pi_tools_for_contract(contract(["read", capability]))


def test_prompt_uses_contract_and_bounded_digest():
    item = contract(["read"])
    digest = TaskDigest(
        contract_id=item.contract_id,
        text="Remaining subgoals:\n- inspect failure",
        max_chars=200,
    )
    rendered = pi_prompt(item, digest)
    assert "repair the bounded fixture" in rendered
    assert "preserve public behavior" in rendered
    assert "inspect failure" in rendered


def test_actual_upstream_tool_end_shape_translates_to_attempt_step():
    event = {
        "type": "tool_execution_end",
        "toolCallId": "call-1",
        "toolName": "edit",
        "result": {"content": [{"type": "text", "text": "done"}], "details": {}},
        "isError": False,
    }
    step = attempt_step_from_pi_event(event, "session-1:call-1")
    assert step.action == "edit"
    assert step.progress is ProgressKind.STATE_CHANGE
    assert step.arguments == {}


def test_non_completion_event_is_ignored():
    assert (
        attempt_step_from_pi_event(
            {"type": "tool_execution_start", "toolName": "read"},
            "1",
        )
        is None
    )


@pytest.mark.parametrize("allowance, first_failure", [(2, "consecutive_repeated_action"), (3, None)])
def test_pi_verification_budget_and_failure_pairs(allowance, first_failure):
    policy = ProgressPolicy(verification_allowance=allowance, consecutive_limit=2, repeated_call_limit=2)
    monitor = ProgressMonitor(policy)
    reasons = []
    for index, failed in enumerate((False, False, False, True, True)):
        event = {
            "type": "tool_execution_end", "toolName": "bash", "isError": failed,
            "result": {"details": {"fingerprint": "same-failure" if failed else "ok"}},
        }
        signal = monitor.observe(attempt_step_from_pi_event(event, str(index)))
        reasons.append(signal.reason if signal else None)

    # A third success with only two credits starts a new idle streak. With three it breaks the streak.
    assert reasons == [None, None, None, first_failure, "repeated_failure_pair"]
    assert monitor.state.verification_credit == 0
    assert monitor.state.no_progress_steps == 5 - allowance
