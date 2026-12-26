---
artifact: implementation-plan
revision: 1
acceptance: candidate-review
---

# Generic evidence packet acceptance plan

## Implementation targets and direct path

The packet reader and runner live in `src/long_haul/work/evaluator.py`.
The runner snapshots a validated contract, copies the check arguments
and samples the target identity twice. The fingerprint in `contracts.py`
uses canonical JSON with sorted keys and all validated defaults. These
steps supply PA-FR-001 and PA-FR-003.

The shared `WorkBudget` accepts positive integer and floating-point seconds.
It rejects booleans, strings, non-finite numbers and nonpositive budgets
before the contract can be fingerprinted. Validated seconds retain their
existing numeric representation.

For PA-FR-002 the contract reports a mixed command and artifact path.
The generic runner and `local_executor.py` check the entire list before
running any action. The common work reducer treats a prior mixed pass as
incomplete. Preserve the historical contract representation.

For PA-FR-004 and PA-FR-005 the reader revalidates the packet, compares
its binding to the expected context and delegates the verified predicate
states to the existing work reducer. A duplicate observation or an
unrelated contract is invalid input. An incomplete result remains an
inspectable result.

## Public interface

`EvaluationRunner.evaluate` emits a v2 packet and a decision.
`read_evidence_packet` reads v1 and v2. `evaluate_packet` takes the
current candidate fingerprint and separately supplied evaluator and
attempt. A caller that needs both a command and a file uses two distinct
success predicates. No contract migration or new store is required.
