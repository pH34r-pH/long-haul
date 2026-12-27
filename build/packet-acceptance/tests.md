---
artifact: independent-test-contract
revision: 1
acceptance: candidate-review
---

# Generic evidence packet acceptance tests

Run `python -m pytest -q tests/test_packet_acceptance_spec.py tests/test_evaluator.py`.
The tests supply their own expected identities and read-only targets.

| Case | Requirements | Stimulus | Expected observable result |
| --- | --- | --- | --- |
| PA-001 | PA-FR-001, PA-SC-001 | Independently hash a nested contract. Alter the original scope, budget, failure predicate or command while retaining its ID. Exercise integer and fractional wall seconds, booleans, strings, infinity, NaN and nonpositive limits. | The original digest agrees, and no modified contract receives the prior pass. Only finite positive numeric wall budgets validate. |
| PA-002 | PA-FR-002, PA-SC-001 | Combine an artifact path and a passing command after an ordinary check. Try generic evaluation, local preflight and a previously recorded pass. Then split the requirements. | No target method runs for the mixed input. The old pass is incomplete. The separate missing file rejects the work. |
| PA-003 | PA-FR-003, PA-SC-001 | Change the target during a check. Supply a substituted evaluator, missing attempt or different contract. | Neither candidate can reuse a moving result. Missing or mismatched context prevents acceptance. A different contract ID raises an input error. |
| PA-004 | PA-FR-004, PA-SC-001 | Remove, duplicate or relabel a check, contradict a summary or report a repository-only predicate as passed. | Duplicate observations raise an error. Each other contradiction prevents acceptance. |
| PA-005 | PA-FR-005, PA-SC-001 | Reopen v1 and v2 observations under the original context. Supply a failing state, an unknown state and complete passing states. | Only the complete v2 pass succeeds. The failure rejects, and unknown and legacy observations stay incomplete. |
