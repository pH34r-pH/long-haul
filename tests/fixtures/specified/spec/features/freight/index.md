---
schema_version: 1
document_id: pilot/freight
role: feature
feature_id: freight
revision: 1
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: candidate-review
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm]
---

# Freight

## Product description

The service quotes parcels in whole cents. units(grams) rounds a nonnegative integer weight up to whole 250 gram blocks. Zero weighs nothing and uses zero blocks. quote(grams) uses units, charges 17 cents per block and adds a 40 cent handling fee only for nonempty shipments. The total never exceeds 180 cents.

## Actors and acceptance scenarios

| Story | Actor and outcome | Independent acceptance scenarios |
| --- | --- | --- |
| US1 | A client uses the public functions. | AS1: The service rounds nonnegative integer grams up to whole 250 gram blocks. Zero gives zero. |

## Functional requirements

| ID | Required observable behavior |
| --- | --- |
| FR-001 | The service rounds nonnegative integer grams up to whole 250 gram blocks. Zero gives zero. |
| FR-002 | The service returns whole cents for nonnegative integer grams. Zero is free. Other weights cost 17 per block plus 40 once, capped at 180 total. |

## Success criteria

| ID | Observable measure |
| --- | --- |
| SC-001 | All independent cases pass. |

## Boundaries

No persistence or invalid input handling.
