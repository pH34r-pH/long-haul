---
artifact: independent-test-contract
revision: 1
acceptance: candidate-review
---

# dependencies tests

| Case | Requirements | Stimulus | Expected observable result |
| --- | --- | --- | --- |
| CASE-001 | FR-001, SC-001 | 'b', {'b':['a']}, set() | False |
| CASE-002 | FR-002, SC-001 | ['c','b','c','a'], {}, {'b'} | ['c','a'] |
