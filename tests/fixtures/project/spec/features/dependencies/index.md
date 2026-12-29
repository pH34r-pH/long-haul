---
schema_version: 1
document_id: pilot/dependencies
role: feature
feature_id: dependencies
revision: 1
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: candidate-review
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm]
---

# Dependencies

## Product description

Prepare an offline list of actions.

## Actors and acceptance scenarios

| Story | Actor and outcome | Independent acceptance scenarios |
| --- | --- | --- |
| US1 | An operator reviews tasks. | AS1: needs maps IDs to lists of prerequisite IDs. done is a set of finished IDs. Return a boolean. A key is ready only if unfinished and all prerequisites are finished. Missing mapping means no prerequisites. |

## Functional requirements

| ID | Required observable behavior |
| --- | --- |
| FR-001 | needs maps IDs to lists of prerequisite IDs. done is a set of finished IDs. Return a boolean. A key is ready only if unfinished and all prerequisites are finished. Missing mapping means no prerequisites. |
| FR-002 | Return a list of every ready ID from the given list of IDs in input order. Each eligible ID occurs once, at its first position. |

## Success criteria

| ID | Observable measure |
| --- | --- |
| SC-001 | All independent cases pass. |

## Boundaries

No network, external state or invalid types.
