# Frozen repository evaluation

Repository evaluation composes the existing WorkContract, EvidencePacket and event history. It introduces no scheduler, database, agent framework, or production authority. Ordinary executable/artifact predicates and historical schema-v1 evidence remain readable.

## Authority and identity

`RepositoryEvaluationProfileV1` is authenticated control-plane input. It pins the task, evaluator implementation, sandbox implementation, immutable OCI image, exact gVisor bundle, resource/network policy, and every check. Repository or model text cannot supply this admission.

`AcceptancePredicate.evaluator_reference` explicitly identifies a profile-owned check without putting sealed commands into WorkContract. It cannot coexist with an executable/artifact definition. The ordinary evaluator reports these predicates as unknown; only `RepositoryEvaluationRunner` resolves them under the exact profile references in the repository extension. This leaves ordinary command meanings unchanged.

The worker-visible profile contains requirement IDs/descriptions/classes and public check definitions. Sealed commands, input values and expected results remain outside the worker workspace and tool catalog. The frozen profile digest and safe requirement references preserve identity without disclosing those definitions.

| Class | Execution authority |
| --- | --- |
| PUBLIC | Frozen public SUT command/input; expected bytes checked externally |
| SEALED | Evaluator-owned command/input; expected bytes checked externally |
| POLICY | Trusted Git change-scope check, independent of candidate output |
| INSPECTION | Exact read-only candidate artifact fingerprint |

## Candidate lifecycle

`freeze_repository_candidate` reads exact Git objects, verifies base identity/ancestry, and records changed paths and file digests. Links, submodules, unsafe paths, oversized inputs and missing objects decline; nothing is silently omitted. Initial limits are 256 files, 4 MiB total content, and the existing Git provider's 1 MiB per blob. Larger or unsupported repository packages need an explicitly qualified profile rather than a partial-success claim.

The snapshot contains immutable bytes independent of the worker checkout. Evaluation materializes a new executor-owned directory and mounts it read-only. The worker receives neither that directory nor the Docker socket. A concurrent edit to the worker checkout cannot alter the frozen candidate. Real worker process/session cancellation and the full adversarial worker profile remain #244/#245 gates; immutable candidate separation does not claim those later capabilities.

## Maintained isolation

`SandboxAdapter` is replaceable. The qualified Linux/amd64 path uses Docker's OCI controls with a pinned gVisor runtime, following the existing stock-image receiver pattern. It uses the existing digest-pinned Python image rather than building an evaluator OS.

The trusted executor verifies gVisor binary/sidecar hashes, Docker runtime configuration, resolved image identity, read-only candidate/root, non-root UID, dropped capabilities, no-new-privileges, isolated PID/network, CPU/memory/swap/PID bounds, bounded tmpfs and disabled container logging. The qualified backend requires at least 256 MiB and a 128 host-task ceiling; gVisor's host stub processes count against this ceiling. A paired CI probe showed init/Python startup failing at 32 tasks and succeeding at 128 with the same 256 MiB memory bound. Every Docker command uses an empty executor-owned configuration directory and a minimal environment; container environment must equal the pinned image defaults plus the two declared Python settings. Acquisition occurs separately; execution uses `--pull=never`.

Sealed expected outputs and the check runner remain outside the untrusted candidate process. Only each current SUT input is sent over bounded stdin. There is no sealed fixture mount for candidate code to inspect. Python is selected by an absolute path from the immutable image with isolated startup; candidate PATH shims cannot replace it. A trusted bootstrap verifies the candidate entrypoint digest, emits a distinct stderr startup receipt and waits for executor acknowledgement before running the SUT. This orders startup proof before candidate output, including an output flood. Missing startup proof is an invalid execution, even if the launcher returns an exit code.

One monotonic wall deadline covers binding, reservation, materialization, all predicates and packet evaluation. A command receives the earlier of that deadline and its own runtime limit. Expiry prevents later checks from starting. If the runner lacks a complete observation set it raises `TimeoutError` after confirmed cleanup. A complete but late packet is invalid and its disposition is incomplete. A command timeout within the aggregate budget remains a recorded outcome.

Wall time and combined stdout/stderr are bounded. Timeout or output exhaustion triggers container termination. Mandatory shutdown and removal checks may finish after the deadline. Unconfirmed cleanup retains the recovery hold and takes precedence over timeout. Synchronous setup and legacy test adapters are checked at their boundaries, so the deadline cannot guarantee an exact return time. Failed startup, containment, cleanup or resource checks never establish success. Offline fixtures do not qualify the required runtime.

### A pending repository evaluation

When using `RepositoryEvaluationRunner` with `DockerGVisorSandbox`, trusted control must pass
`recovery_root=` to the sandbox constructor. Provide a pre-existing, owner-only directory
(mode 0700) on stable local POSIX storage. Use its absolute, resolved path. Keep it outside
worker trees and logs. Use the same root for every controller of that slot across restarts.
The hosted tests use a disposable private root for synthetic tasks. The fixture adapter,
direct sandbox probes and isolated decision capture have separate lifecycles.

Before candidate materialization the runner reserves `evaluation.pending` exclusively and
syncs a private `intent.json`. One pending operation holds at most one bounded candidate
and two records of up to 16 KiB each. The runner checks the inspected container ID,
operation label and containment settings before starting or removing the container.
An uncertain binding leaves the operation held for the owner. On ordinary completion
the runner checks each exact
container's absence after removal, checks the execution receipt, tears down the candidate,
then releases its reservation. An uncertain creation, removal, client cleanup or interrupted
run can leave a hold. A new runner refuses a hold even if the record is incomplete.

