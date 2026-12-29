---
artifact: independent-test-contract
revision: 1
acceptance: candidate-review
---

# freight tests

| Case | Requirements | Stimulus | Expected observable result |
| --- | --- | --- | --- |
| CASE-001 | FR-001, SC-001 | 0, 1, 249, 250, 251, 750 grams | 0, 1, 1, 1, 2, 3 blocks |
| CASE-002 | FR-002, SC-001 | 0, 1, 251, 2001 grams | 0, 57, 74, 180 cents |
