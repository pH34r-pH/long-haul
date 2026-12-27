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

The [event-derived checkpoint](features/work-checkpoints/index.md) mapping covers resumption. The [generic evidence packet](features/packet-acceptance/index.md) mapping is proposed for review. It covers which work a result can certify. The event store, repository evaluator, supervisor, scheduler and other areas keep their existing documentation, code and tests as authority.
