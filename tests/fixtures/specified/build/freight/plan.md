---
artifact: implementation-plan
revision: 1
acceptance: candidate-review
---

# freight plan

## Implementation targets and direct path

Use standard Python, pure functions without shared state.

## Public interface

units(grams), quote(grams)

## T001

FR-001, SC-001. Use integer ceiling division, including exact multiples.

## T002

FR-002, SC-001. Call units(grams) once. Handle zero before applying the fee. Clamp the final sum.
