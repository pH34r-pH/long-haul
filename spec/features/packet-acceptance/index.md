---
schema_version: 1
document_id: long-haul/packet-acceptance
role: feature
feature_id: packet-acceptance
revision: 1
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: candidate-review
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm, brownfield-characterized]
---

# Generic evidence packet acceptance

## Product description

A caller evaluates one candidate against the work contract admitted for an
attempt. A later reader can verify the same decision from retained evidence
and an independently selected context. A new contract, evaluator, attempt
or candidate needs new evidence. Old packets remain readable.

## Actors and acceptance scenarios

| Story | Actor and outcome | Independent acceptance scenarios |
| --- | --- | --- |
| PA-US1 | A checker runs the admitted predicates. | `AS1:` Each action has one meaning. A missing artifact cannot pass because a separate command succeeded. `AS2:` A change to the target during evaluation prevents acceptance. |
| PA-US2 | An operator replays a decision. | `AS1:` An unchanged pass is accepted. `AS2:` Changing a command, budget, scope, evaluator, attempt or candidate with the same contract ID results in incomplete evidence. |
| PA-US3 | A history reader opens an earlier packet. | `AS1:` A v1 record can be read without a fabricated fingerprint. `AS2:` Contradictory summaries and duplicate observations never certify a pass. |

## Functional requirements

| ID | Requirement |
| --- | --- |
| PA-FR-001 | Generic evaluation must freeze the validated contract before checking a candidate. The wall budget is a finite positive number of seconds. The v2 fingerprint covers every serialized contract field including nested predicates, scope and budget. |
| PA-FR-002 | A command and an artifact path on the same predicate must stop generic evaluation and local preflight before any check runs. The contract remains readable. Previously recorded passes with ambiguous actions cannot establish acceptance. |
| PA-FR-003 | Before and after candidate fingerprints must match the candidate supplied by the reader. An independent evaluator identity and attempt ID must agree with the packet. A different contract ID is an input error. |
| PA-FR-004 | Checks must cover the exact predicate IDs and commands with no duplicates. Verified and unresolved lists must agree with the check states. A reference to a separate repository evaluator cannot be completed by a generic checker. |
| PA-FR-005 | A matching failure rejects the work. Unknown or stale evidence leaves the decision incomplete. Only a complete, matching set of passes establishes acceptance. A v1 packet remains historical evidence. |

## Success criteria

| ID | Observable measure |
| --- | --- |
| PA-SC-001 | All independent packet cases pass, including unchanged replay, candidate drift, command substitution, mixed actions, legacy packets and conflicting evidence. |

## Boundaries

The caller controls candidate identity, evaluator trust and isolation.
A fingerprint does not authenticate the producer. Reading a packet does
not invoke a candidate command. Repository-specific sealed verdicts, worker
admission, publication and deployment remain separate decisions. See the
repository evaluator documentation in `docs/repository-evaluation.md` and the
[checkpoint specification](../work-checkpoints/index.md).
