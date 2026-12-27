# Observable harness trajectories

The harness-neutral contracts in `long_haul.work.harness` describe execution and
candidate provenance. They do not change WorkContract authority, certify task
acceptance, or introduce a scheduler or durable workflow engine.

## Current executable scope

The current slice implements strict immutable attempt/action records, a small
adapter protocol, Pi RPC event projection, keyed metadata normalization, and a
deterministic scripted fixture adapter, and a pinned Pi subprocess adapter with a
separate writable Docker/gVisor worker profile. The scripted fixture performs no tool execution,
starts no subprocess, and claims no model, sandbox, or real Pi qualification.

The required `Pi worker qualification` job is the real subprocess/worker gate.
Prior source `a6cce652` passed eight actual Pi cases and six evaluator prerequisite
cases in [run 43099422919](https://github.com/pH34r-pH/long-haul/actions/runs/43099422919).
The current source must qualify again on its exact head. Independent evaluator
acceptance remains separate from both.
The existing legacy Pi prompt/tool helper is not replaced by this slice.

The public arithmetic repair selects a policy-admitted excerpt from the
frozen base commit before freezing the worker input. The checkout already
contains a later answer. The test checks that the selected text contains
only the original operation. The ordinary fixture and Pi use the same
context selection and replay checks.

The hosted repair produces three related JSON records. The existing
normalized result and events describe the worker, and the packet describes
the independent evaluator. The bounded
`actual-pi-synthetic-provider-readback-v1` record gives the public task
projection, the original result and packet fingerprints, the candidate,
contract, trace and evaluator identities, and the observed progress replay.
Match all three to one reviewed job and source revision. Verify the digest
of the retained trace and both original fingerprints before relying on a
reconstruction. A later digest computed from a copy cannot replace an
absent original pin.

Only the independent evaluator decides acceptance of the candidate. The
worker reports `not_evaluated` even on a successful repair. The fixture
uses a synthetic provider and a public arithmetic task. It establishes no
model competence, real-task result, reuse permission or right to publish
other traces. The summary excludes the evaluator body and raw prompt.

## Admission and privacy

An authenticated caller supplies the exact WorkContract, WorkSession, harness
package/source/artifact/configuration identities, and shared resource-policy
admission. Each observed action requires current `annotate` permission for the
`operational-trace` purpose, bound to the session, crew, mission, contract, and
repository. Expired, revoked, changed, or cross-scope admission fails closed.

Normalization happens before persistence. Only allowlisted fields survive:
action class, keyed native correlation ID, sequence, timestamps, outcome, safe numeric
range metadata, keyed fingerprints, and admitted evidence references. Paths are
opaque by default and may be disclosed only through an explicit normalization
policy. Source contents, queries, command text, environment values, tool output,
private reasoning, and prompts are never copied into ordinary semantic events.

The caller supplies a high-entropy HMAC key outside event history. A public key
reference and key tag are included in normalization identity; changing key
material changes comparability. Publication of operational traces requires its
own resource-policy decision and is not implied by annotation permission.
Exact native call IDs stay in private in-memory correlation state by default;
copying them to history requires explicit authenticated metadata disclosure.
If annotation permission expires or is revoked during a call, the old admitted
history remains, but no argument-bearing completion is copied under a stale
receipt. The terminal result records the denial and still requires cleanup.

## Observable state

`PiTrajectoryProjector` correlates `tool_execution_start` and
`tool_execution_end` by native call ID. A completion without a start, duplicate
IDs, malformed actions, and unadmitted tools remain explicit failures. Read and
search arguments are canonicalized so equivalent relative/absolute workspace
paths and explicit/implicit defaults have comparable keyed signatures.

`agent_end` is not terminal. `agent_settled` is the canonical session-level end;
retries, compaction failures, provider failure, cancellation, crashes, output
record limits, and externally observed deadlines remain distinct. Interrupted
actions receive an explicit unknown outcome. A successful edit/write result
does not prove mutation: only trusted before/after candidate references can
classify measured state change. Model-supplied result fingerprints are ignored.

The projector is an observer, not a pre-execution interlock. The real adapter
must enforce the same capability/scope admission before tool execution. The
supported native tool projection declines `shell`, `test`, and unknown
capabilities; a narrow test capability cannot silently become native Bash.

## Writable worker profile

The [repository-worker-v1 profile](repository-worker-v1.md) requires a dedicated
bounded workspace mount. `DockerGVisorPiWorker` extends the evaluator's Docker control,
verified gVisor bundle, containment arguments, inspection, and attach/cleanup
seams. Its distinct environment declares read/write workspace access. Evaluation
keeps its separate read-only Python profile. Both require at least 128 host tasks
and 256 MiB; the image, runtime files, memory/swap, CPU, PID limit, mounts, exact
command, image environment, and network-none configuration are checked before
startup. No Docker socket, host Git tree, credential directory, or evaluator
material enters the worker.

The first worker supports `read`, `write`, and `edit`, without native executable
or search tools. Only authenticated registry-admitted regular files are projected.
Every depth of `.pi` and `.git`, links, traversal, ambiguous Unicode/expanded path
spellings, and control/proc targets decline. Reads must exist, preventing native
filename fallback from selecting a different resource. An explicit pinned
`tool_call` extension pauses before native filesystem execution and uses Pi's
maintained RPC extension UI to request host admission. This machine interlock is
independent of `--no-approve`; `--no-extensions` permits this sole explicit `-e`.

The host binds each response to its exact attempt/session, pending native call,
normalized operation and resource/content identity. It rechecks the pinned
WorkContract and shared current policy. Reads require `read` and `ai-augment`;
edits additionally require `derive`, and writes require `derive`. Annotation
permission cannot authorize execution. Unknown, malformed, duplicate, cancelled,
or timed-out interlocks deny. A completion without exactly one matching host
allow is invalid. Ordinary end events reference the execution admission receipt.

Writes and edits require a separate authenticated output/model policy. Changed
bytes receive a new derived ResourceIdentity and an operation-bound derivation
receipt. The original policy's content identity and grants are preserved.
`ResourcePolicyEvaluator.evaluate_all` checks the same requested action and
purpose against every source, initial task/context input, observed native-read
input and output-policy parent. Completion rechecks derivation rights; later
read/edit uses recheck all parents, including lifecycle, expiry and retention.
Fresh-session resume imports this typed lineage alongside the exact candidate;
changing an old profile's content hash cannot substitute for derivation.

An arbitrary prompt callback supplies no authority. The authenticated caller
must declare policies covering the complete exact task/context view, bound to
its keyed content fingerprint, context manifest and TaskDigest identity. The
host checks trace annotation plus current source READ/AI_AUGMENT before queueing
any text. Input history records only the template reference, keyed actual text
identity, task/context references, source decisions and requested/acknowledged
status. A denied or unacknowledged request never claims delivery. These initial
input policies also restrict every subsequent candidate derivation.

The agent's settings, model/auth configuration and system text are separately
read-only mounts inside a disposable writable lock/cache parent. The launcher
scrubs the child environment and disables automatic project context, packages,
extensions, MCP, skills, prompt templates, themes, downloads and version checks.
Project `.pi` files never reach startup. Configuration never evaluates source
`!command` values. The registry and HMAC keys remain in the host.

The exact npm lock is installed with lifecycle scripts disabled; maintained
`npm audit signatures` verifies registry signatures/provenance, and the signed
package subject is checked against the exact upstream revision. The installed
tree, official Node OCI digest, host Python/Pydantic, guard/control source,
worker implementation and deterministic provider fixture enter identity.

RPC uses bounded LF-only JSONL, nonblocking queued writes, bounded combined
output, monotonic duration, explicit prompt acknowledgement and one pending tool.
The worker process wall deadline includes Pi startup; trusted acquisition,
projection, Docker control and post-cleanup Git freeze are separately bounded
control costs. Unsupported token-metered contracts decline. Ended actions feed
the existing progress monitor; no-progress exhaustion terminates the attempt.
A successful verification counts as progress at most `verification_allowance`
times (default 2) between state changes or recoveries, so an endless alternation
of verifications cannot stall an attempt indefinitely; raise the allowance or
`max_no_progress_steps` for workloads with long legitimate verification sweeps.
Optional EventStore integration appends normalized actions and interventions.

Cancellation clears queued messages and aborts the active run. Every path then
force-removes the entire container before any candidate freeze or resume receipt;
cleanup failure produces no such result. Trusted Git object construction merges
stopped projected bytes with the frozen base, preserving unprojected files, then
reuses the existing exact candidate freeze and independent evaluator.

If removal or staging disposal cannot be confirmed, hold the lease and quarantine
the operation. The executor refuses reuse and tries to persist an owner-only
recovery record. The same executor can retry known cleanup with `recover()`.
It verifies the record against live ownership, checks container absence and
disposes of the identified staging trees before publishing cleanup proof.
An ambiguous creation or host-client shutdown requires operator reconciliation.
A receipt alone cannot authorize cleanup after restart. Private paths and
container-management details stay outside ordinary semantic history.

## Finish and resume

Finalizing an attempt requires an exact trusted process-tree cleanup receipt.
Fixture cleanup cannot substitute for a real sandbox receipt. Candidate
references from failed or cancelled attempts remain discarded history; even a
frozen successful candidate is explicitly `not_evaluated`.
Imported results enforce these same cleanup, identity, and candidate-state
invariants and are revalidated before resume.

The attempt number must be a positive integer within the contract budget.
Normalization, Pi execution, resume and evaluation readback compare the
attempt's contract, mission, repository, extension and context reference with
the caller's contract. A matching serialized contract digest alone cannot
authorize conflicting fields. A result fingerprint binds bytes and cannot
establish how many attempts were actually issued.

Resume uses the existing WorkCheckpoint, TaskDigest, and WorkSession functions.
It requires exact prior identity and cleanup, an unchanged WorkContract, a fresh
session and attempt, and remaining `max_attempts` budget. The new attempt retains
the previous result and checkpoint fingerprints without copying conversation.
A resumed session needs an independent evaluation tied to its new attempt,
even if the frozen tree is unchanged.

Semantic records append through the existing EventStore as observations.
Completed actions feed the existing ProgressMonitor, which emits ordinary
`work_progress_intervention` records. No transcript store or new event authority
is introduced.

## Conformance

```sh
python -m pytest -q tests/test_harness_trajectory.py tests/test_pi_worker.py tests/test_worker_candidate.py tests/test_pi_derivation.py tests/test_pi_input.py tests/test_pi_recovery.py
```

The fixtures cover deterministic replay, canonical arguments, private canaries,
scope escapes, malformed and unknown actions, repeated failures, measured
mutation, recovery, expired/revoked policy, cancellation, cleanup, bounded
resume, and separation of fixture evidence from real execution.

The hosted job installs the signed pinned Pi package and runs a deterministic
OpenAI-compatible provider on the same network-none sandbox's loopback. It
exercises actual Pi read/edit RPC and then the separate public/sealed **public
synthetic** evaluator fixture, plus denial, provider failure, deadline and
cancellation. This qualifies subprocess/tool/protocol mechanics only. It is not
LLM competence, private held-out evaluation, or a successful #64 model benchmark.
Private evaluator commitments/export policy remain the separate #245 gate.

### Historical documentation guard replay (#64)

The Pi job also reconstructs all 144 files from Long Haul commit
`a99b3242c01ba51e9b526f6afbc98b80fd8f3eb2` and adds one public stdin
driver in a temporary Git repository. The resulting commit has its own
identity. Only `scripts/check_documentation_artifacts.py` enters the worker
projection. Its original contents match the parent of the public change in
`7eb143e16f60854ec0bf0b55fb928b6f35be1be1`. The synthetic provider supplies
only that file's two edit hunks from the change. The rest of the later commit
stays out of the candidate. No historical program runs on the host.

The worker must read and edit the admitted file, stop and freeze the result.
A new native session reads the derived file and must preserve the frozen
candidate. After both sessions finish, separate evaluator invocations check
the unchanged base and the resumed candidate. Both behavioral checks must
reject the original and pass on the repair. Scope and driver checks must
pass on both. The worker never receives the expected outputs.

The job emits a `historical-guard-development-v1` summary with source,
partition, attempt, trace, candidate and evaluator identities and both
outcomes. The public answer is known in advance. Use this case only for
workflow development. It cannot support a held-out score, comparison of
models, training permission or private evaluator qualification.

Use a full checkout and the existing Pi worker qualification job for the
native run. For the offline source and profile checks, run
`python -m pytest -q tests/test_historical_guard.py`. Ordinary shallow
checkouts can skip historical object checks. The required Pi job must have
the history. Windows also skips the POSIX bare-repository construction.

The separate `historical-guard-timing-v1` record hashes the exact UTF-8
success summary bytes without the output newline. Monotonic nanosecond offsets
measure the initial and resumed worker calls, the control evaluation and
the candidate evaluation with independent readback. The outer interval
starts before worker setup and ends after the summary is printed or the
exercise raises. It excludes CI provisioning, fixture teardown and the
timing record itself. Subtracting the nonoverlapping phase durations from
`outer_elapsed_ns` gives `other_elapsed_ns`, including setup and assertions.

Each evaluator reports its own disposition. A phase that raises retains its
elapsed time. Later phases stay unmeasured and the summary digest stays null
on failure. The record omits exception text and leaves tokens, GPU use,
energy and monetary cost null. These observations cover the deterministic
development case only. Run `python -m pytest -q tests/test_historical_guard_timing.py`
for the portable clock and failure cases.