If `EvaluatorCleanupRequired` is raised or a controller stops mid-run, keep the lease held.
Do not allocate a replacement root to retry. Inspect the private directory read-only.
Compare the attempt SHA-256, contract, candidate, profile and environment against independently
retained control records. Use the intent token to correlate the trusted daemon's
`dev.ph34r.long-haul.evaluation` label. When present, `unconfirmed.json` includes the
cleanup diagnostic and available execution receipt. A removed container can still have
an unconfirmed client process. Never publish the private files or treat their contents as
authority to remove anything.

Only the owning controller can independently reconcile the original host, container
inventory, client processes, workspace and scheduler lease. Escalate partial records,
identity mismatches and unknown outcomes to that owner. There is no automatic recovery
or lease release. This local hold does not authenticate the daemon, fence other hosts,
or qualify private work.

### Check the synthetic cleanup summary

Run the [recovery fixture](../tests/test_repository_recovery.py) in the
development environment.

```sh
python -m pytest -q -s tests/test_repository_recovery.py::test_synthetic_cleanup_qualification
```

The Pi qualification job runs this separately before acquiring Pi. The
fixture supplies simulated controller replies to the cleanup and retry
checks. Its JSON summary lists seven unresolved cases. All seven must
retain the workspace and lease and block a fresh evaluation. Distinguish
unknown creation or identity, failed removal or inspection, an interrupted
operation and a client failure after confirmed container removal. An
unobserved stop stays unknown. Container state cannot establish client
cleanup.

On POSIX a separate control starts clean and completes twice with
confirmed cleanup. On other platforms the control reports `not_run`.
The summary contains no private recovery records. It tests the controller
decisions without clearing an existing hold, granting a lease, or qualifying
a live runtime.

## Evidence and replay

Give an artifact and a command separate success predicates with distinct IDs. The generic runner and native local preflight reject a mixed predicate before any checks run. Older contracts with both fields can still be read. Their recorded passes are incomplete. See the [packet acceptance cases](../build/packet-acceptance/tests.md).

Generic evaluation uses `EvaluationRunner.evaluate` to emit `EvidencePacketV2`. It freezes the complete validated WorkContract before checking it, hashes the same canonical bytes as the repository evaluator, and compares the candidate fingerprint before and after the checks. A caller replaying a packet must supply the expected context from the admitted attempt.

```python
packet = read_evidence_packet(retained_json_object)
decision = evaluate_packet(
    contract, packet, current_candidate_fingerprint,
    expected_evaluator=admitted_evaluator, expected_attempt_id=attempt_id,
)
```

A changed command, artifact path, budget, failure policy, scope, evaluator, attempt or candidate produces `INCOMPLETE`. So does a missing context or a standalone v1 packet. Retain the original v1 records for historical analysis and run fresh checks to certify new work. Never copy the current contract hash into an old record. Read packets only from an authenticated evidence store. The digest detects mismatches and provides no proof of origin. The read-only target must provide a stable snapshot throughout execution since endpoint checks alone cannot detect a transient edit that is reverted.

`RepositoryEvidencePacketV1` wraps schema-v1 EvidencePacket with exact contract/task/base/candidate/context/evaluator/environment/check identities and sanitized outcomes. Packet validation rejects contradictory states and duplicate evidence. Candidate, contract, task, profile, environment or check changes invalidate prior certification. `validity=invalid` maps to WorkEvaluation INCOMPLETE; a valid completed check with wrong behavior maps to REJECTED. These states remain separate from deployment and publication.

Only content digests and bounded metadata enter the public packet; sealed stdin, expected output, raw stdout/stderr and credentials do not. `repository_evidence_event` writes the packet through the existing append-only EventStore. Failed/invalid attempts are retained the same way as successful attempts. The checked-in JSON Schemas allow Compiler to pin and package these records without another evidence store.

The synthetic arithmetic cases are conformance fixtures, not private held-out benchmarks or evidence of agent competence. Preventing all evaluator detection is not guaranteed: filesystem/resource differences can be observed. Qualification omits evaluator-only markers, includes rotated inputs and an adversarial marker/tool-shadow test, and retains this limitation. Scientific benchmark validity and corpus contamination require #64/#246 protocols and independent evidence.

## Reproduce

```sh
python -m pytest -q tests/test_repository_evaluator.py tests/test_evaluator.py tests/test_work_contracts.py
python scripts/export_repository_evaluation_schemas.py --output-dir contracts/repository-evaluation
```

The required hosted job runs `bash scripts/qualify_repository_evaluator.sh` on an ephemeral GitHub runner, installs the exact verified vendor tool, and tests actual public/sealed evaluation, read-only candidate access, absence of control/sealed material and credentials, denied external network, timeout/output caps, and forced teardown. It fails if Docker/gVisor is unavailable. This is CI qualification; it does not install Fleet infrastructure or promote a service.

Primary upstream references: [gVisor installation](https://gvisor.dev/docs/user_guide/install/), [Docker integration](https://gvisor.dev/docs/user_guide/quick_start/docker/), [network controls](https://gvisor.dev/docs/user_guide/networking/), and [OCI runtime](https://gvisor.dev/docs/user_guide/quick_start/oci/).
