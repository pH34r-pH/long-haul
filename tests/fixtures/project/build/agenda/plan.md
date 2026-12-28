---
artifact: implementation-plan
revision: 1
acceptance: candidate-review
---

# agenda plan

## Implementation targets and direct path

Use pure Python functions.

## Public interface

select_today(records, needs, done, limit), agenda(records, needs, done, limit)

## T001

FR-001, SC-001. Call collect(records) then eligible on collected IDs. Keep the corresponding tuples. Apply the limit last.

## T002

FR-002, SC-001. Call select_today once. Use enumeration and join the formatted titles with newlines.
