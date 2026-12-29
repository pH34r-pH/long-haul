# Supervise a local project

Use the [Windows delegation setup](local-delegation.md) with an external
[project admission](../tests/fixtures/project-admission.json). The same
`local plan`, `local submit`, `local wait` and `local chat` entry points
accept single features and projects. One project is an explicit set of
features in one repository at one reviewed Git commit. Only that set is
in scope. The reasoning agent or human owns the plan and any corrections.

## Prepare the contract

Use the [feature profile](local-specified-development.md) for each feature.
Keep the common manifest and navigation. Put each feature's strict JSON
execution graph at `build/<feature>/execution-contract.yaml` next to its
plan, tests and tasks. The single-feature profile still reads
`build/execution-contract.yaml`. Keep feature roots self-contained.

An optional [preparation pass](local-preparation.md) reviews Python function
signatures, boundary examples and cross-feature coverage before inference.

The owner approves one external JSON object with these fields.

- `kind` is `local-project-v1`. Set `revision` to the exact Git commit.
- `features` lists at least two distinct features. Each entry contains
  `feature`, `depends_on`, `slots`, `checks` and `budget`. Supply an empty
  array for a root. The graph must be acyclic. Each task owns one span in an
  existing file. Tasks may share a file through non-overlapping line
  slots with identical path spelling. Use unique placeholder text per
  slot. An integer or calculator slot needs its own file. Apply the member budget to each task.
- `integration` maps a case name to a tracked Python `path` and a list of
  qualified `requirements` such as `capture#FR-002`. Each gate must trace
  at least two features. Together they must cover all admitted features.
  All check entry points are distinct and outside every edit slot.

Give each public interface the exact input and output shapes. For a list
of pairs, specify whether downstream functions receive pairs or just IDs.
Include examples for missing values, duplicates and empty results. Keep
checker code and private test inputs out of model context.

## Try the three-feature fixture

The [example](../tests/fixtures/project/spec/index.md) exercises title
cleanup, filtering by prerequisite and agenda rendering on synthetic data.
Start from the Long Haul source root. Use an empty temporary destination
and the runtime arguments and trusted kit from the setup guide.

```powershell
$homeDir = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
$repo = Join-Path $homeDir 'repo'
New-Item -ItemType Directory $homeDir | Out-Null
Copy-Item -Recurse tests/fixtures/project $repo
git -C $repo init -q
git -C $repo add -- .
git -C $repo commit -qm 'Pin synthetic project'
$owner = Get-Content tests/fixtures/project-admission.json -Raw | ConvertFrom-Json
$owner.revision = git -C $repo rev-parse HEAD
$admission = Join-Path $homeDir 'owner.json'
$owner | ConvertTo-Json -Depth 20 | Set-Content -Encoding ascii $admission
$plan = @('--repo', $repo, '--kit', $kit, '--admission', $admission)
$job = long-haul local submit @plan @runtime | ConvertFrom-Json
$result = long-haul local wait --out $job.output | ConvertFrom-Json
$result.state
```

For a human-led run, use `long-haul local chat @plan @runtime` and say
"Implement the project." The fixture allows one attempt per task. Review
the approved budgets before using a different model.

## Execution and recovery

Long Haul validates the complete layout, task graphs, checks and slots
before inference. Features run serially in dependency order, with local
tasks in topological order. Qualified names like `agenda/T001` distinguish
repeated task IDs. Direct prerequisite outputs join the task's required
source. The local context budget still applies. The plan worker leases
one local model lazily and releases it on return, including escalation.
Interactive chat keeps its existing per-attempt model lifecycle.

Every accepted edit becomes the base of the next task. When a shared
file changes length, the supervisor shifts later slots by the actual
line-count difference and verifies the original span digest before use. Each candidate
must pass every case reached so far. The last task additionally runs the
integration gates such as `@project/flow`. A combined requirement report
uses observations for that exact candidate. Earlier successes cannot fill
in missing results. A cross-feature requirement may stay open until the
final gate runs.

On timeout, wait again on the original job. When available, a running
job's `progress` reports task and feature counts. Those counts track
completed edits and can precede final verification. An escalation stops
the queue and names the failed and unverified cases. Inspect the retained
diff and use the [reply protocol](local-delegation.md#a-supervising-agent)
with the same approval and audience, a fresh output directory and the
previous run path. Use guidance first. When a later check exposes an
earlier error, include `"retry_from": "agenda/T001"` in the reply. In chat,
say "Retry from agenda/T001, return no items for a zero limit."

Only the current or a completed task can be selected. Replay rechecks
every prior answer from the original revision and regenerates the suffix
from the selected task. Each new run has fresh task budgets. Keep a limit
on the number of supervisor replies. Changed requirements or checks need
a new reviewed revision. Process interruptions require a new submission.

## Acceptance and integration boundary

Require `ACCEPTED`, empty pending and gap lists, and the final candidate
commit. The verification record includes check and requirement counts and
digests of the validator record, evidence and gap report. Wait checks them
again. Review the full diff against the pinned base. Keep job directories
private. Digests detect drift within a trusted workspace. They do not
authenticate a remote caller.

This is a local implementation result. Fleet owns release qualification,
deployment and rollback. See the [source handoff](fleet-source-contract.md).
A future companion client could display counts and ask the owner to
review a specific request. That needs its own authenticated service,
authorization and data-minimization review. The CLI does not publish
events, change phone tasks, or expose a network listener for project jobs.
