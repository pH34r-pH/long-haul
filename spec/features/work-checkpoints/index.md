---
schema_version: 1
document_id: long-haul/work-checkpoints
role: feature
feature_id: work-checkpoints
revision: 2
target_status: mature-complete-product
approval_status: proposed
artifact_acceptance: candidate-review
delivery_status: designed-only
delivery_evidence: []
qualifiers: [living-spec-paradigm, brownfield-characterized]
---

# Work checkpoints: resumable state derived from events

This feature characterizes how a bounded work session is summarized and resumed. It describes `src/long_haul/work/checkpoints.py` as it behaves today: reducing the authoritative event log into a compact checkpoint, rendering that checkpoint as a size-bounded digest, and starting a resumed session that keeps the work's identity. Work contracts, the supervisor and harness that call these functions, progress analysis, repository evaluation, the event store itself and every adapter are outside this specification and keep their existing authority, including `src/long_haul/work/AGENTS.md`.

## Product description

A long piece of work can be interrupted and resumed, possibly by a different worker with a small context window. The event log is the only authority for what happened. A checkpoint is a disposable projection of that log: the facts learned, the constraints in force, the subgoals done and remaining, the failures not yet resolved, the last verified artifact and the repository context summary. It can always be rebuilt from the events and never becomes a second source of truth.

A digest is the checkpoint rendered as plain text for a worker whose context is limited. It lists the most important state first, the newest item first within each kind, and drops whole items rather than cutting one in half when the limit is reached, saying how many were dropped. A resumed session gets a new session identity but keeps the contract, crew and execution plan, and records which session and which event it continues from.

## Actors and acceptance scenarios

| Story | Actor and outcome | Independent acceptance scenarios |
| --- | --- | --- |
| WC-US1 | A resuming worker gets exactly the state of its contract | AS1: events of other contracts and events with no contract are ignored. AS2: facts, constraints, subgoals, failures, the verified artifact and the repository context are reduced in event order. AS3: the checkpoint records the last event of its contract that it covers. |
| WC-US2 | A worker with a small context window gets a bounded digest | AS1: the digest never exceeds the limit. AS2: whole items are dropped, newest kept first, and the count of dropped items is reported. AS3: the digest names the repository context manifest it relied on. |
| WC-US3 | A reviewer can trust the checkpoint is not new authority | AS1: rebuilding from the same events gives the same checkpoint and leaves the events untouched. AS2: a failure is open until a resolution event, a completed subgoal never returns to remaining, and the latest verified artifact wins. |
| WC-US4 | A supervisor resumes interrupted work | AS1: the new session has a fresh identity and the same contract, crew and plan. AS2: it records the previous session and the covered event. AS3: a checkpoint of another contract is refused. |

## Functional requirements

| ID | Required observable behavior |
| --- | --- |
| WC-FR-001 | A checkpoint is created empty for a contract: no facts, constraints, subgoals, failures, artifact, repository context or covered event, with schema version 1. The contract identifier, a fact's text and source event, and an artifact's fingerprint and source event must be non-empty, and any other schema version is refused. A work session has a fresh unique identifier by default and no crew, plan, predecessor or covered event. |
| WC-FR-002 | Materializing a checkpoint reads the events in order and considers only those whose payload names the contract; events of other contracts and events whose payload has no contract identifier are ignored entirely. The covered event is the last considered event, whatever its type, including types that change no state; with no considered event it is absent. |
| WC-FR-003 | A fact event adds its text, trimmed of surrounding whitespace, once. A text already recorded, a blank text and an event without text add nothing. A fact records the event that first stated it. A non-text value is recorded as its text form. |
| WC-FR-004 | A constraint event adds its trimmed text once, in order of first appearance. A repeated, blank or missing text adds nothing. |
| WC-FR-005 | A subgoal event names a trimmed text and a state. State `completed` adds the text to the completed list once and removes it from the remaining list. State `remaining` adds the text to the remaining list once unless it is already completed. A blank text, a missing text and any other or missing state change nothing. A completed subgoal never returns to remaining. |
| WC-FR-006 | A failure event records `<failure id>: <detail>` where the identifier defaults to the event's own identifier and the detail, trimmed, defaults to the identifier. A failure with the same identifier replaces the earlier entry and moves to the end. Use exact identities throughout. Identifiers may contain colons, spaces and other identifiers as prefixes. A resolution event removes only the entry for its complete identifier; one for an unknown or missing identifier changes nothing. A resolved failure can be recorded again. |
| WC-FR-007 | A verified-artifact event with a non-blank fingerprint replaces the current artifact with the trimmed fingerprint, the description exactly as given, empty if absent, and the event as its source. An event with a blank fingerprint changes nothing. |
| WC-FR-008 | A repository-context event replaces the current repository context summary with the validated summary in its payload. A summary that does not validate, or a missing summary, makes materialization fail instead of being skipped. |
| WC-FR-009 | Materialization is deterministic: the same events give an equal checkpoint, the input events are not modified, and materializing a prefix of the events gives the state at that point. Delivering the whole sequence twice, or any event twice in a row, leaves the checkpoint's state unchanged. The sets of facts, constraints and completed subgoals do not depend on event order, while a failure resolution and the verified artifact do: a resolution only clears a failure that came before it, and the latest verified artifact wins. |
| WC-FR-010 | A digest starts with `Work contract: <id>` and then lists non-empty sections in this order: Verified artifact, Active constraints, Repository context, Unresolved failures, Remaining subgoals, Completed subgoals, Facts. Each section is a title line ending in a colon followed by `- ` items, newest item first. The artifact item is `<fingerprint> — <description>` with trailing spaces and dashes removed, and the repository context item is `<manifest digest>; omissions=<n>; truncated items=<m>`. A checkpoint with no state renders only the header. |
| WC-FR-011 | A digest is at most the requested number of characters, 4000 by default, and a limit below 1 is refused. Items are added in order only while the whole digest still fits; an item that does not fit is omitted, a later shorter item may still fit, and a section title appears only if one of its items does. The digest reports the number of omitted items and is marked truncated exactly when at least one item was omitted. If the header alone is longer than the limit the text is cut at the limit, and if no item exists nothing is reported as omitted. |
| WC-FR-012 | A digest carries the repository context manifest reference and omission count of the checkpoint, and no manifest and a count of zero when the checkpoint has none, whatever the limit. |
| WC-FR-013 | Resuming a session returns a new session with a fresh identifier, the same contract, crew and execution plan, the previous session as its predecessor and the checkpoint's covered event, which is absent when the checkpoint covers none. The previous session is not modified. A checkpoint of a different contract is refused with `checkpoint contract does not match session contract`. |

## Success criteria

| ID | Observable measure |
| --- | --- |
| WC-SC-001 | Every independent case in the work-checkpoints test contract passes. |

## Boundaries

This feature does not decide what goes into the event log or whether an event is authentic; the event store appends and verifies events, and callers choose the contract identifier. It does not judge whether a fact, constraint or subgoal is true or whether a failure is real, and a checkpoint is never evidence that work is accepted. It does not call a model, summarize in prose or touch repository content. Contracts, attempt supervision, progress and termination analysis, repository evaluation, the harness that stores sessions and the replay command are specified elsewhere and keep their existing authority.
