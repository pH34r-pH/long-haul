---
schema_version: 1
document_id: long-haul/overview
role: overview
revision: 1
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: unspecified
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm]
---

# Long Haul

Long Haul is the portable runtime and public contract set for heterogeneous local inference crews: typed vessels and crew, a topology-aware scheduler, append-only provenance and dissent-preserving decisions, and bounded work with externally checkable acceptance. Its contracts live in `docs/`, `contracts/`, the code under `src/long_haul/` and its tests, and `AGENTS.md` maps them.

This living specification is onboarded one area at a time. The [event-derived work checkpoints](features/work-checkpoints/index.md) are the first specified area. Every other area, including the event store, work contracts, the supervisor and harness, progress analysis, repository evaluation, the scheduler, discovery, every adapter, the contracts and the reference infrastructure, is explicitly unspecified here until it is onboarded; its authority remains its existing documentation, code and tests.
