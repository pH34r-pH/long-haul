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

The model sees complete selected files. In a shared module a neighboring
function may be visible even when it is outside the dependency graph.
Make the intended calls explicit. The host only applies the approved
span. Judge results by the final cumulative evidence. Extra detail can
also distract a small worker, so compare against ordinary admissions
before adopting this step for a workload.
