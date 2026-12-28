---
schema_version: 1
document_id: pilot/capture
role: feature
feature_id: capture
revision: 1
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: candidate-review
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm]
---

# Capture

## Product description

Prepare an offline list of actions.

## Actors and acceptance scenarios

| Story | Actor and outcome | Independent acceptance scenarios |
| --- | --- | --- |
| US1 | An operator reviews tasks. | AS1: Return a string with all whitespace runs replaced by single spaces, trimming ends. Preserve case. None becomes empty. |

## Functional requirements

| ID | Required observable behavior |
| --- | --- |
| FR-001 | Return a string with all whitespace runs replaced by single spaces, trimming ends. Preserve case. None becomes empty. |
| FR-002 | Input is a list of (id, title) pairs with nonempty string IDs. Return a list of (id, normalized title) tuples. Keep only the first nonblank title per ID in encounter order. Do not change records. |

## Success criteria

| ID | Observable measure |
| --- | --- |
| SC-001 | All independent cases pass. |

## Boundaries

No network, external state or invalid types.
