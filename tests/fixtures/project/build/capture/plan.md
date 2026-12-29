---
artifact: implementation-plan
revision: 1
acceptance: candidate-review
---

# capture plan

## Implementation targets and direct path

Use pure Python functions.

## Public interface

normalize(title), collect(records)

## T001

FR-001, SC-001. Split on whitespace and join words. Handle None first.

## T002

FR-002, SC-001. Use normalize. A blank does not consume the ID.
