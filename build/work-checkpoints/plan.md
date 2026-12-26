---
artifact: implementation-plan
revision: 2
acceptance: candidate-review
---

# Work checkpoints implementation plan

This plan owns the technical choices for the event-derived work checkpoints. Behavior and acceptance live in the feature specification; requirements are referenced by ID. `src/long_haul/work/AGENTS.md` stays the authority for the work boundary around this module.

## Implementation targets and direct path

**Component and consumers.** `src/long_haul/work/checkpoints.py` implements WC-FR-001 through WC-FR-013 as one Python module of Pydantic models and plain functions. The real consumers are `src/long_haul/work/harness.py`, whose resume path calls `resume_session` and hashes the checkpoint it is given; `src/long_haul/work/supervisor.py`, which checks that a digest and a checkpoint name the same contract as the telemetry; `src/long_haul/adapters/pi_rpc.py`, which places a digest in the worker prompt; and the package exports in `src/long_haul/work/__init__.py`. `materialize_checkpoint` and `render_digest` have no production caller in `src` today; callers are tests and the documented resume procedure in `docs/harness-trajectories.md`.

**Current and target implementation.** The implementation is Python 3.11 or later using Pydantic 2 models and the standard library. This is the accepted implementation decision; no port is planned.

**Reuse.** `pydantic.BaseModel` and `Field` provide the non-empty and range validation, `uuid.uuid4` provides default session identifiers, and `long_haul.events.store.Event` and `long_haul.work.repository_models.RepositoryContextSummary` are the shared types for events and the context summary.

**Direct path and state.** Materialization is a single left-to-right reduction over the events: it filters by the contract identifier in each payload, advances the covered event, and applies one small handler per event type to a fresh checkpoint. A local set records unique facts. An insertion-ordered mapping tracks failures by their full identifier, moving replacements to the end. Format unresolved entries once after the fold so delimiters in identifiers never influence identity. Rebuild affected projections from the original log. Persisted checkpoint and event schemas remain unchanged. The digest renderer is a pure function of a checkpoint and a limit that walks the fixed section list, trying each item newest first against the limit. Session resumption copies identity fields into a new session. No function reads or writes storage, the clock or the network.

**Layer dispositions.**

| Layer | Disposition | Duty |
| --- | --- | --- |
| Checkpoint, digest and session models | Retain | Shapes and validation (WC-FR-001). |
| Event reduction | Retain | Contract scoping and one handler per work event type (WC-FR-002 to WC-FR-009). |
| Digest rendering | Retain | Section order, item format and the hard bound (WC-FR-010 to WC-FR-012). |
| Session resumption | Retain | New session identity with preserved work identity (WC-FR-013). |
| Event log, contracts, supervisor, harness, progress | Preserve as an external boundary | Specified by `src/long_haul/work/AGENTS.md` and their tests. |

**Objective and preserved acceptance.** Preserve every requirement. A checkpoint must stay a rebuildable projection of the log, never an authority, and a digest must never exceed its limit; any doubt fails closed.

**Unresolved decisions and local discretion.** Local discretion covers helper names and the order of the per-type handlers, which does not change the result. Three observations remain open for owner review. A digest is marked truncated only when an item was omitted, so a header cut at the limit with no items is not marked. A repository-context event without a valid summary makes the whole rebuild raise, so one malformed event blocks the checkpoint for its contract. A fact is deduplicated by its exact trimmed text, so two facts differing only in case or inner spacing are both kept.

## Public interface

Other code relies on these names and formats.

- **Functions.** `materialize_checkpoint(contract_id, events) -> WorkCheckpoint`, `render_digest(checkpoint, max_chars=4000) -> TaskDigest` and `resume_session(previous, checkpoint) -> WorkSession`, all exported from `long_haul.work`.
- **Models.** `WorkCheckpoint` with `contract_id`, `facts`, `active_constraints`, `completed_subgoals`, `remaining_subgoals`, `unresolved_failures`, `artifact`, `through_event_id`, `repository_context` and `schema_version` fixed at 1; `CheckpointFact` and `ArtifactState` with their source event identifiers; `TaskDigest` with `contract_id`, `text`, `max_chars`, `truncated`, `omitted_items`, `context_manifest` and `context_omissions`; and `WorkSession` with `session_id`, `contract_id`, `crew_id`, `execution_plan_id`, `resumed_from_session_id` and `checkpoint_through_event_id`. The harness records a digest of the checkpoint's JSON form, so field names and order are part of the interface.
- **Event types read.** `work_fact`, `work_constraint`, `work_subgoal`, `work_failure`, `work_failure_resolved`, `work_artifact_verified` and `work_repository_context`, each with a payload carrying `contract_id`. Other event types only advance the covered event.
- **Error text.** `checkpoint contract does not match session contract` from resumption, and Pydantic validation errors from the models.
- **Change gate.** The `test` job of `.github/workflows/ci.yml` runs the whole suite, which includes the checkpoint and specification cases, and a step in the same job checks the specification layout and onboarding record.

## Prior-art decisions

Deriving working state by folding an append-only log is the standard event-sourcing pattern, and making the fold idempotent and its set-valued parts order-independent lets a replay and a live reader agree. Dropping whole items to meet a size bound keeps every remaining line meaningful to a small-context reader. No code is copied.
