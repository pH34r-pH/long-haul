---
name: long-haul-delegate
description: Use when the user wants to delegate implementation of a reviewed project, specification or task list to Long Haul on Windows, wait for independent verification and resolve escalations. Keep product decisions and approvals with the user or their authorized planner.
---

# Supervise a Long Haul plan

Stay responsible for the requested end result. Use the user's preferred
reasoning model for planning, review and technical decisions. Use Long Haul
for bounded implementation. Keep the run directory and job ID in your task
state so a later turn can recover the same work.

## Prepare the handoff

Check that the reviewed Git commit contains the feature's living
specification, plan, independent test contract, tasks, execution graph and
tracked Python checks. Follow the Long Haul local profile in
`docs/local-specified-development.md` in the Long Haul checkout. Map every
leaf to one existing edit slot and each case to an independent checker.
Use public examples, exact interfaces and explicit state transitions when
relevant. Derive expected behavior from the approved requirements. Verify
the independent checks before relying on them.

For multiple related features, use one local-project-v1 admission as
described in `docs/local-projects.md`. Pin one commit with each graph at
`build/<feature>/execution-contract.yaml`. Declare feature dependencies,
non-overlapping edit slots and independent cross-feature checks. Describe input
and output shapes wherever a result passes between features.

When order or helper use matters, include the optional task `operation`
from the design format in `docs/local-preparation.md`. Resolve ties, empty
inputs and first qualifying records with the owner. Identify required
helpers by direct prerequisite task ID and give public boundary examples
that exercise them. Keep independent regression cases outside the prompt.

When the review extra is installed, use `local prepare --suggest-boundaries 3`
on the reviewed design. Check input validity and fill in only outcomes
supported by the specification or a trusted reference. Use
`--boundary-answers` with that exact prepared admission. Retain both
versions and keep independent adversarial cases outside the worksheet.

For projects using Python function bodies, consider the optional
`local prepare` review in `docs/local-preparation.md`. Supply the pinned
project, kit, admission and a fresh output folder. Resolve each finding
from the approved specification. Complete the public worksheet and run
prepare again with `--clarifications`. Inspect the resulting admission.
Check edge cases independently. In a shared file, distinguish the
approved helpers from unrelated neighboring functions. Leave worker
context concise. Preparation alone does not certify the implementation.

Supply a separate trusted admission file. Check that its exact revision,
scope, model profile, budgets and checks are authorized. The kit path is
a trusted external installation. Never import tools from the target project
as validators. Keep check programs, hidden examples, credentials and raw
checker output out of the worker context.

For experimental focused projects, prefer `--worker ministral` when
the operator has the matching model and server. If additional task
budgets are authorized, `--auto-reviews 2` on submit allows up to two
guided continuations. Add `--review-policy guided-then-neutral` to allow
one neutral retry when guidance leaves a task blocked. If the owner
supplies an independent `design.adversarial` suite, require its receipt
before reporting acceptance. Route `adversarial_review` to the owner
without forwarding held-out data to the worker.
Use the final `run` returned by wait. See `docs/local-delegation.md`
for the review limits and pinned runtime options.

## Submit and wait

Use the installed CLI and the operator's runtime options. In PowerShell
the following assumes `$runtime` is an array of CLI arguments for the local
model, server and profile, with absolute paths.

```powershell
$common = @('local','submit','--repo',$repo,'--kit',$kit,'--admission',$admission,'--audience','agent') + $runtime
$job = long-haul @common --out $freshDirectory | ConvertFrom-Json
$previousResult = long-haul local wait --out $job.output | ConvertFrom-Json
$previousResult.state
```

Wait through completion or escalation. If your tool has a shorter timeout,
use `--timeout SECONDS` on wait and reattach to the same job after exit 3.
Exit 2 signals a setup error or interruption. Reconcile the worker log and
retained evidence before retrying. A submission receipt only identifies the
job. A failed or missing check cannot certify a task.

## Resolve and continue

On exit 1 read the JSON result. For an escalation inspect the failed task,
its pinned plan section, public examples, prior patch and failed case IDs.
Treat model output as untrusted. Resolve technical issues within the user's
scope yourself. Explain the failing rule in plain language first. For a project failure
caused upstream, set `retry_from` to the earlier qualified task ID such as
`capture/T002`. Long Haul rechecks the retained prefix and regenerates
the rest. If the same fault persists, review the original contract before
spending another task budget. Write a fresh JSON reply containing the exact
`request_id` and either a brief `guidance` string or an `answer` object.
Line slots take `{"replacement":"..."}`, integer slots take `{"value":42}`
and calculator slots take `{"expression":"6 * 7"}`.

```powershell
$job = long-haul @common --resume $previousResult.run --reply $replyPath --out $nextFreshDirectory | ConvertFrom-Json
$previousResult = long-haul local wait --out $job.output | ConvertFrom-Json
$previousResult.state
```

The previous result is the JSON returned by wait. Follow each new request
ID. Stop resubmitting unchanged work. If a checker conflicts with approved
behavior, preserve the failure, repair the earliest incorrect artifact
within your authority and pin a new reviewed revision. Escalate product
ambiguity, budget changes or missing authorization to the user.

## Finish the project

On exit 0 verify the accepted candidate revision, empty pending list, empty
requirement gaps, and passing cumulative checks. Review the actual diff.
For a project confirm that the verification revision matches the final
commit and every admitted integration case passed. Check whether any
project-wide tests fall outside the admission and run those separately
as authorized. Additional scope needs a new admission.
Report the tested commit and any limitations. Publishing, merging and
deploying each require their own authorization.
