# Prepare a reviewed project

Before delegating a [local project](local-projects.md), an agent or a
person can inspect its interfaces, public boundary examples and integration
coverage. This is an optional planning step. It reads pinned source as text
and uses the trusted Specified Development validators. It neither loads a
model nor runs the project's code or checkers.

## Scan and clarify

Use the external admission, trusted kit and committed fixture from the
[project walkthrough](local-projects.md#try-the-three-feature-fixture).
Keep outputs in fresh directories outside the target repository.

```powershell
$scan = Join-Path $homeDir 'scan'
long-haul local prepare @plan --out $scan
Get-Content (Join-Path $scan 'review.json')
```

Exit 1 means the planner has findings to resolve. The scan writes a
task-keyed worksheet to `clarifications.json`. Review it against the
approved behavior and the exact pinned revision. Never copy hidden
assertions or test data into it. Supply public information only.

- `signature` is the Python signature without the leading def or final
  colon. Preserve the callable name, parameter order, defaults, parameter
  kinds and any pinned annotations. Specify concrete input and return
  shapes, including container element types and optional values.
- `boundary` describes a behavior the planner has confirmed. Explain the
  consequence of a tie, missing input, repeated ID or exact threshold.
- `examples` contains at least one additional public example per local case.
  Each entry names the exact case and gives input and expected output as
  strings. Use examples that distinguish plausible wrong implementations.

A complete example is in
[project-clarifications.json](../tests/fixtures/project-clarifications.json).
For that fixture, run the following from the Long Haul source root.

```powershell
$ready = Join-Path $homeDir 'ready'
$notes = 'tests/fixtures/project-clarifications.json'
long-haul local prepare @plan --clarifications $notes --out $ready
if ($LASTEXITCODE -ne 0) { throw 'Review the preparation findings' }
$prepared = Join-Path $ready 'prepared.json'
```

Exit 0 produces an admission for owner review. Exit 2 indicates invalid
input or a setup failure. Keep the original input, review directory and
approved clarifications. A passing scan grants no permission to run or
publish a candidate.

## Supply a task design

Use the [Specified Development design review](https://github.com/pH34r-pH/specified-development/blob/research/long-haul-design/kit/design-review.md)
to settle observable behavior with the owner. Record implementation choices
in the plan. Derive independent checkers from accepted requirements. An
agent or human can then supply a [design file](../tests/fixtures/project-design.json)
alongside the clarifications for the same fixture.

```powershell
$designed = Join-Path $homeDir 'designed'
$design = 'tests/fixtures/project-design.json'
long-haul local prepare @plan --clarifications $notes --design $design --out $designed
if ($LASTEXITCODE -ne 0) { throw 'Review the task design' }
$prepared = Join-Path $designed 'prepared.json'
```

Each admitted task needs a state description, one to twelve ordered steps
and an invariant. Name initial values, ties, guards and unconditional
updates. Trace a boundary input before approving the plan. Keep each field
or step within 1024 characters. The optional design uses one of two modes.

- `focused` gives the worker the target function, local parent functions
  and functions from direct prerequisite features. The host retains the
  original file for slot checks. Include relevant imports and constants in
  the plan if the worker needs them.
- `plan-first` also requests a short structured draft before each edit.
  The draft is advisory. It spends at most 224 tokens and at most half
  the configured attempt allowance. The implementation uses the remaining
  budget. Measure this mode on the workload before enabling it routinely.

With either mode the runner executes the public examples from both
the task and its clarifications on each cumulative revision. Use
importable Python modules and synchronous top-level functions. Encode
`given` as a literal tuple of positional arguments. A non-tuple literal
means a single argument. To pass one tuple, use `((1, 2),)`. Use a Python
literal for `expected`. The check requires the same top-level type and
equal value. It does not establish nested types, exception behavior,
side effects or general correctness. Keep independent checks for those.
Preparation parses literals without running candidate code. Execution
uses the same Windows AppContainer policy as the other Python checks.

Optional `checkpoints` map a producer task to one to sixteen additional
examples referencing its own case IDs. The host keeps their data out of
the generation prompts and tests them on the final candidate. They remain
visible in the admission and evidence files. A checkpoint failure can
identify a producer even when the integration case spans many tasks.

The result's `localization` lists direct owners in execution order. An
integration failure alone cannot select a producer. When replying with
guidance and no explicit `retry_from`, a failed checkpoint rewinds to
the earliest completed producer with a failing checkpoint. Explicit
selection takes priority. A proposed replacement stays with the current
task unless explicitly redirected. Check `resume_task` for the chosen
target. Retained answers are revalidated and the suffix is rerun.
Changing the design or expected outcomes requires a fresh admission.

## Delegate the reviewed revision

After approval, supply the prepared admission to the usual job or chat
interface. The runner recomputes the review from pinned content. Each task
receives its own interface, boundary and examples plus the signatures of
its direct prerequisites. The existing checks, budgets and task scopes
remain in force. Continue an escalation with the same prepared admission.

```powershell
$approved = @('--repo', $repo, '--kit', $kit, '--admission', $prepared)
$job = long-haul local submit @approved @runtime | ConvertFrom-Json
$result = long-haul local wait --out $job.output | ConvertFrom-Json
$result.state
```

Changing a clarification invalidates pending replies. Prepare a new
submission after revising the contract. For an implementation mistake
within the approved specification, send targeted reviewer guidance via
the [existing reply protocol](local-delegation.md#a-supervising-agent).

## Limits of the review

Preparation currently covers line slots inside top-level Python functions.
It compares signatures syntactically without importing modules, resolving
aliases or type-checking code. It detects exact textual contradictions in
examples. Boundary suggestions use words in the public contract. Every
direct feature dependency needs at least one integration check tracing
both sides. A declared link cannot establish that a check exercises that
behavior. The planner still reviews the checker and expected results.

Without a design the model sees complete selected files. In a shared module a neighboring
function may be visible even when it is outside the dependency graph.
Make the intended calls explicit. The host only applies the approved
span. Judge results by the final cumulative evidence. Extra detail can
also distract a small worker, so compare against ordinary admissions
before adopting this step for a workload.
