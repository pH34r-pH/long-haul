---
schema_version: 1
document_id: pilot/agenda
role: feature
feature_id: agenda
revision: 1
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: candidate-review
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm]
---

# Agenda

## Product description

Prepare an offline list of actions.

## Actors and acceptance scenarios

| Story | Actor and outcome | Independent acceptance scenarios |
| --- | --- | --- |
| US1 | An operator reviews tasks. | AS1: Return a list of up to limit (id, title) tuples for the first eligible collected tasks. Respect original order. Nonpositive integer limit yields []. No input mutation. |

## Functional requirements

| ID | Required observable behavior |
| --- | --- |
| FR-001 | Return a list of up to limit (id, title) tuples for the first eligible collected tasks. Respect original order. Nonpositive integer limit yields []. No input mutation. |
| FR-002 | Render select_today results as a single string with one line per task. Number from 1. Format each line as number, dot, space, title. No trailing newline. Return 'Clear' when empty. |

## Success criteria

| ID | Observable measure |
| --- | --- |
| SC-001 | All independent cases pass. |

## Boundaries

No network, external state or invalid types.
