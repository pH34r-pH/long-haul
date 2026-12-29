---
artifact: implementation-plan
revision: 1
acceptance: candidate-review
---

# dependencies plan

## Implementation targets and direct path

Use pure Python functions.

## Public interface

ready(key, needs, done), eligible(keys, needs, done)

## T001

FR-001, SC-001. Use set membership for every prerequisite. No recursive traversal.

## T002

FR-002, SC-001. Use ready with the shared needs dict and done set. Do not mutate inputs.
