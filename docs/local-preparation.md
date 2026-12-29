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

### Declare an operation and its boundary cases

When a design depends on ordering or helper reuse, add an optional
`operation` object to that task in the design file. For example, a planner
can add this field to `capture/T002` in the sample design.

```json
{
  "operation": {
    "kind": "group",
    "order": "input",
    "requires": ["capture/T001"],
    "fields": {"records": ["item_id", "title"]},
    "boundaries": [
      {
        "case": "CASE-002",
        "given": "([('z', ' '), ('a', 'Ready'), ('z', 'Next')],)",
        "expected": "[('a', 'Ready'), ('z', 'Next')]"
      }
    ]
  }
}
```

Here a blank title cannot reserve an ID's position. The example distinguishes
the first record from the first accepted record.

- Choose `filter` to keep qualifying elements unchanged, `map` to transform
  each element, `group` to collect related items, `select` to pick one,
  `aggregate` to combine inputs, `sort` to reorder or `format` to render.
- Use `input` for encounter order, `specified` for ordering rules in the
  plan or `irrelevant` when order has no effect. Sorting requires `specified`.
  Write down the keys, tie rule and any empty result in the plan.
- List up to twelve distinct direct prerequisite task IDs in `requires`.
  Omit the list when reuse is optional. Confirm that the target can call
  each named Python helper from its existing edit slot.
- Use `fields` to label the positions in a parameter of type
  `list[tuple[...]]`. Supply one distinct Python identifier per position.
  In this example the worker sees `row[0] = item_id, row[1] = title`.
  Label each consuming task explicitly. A helper may change the row shape.
- Use `source` when one required helper must receive the original arguments
  on every input. Both functions need identical fixed positional parameters.
  For example, a sort with `"requires": ["clip/T001"], "source": "clip/T001"`
  asks the worker to clip before sorting. On every public example the
  target must call that helper directly, with values equal to the original
  arguments. Include a case where reversing the steps changes the result.
- If that helper returns a list of fixed tuples, label the returned rows
  separately with `source_fields`. For example, a formatter can declare
  `"source_fields": ["position", "post_id"]` for a ranking helper returning
  `list[tuple[int, str]]`. The input posts can have different fields.
- Supply one to eight public `boundaries` using cases owned by the task.
  Use Python literals. A tuple supplies the positional arguments.
  Make sure each required helper runs in at least one public example.
  Preparation rejects contradictory outcomes for the same literal arguments.

The worker and automatic reviewer see these details. The generated public
check runs the boundary examples alongside the other public examples. It
observes Python calls while the target runs and fails if any required
helper never runs across that set. An indirect call counts. This cannot
prove the caller used the return value or that every path preserves order.
Keep independent behavioral checks for these properties. Private checkpoints
stay separate. Omitting `operation` preserves the previous design format.

### Let the host implement grouped loops

Use `"scaffold": "grouped"` in a task design when a direct prerequisite
already returns groups and the remaining work is a traversal or a fixed
block projection. For example, a helper returns `list[list[str]]` and
the target returns `list[str]`. The existing helper takes the same arguments.

```json
{
  "scaffold": "grouped",
  "state": "Use the groups from lanes without changing them.",
  "steps": ["Emit the first item of every group, then the second, and so on."],
  "invariant": "Skip exhausted groups and keep duplicates.",
  "operation": {
    "kind": "map",
    "order": "specified",
    "requires": ["lanes/T001"],
    "source": "lanes/T001",
    "boundaries": [
      {"case": "CASE-001", "given": "([],)", "expected": "[]"}
    ]
  }
}
```

Admit the complete Python function body as a line slot. Both typed
interfaces must use identical fixed positional parameters. The scaffold
requires exactly one source and reserves names beginning with `_lh_`.
The host calls the source once with the original arguments and builds
the loops. Review the allowed choices in `review.json` under `scaffolds`.
The source must return `list[list[T]]`. The target shape determines the choices.

- For `list[T]`, choose `by_group` to flatten or `by_depth` to interleave
  unequal groups. For the example, a reviewer can supply
  `"answer": {"traversal": "by_depth"}`.
- For a list of fixed tuples with an integer group label followed by
  2, 4, 6 or 8 values of type `T`, every group must contain a whole
  number of blocks. The host raises an error for an incomplete block.
  Choose `consecutive` blocks or `outside_in` pairs of half-blocks,
  `zero_based` or `one_based` group labels, and one position per output
  field. For example, `left_1` and `right_1` select the two outermost
  items of the current block. Positions may repeat.

The scaffold takes precedence over the worker's usual output format.
Preparation includes a `suggested_answer` when every public target input
has a matching source example and exactly one selection fits them all.
The runner recomputes this decision from public examples at admission.
A unique choice goes straight to the renderer with `origin: public_solver`
and zero inference calls. Contradictory examples stop execution. Incomplete
pairs and ambiguous choices go to the worker with the surviving options.
Each answer must satisfy one entire layout. An owner reply or retained
answer still goes through validation. Private checks never select a choice.

Only the declared choices are accepted from the worker, reviewer or
saved answer. The route records the choices and the rendered function.
The original file slot, attempt budgets and all acceptance checks still
apply. Omit the scaffold for other algorithms or output shapes.

### Define the output and admit references

A design task can include a `rules` object. State the unit of output,
its order, the stopping rule and the behavior on invalid input. For example,

```json
{
  "rules": {
    "cardinality": "Emit one integer per group, including zero.",
    "one_per": "source",
    "order": "Keep source group order.",
    "stopping": "Process every member before emitting the group total.",
    "invalid": "An empty group contributes zero."
  }
}
```

The four prose fields guide the worker and appear in the review brief.
The optional `one_per` check compares list or tuple lengths in public
and private examples. Use `first_input` for the first positional argument
or `source` for a declared operation source with matching example inputs.
Concrete behavioral tests remain necessary for the prose rules.

A function or grouped task can also declare up to eight `references`.
Each entry contains a tracked `path`, inclusive one-based `start` and
`end` lines and the lowercase `sha256` of that exact UTF-8 span including
line endings. Use public documentation and code only. Checks and project
outputs are excluded. Each span has a 40-line, 16 KiB limit. The host binds
the span to the current candidate and refuses stale content.

The typed `Reasoner` receives the task and reference catalog. It may ask for
two distinct spans per attempt. Reads share the generation budget and leave
digest receipts. With rules or references, a worker can request clarification.
The host validates every returned choice or function and runs the checks.
The only import normalization removes a duplicate plain import from a
returned function when the target module contains just that import and
the matching function. Failed parsing leaves call usage and response hashes
in `generation-error.json` without the raw answer.

### Review ordering warnings

After a design compiles, `local prepare` reports possible conflicts in
`order_warnings` in `review.json` and the CLI output. Each warning identifies
one public case, its input, the task and any declared source helper. Review
these before approving `prepared.json`. A warning does not change the plan,
block preparation or reach the worker.

For an input-ordered map or filter, the review compares the result with the
only list argument or with the source helper's public result for the same
arguments. It skips missing source examples. It checks for permutations,
reordered filter results and maps that rearrange grouped items. For example,
interleaving `[[A, B], [C]]` into `[A, C, B]` changes encounter order.
If intentional, choose `"order": "specified"`, describe the traversal and
prepare again. Otherwise correct the example or the plan.

These checks cannot infer intent from prose or distinguish every value
transformation from a permutation. Absence of a warning does not establish
correctness. No private tests or project code are used to infer order.

### Propose and approve boundary inputs

Install the optional review extra in the planner environment with
`python -m pip install ".[review]"` from the Long Haul source root.
A planner can use the following sequence after adding an operation to
each task that needs extra cases. Use a working directory outside the
target checkout for the review and any Hypothesis caches.

```powershell
$draft = Join-Path $homeDir 'boundary-draft'
long-haul local prepare @plan --clarifications $notes --design $design --worker ministral `
  --suggest-boundaries 3 --out $draft
if ($LASTEXITCODE -ne 0) { throw 'Resolve preparation findings first' }
$sheet = Join-Path $draft 'boundary-review.json'
$answers = Join-Path $homeDir 'reviewed-answers.json'
Copy-Item -LiteralPath $sheet -Destination $answers
```

[Hypothesis strategies](https://hypothesis.readthedocs.io/en/latest/reference/strategies.html)
vary one part of a public literal at a time, including nested text, integers,
booleans, lists and dictionaries. The generator considers up to 128 sites
and requests at most 64 examples per task. It proposes up to the requested
one to eight distinct new inputs. For lists of tuples it can pair a row
with an otherwise identical copy whose first differing field is blank.
It also tries duplicates, integer boundaries and empty strings. For text,
it can preserve the prefix and substitute a non-ASCII letter or digit,
insert a space on a blank line or replace an internal slash with a
backslash. A task without usable seeds can receive fewer proposals or none.
Keep the worksheet and its generator version. Regenerating on another
version can give different inputs.

Inspect each proposed `given` against the input domain. It is a Python
tuple of positional arguments. Supply `expected` in the copy as a JSON
string containing the correct Python literal. For example, use `"None"`
for an absent result, `"''"` for an empty string or `"[]"` for an empty
list. Leave JSON `null` to skip a suggestion. Settle ambiguous behavior
with the owner. Use approved requirements or a separately trusted
reference for answers. Never derive answers from a worker edit or a
private test.

```powershell
$checked = Join-Path $homeDir 'boundary-approved'
long-haul local prepare --repo $repo --kit $kit `
  --admission (Join-Path $draft 'prepared.json') --boundary-answers $answers --out $checked
if ($LASTEXITCODE -ne 0) { throw 'Review the boundary answers' }
$prepared = Join-Path $checked 'prepared.json'
```

Suggestions alone leave admission unchanged. Importing an answered
worksheet checks the revision and admission digest, appends the approved
cases to their operations and validates the new admission. For tasks
with output rules and no operation, approved inputs instead join the
public clarification examples, subject to the same eight-example limit. Treat the
whole edited worksheet as owner input. The digest identifies its base
and does not authenticate the edits. Approve at least one input and keep
at most eight boundaries in total per operation. The model sees approved
examples and the public checker executes them. Keep independent adversarial
tests separate. No Hypothesis installation is needed to run a prepared plan.

### Choose the response shape per task

A task can set `"output": "function"` inside its design record when the
worker tends to return complete Python definitions. Choose this using
observed edits from that model and runtime. Omit the field for the
existing body-only behavior. Either choice works with both planning modes.

```json
{
  "state": "Title text or an absent value",
  "steps": ["Handle absence first.", "Join whitespace-separated words with one space."],
  "invariant": "Word order and case survive.",
  "output": "function"
}
```

Admit the full body of one synchronous top-level function as a line slot.
The model returns a single definition matching the pinned or reviewed
signature. Keep imports inside it. A changed signature, decorators or
additional top-level statements invalidate the response. The host
preserves the original header, checks that reindentation preserves the
body's syntax tree and applies only the permitted lines. The attempt
route retains the submitted definition and the extracted replacement.
Reviewer answers and continuation still use the body replacement shape.
Use a fresh admission when changing the output setting.

### Accept either format for a complete body

Set `"output": "body-or-function"` on an individual design task when a
worker sometimes wraps the requested body in a definition. The runner
still requests `replacement`. It checks a single returned definition
against the same two approved signatures as `function` mode and records
the original function alongside the extracted answer. A different
signature, a decorator or additional statements alongside a redefinition
of the target fail validation. Ordinary bodies can contain local helpers.
The slot must cover the entire body. The reviewed header, examples and
independent checks remain authoritative. Existing admissions and preset
defaults keep their original formats.

### Prepare for a measured worker

Ministral 3 8B is the preferred experimental worker. Use `--worker` by
itself or `--worker ministral` to select it. This choice is opt-in.
Omitting the option leaves manual launches unchanged. For delegated
projects, see [bounded automatic review](local-delegation.md#bounded-automatic-review).

Two experimental presets carry the observations from the nine planned
tasks per format in the local project 05 comparison. Use the same
`--worker` for preparation and for `plan`, `submit` or `chat` with
the approved admission. Supply the matching server and GGUF yourself.

| Worker | Body accepted | Function accepted | Default and launch settings |
| --- | --- | --- | --- |
| `kolibri` | 9/9 | 8/9 | Body, Kolibri 1 IQ1_S on CPU, mmap without repack, batch and microbatch 64 |
| `ministral` | 8/9 | 9/9 | Function, Ministral 3 8B Instruct 2512 Q4_K_M on one CUDA device, q8_0 KV, no MTP or CPU experts |

```powershell
long-haul local prepare --repo $repo --kit $kit --admission $base `
  --clarifications $notes --design $design --worker ministral --out $review
# Inspect and approve the prepared project before launching it.
long-haul local plan --repo $repo --kit $kit --worker ministral `
  --admission "$review/prepared.json" --llama-server $server --model $gguf
```

Both presets require a fresh `focused` design at preparation. Explicit
task formats win. Neither preset enables staged drafting or grants
scheduler qualification. The runner checks the prepared comparison,
then checks the actual artifact key, server build and strategy before
generation. See [the pinned observations](../src/long_haul/local_presets.py)
for exact identities. For Ministral choose `--devices 1` to reproduce
the trial's device selection or omit it for device 0. Keep manual
`--profile` and tuning flags separate from presets.

Use `--worker-profile worker.json` with `local prepare` and a fresh
`focused` design. This optional input is an owner-reviewed summary of
prior runs. Copy `artifact_key`, `profile_id` and `runtime.build_id`
from the same `runtime.json` binding. Supply the build ID as `build_id`.
Compare the same pinned tasks, checks, budgets and strategy across arms.
Count accepted tasks, including zero for tasks blocked by a predecessor.
Keep the underlying records available for review.

```json
{
  "artifact_key": "artifact-v2:0000000000000000000000000000000000000000000000000000000000000000",
  "build_id": "example-build",
  "profile_id": "single-cuda",
  "evidence": "pilot/focused/scores.csv",
  "planned": 24,
  "body": 2,
  "function": 7,
  "stage_below_percent": 50
}
```

The host chooses full functions only when they won more accepted tasks.
Omit `function` for an untested arm. An explicit per-task `output` wins
even when set to `body`. The optional staging threshold defaults to zero.
When the better result falls strictly below that percentage, the host
groups each multi-step algorithm into at most three ordered stages.
It requests short code fragments for the earlier stages. Each uses at
most 128 tokens and one third of the remaining configured token budget.
The final request covers all steps. Fragments are untrusted suggestions
and never become separate edits or checkpoints. All stages share the
attempt deadline. A failed draft can prevent a final edit.

Inspect `choices` in `review.json` before approving the admission.
The profile and resolved design participate in the admission digest.
Live generation checks the model artifact, runtime build and strategy.
Reviewer replies and retained edits do not need a running model.
The evidence reference is descriptive. Long Haul does not authenticate
the counts, certify placement or verify equivalent device settings.
Use comparable measurements and evaluate staging on new work before
adopting a threshold. The example values illustrate the policy.

### Check the resulting candidate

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

### Specify the rows a task consumes

An operation with a required `source` and named `source_fields` can include a
`flow` contract. For example, a planner can specify last-write-wins for
an event log. Here the helper already filters invalid rows. The consumer
keeps the first appearance order of the keys and replaces the full row
on every update.

```json
{
  "kind": "group",
  "order": "input",
  "requires": ["records/T001"],
  "source": "records/T001",
  "fields": {"events": ["experiment", "trial", "status"]},
  "source_fields": ["experiment", "trial", "status"],
  "flow": {
    "consume": "all",
    "key": ["experiment", "trial"],
    "last_write": {
      "case": "CASE-001",
      "argument": "events",
      "field": "status",
      "states": ["ok", "fail", "skip"],
      "given": "([('pilot', 1, 'ok'), ('extra', 0, 'fail')], 4)"
    }
  },
  "boundaries": [{"case": "CASE-001", "given": "([], 0)", "expected": "[]"}]
}
```

Use `consume: all` when all helper rows contribute and `consume: filtered`
when the plan permits further selection. Input order refers to the helper's
output. Supply `key` for grouping or deduplication. An optional
`exclusive_stop` names an excluded endpoint. The worker sees the expression
for the last included index. Labels must match the helper row width and
must not shadow the helper. These declarations guide generation. The
examples and executable checks determine whether the result is correct.

The optional `last_write` rule adds executable public cases to preparation
without requiring Hypothesis. Use two distinct valid keys in a positional
argument tuple and two through eight distinct string states. The helper
must preserve those rows for every declared state. Input and output labels
must match, and every column except the state makes up the key. Each
ordered old/new pair runs both adjacent and separated by the other key,
including unchanged states. Three states produce 18 examples. Review
the chosen inputs and rule before admission. These examples count as
public when checking separation from private cases.

### Require independent examples before acceptance

For pure functions, supply an optional `adversarial` object inside the
design. Use the same task IDs as `tasks`. For each task, supply 1–1,024
examples in the same literal format as `boundaries`, up to 16,384 total.
For example, the entry for the first capture task could be
`"capture/T001": [{"case": "CASE-001", "given": "'  Red   fox '", "expected": "'Red fox'"}]`.
Use a separately authored reference or oracle. Preparation checks case
ownership and rejects repeated positional inputs within a task, including
overlap with public examples and checkpoints. It cannot certify independence
or check that an expected answer is correct.

Keep admissions and run directories with the owner. They contain the
examples. Worker prompts, automated review packets and the candidate
repository do not receive them. After the ordinary checks and gap report
pass, the runner materializes the final commit and checks each producer
in a separate Windows AppContainer process with a 120-second limit.
Each call must return the expected top-level type and value and leave
its arguments equal to their original values. Any failure or missing
result blocks acceptance, even if all requirements have passing public
evidence. A passing receipt includes the independent example count and
a digest of `adversarial.json`. The wait command rechecks the revision,
admission and producer outcomes. Omitting the suite retains the original
acceptance rules.

## Check each producer before using it

To stop a bad implementation before a dependent task runs, include
`design.task_checks` alongside `design.adversarial`. Each object maps
every task ID to 1–1,024 owner-supplied examples with `case`, `given`
and `expected` in the same format. The limit is 16,384 per suite.
For each task reserve separate inputs for public checks, checkpoints,
the task gate and the final gate. Task checks require a final suite.
Omitting the task suite keeps final-only behavior.

After ordinary checks pass, the runner tests that producer on its exact
commit in a fresh AppContainer. A failure returns `task_review` with an
`@task/` case ID. Missing evidence leaves the plan incomplete. In either
case the answer stays outside the retained prefix and downstream work
stops. The individual task result describes ordinary checks only. Use the
plan decision for acceptance. A continuation reruns the gates on replayed
answers. The final suite still checks the combined revision. The wait
command verifies all `task-check.json` records against the admission,
producer commit chain and receipt digest. Keep the private suites outside
the worker checkout and out of reviewer guidance.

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

## Repair after a public example fails

When a focused Python task fails its own generated public check and has
another attempt available, the executor replays the reviewed examples on
the rejected Git revision in a fresh Windows AppContainer. It tries shorter
argument representations first, preserving review order on ties. It records
the revision, public predicate and first reproducible mismatch in the
attempt's repair.json. A null example means replay provided no usable hint.

The next prompt uses the original specification and one public input,
expected value and observed literal or exception class. The observation
is untrusted. When clarification is available, the repair prompt asks for
a specific missing requirement. Initial prompts stay unchanged. Scaffold retries retain the rejected choices. If replay is
unavailable or ambiguous the supervisor falls back to failed case IDs
and the previous edit. No private checks, traceback or exception messages
feed this probe. Reviewer answers and deterministic solutions still run
once. The probe spends the existing wall budget and cannot grant acceptance.

To include an execution trace, set `"trace_repair": true` on a reviewed
Python design task. This is off by default. The isolated probe keeps the
last 16 line events of the failing call and resets the buffer between
examples. The host maps those numbers to statements in the pinned function,
omits nested function bodies and bounds the encoded list to 640 characters.
The trace may contain literals from candidate code. It contains no frame
locals or stack dump. A line event indicates execution, without proving
which branch was wrong. The worker is prompted to check the proposed fix
against the input and nearby cases. The original verifier still decides.
Trace overhead shares the task deadline and prompt budget.

Supervised focused Python retries that change only formatting, comments
or function docstrings stop as repeated edits. Changed implementations
still run through all required checks. A failed private check still goes
to review.

## Compare candidates after a failed draft

A reviewed Python task can set "candidates" to "adaptive" or "compare".
Set the feature budget's max_attempts to at least three. The default remains
"serial". A comparison uses at most three proposals within the same wall
deadline and per-attempt token limit.

1. Run the ordinary draft. Stop on success. Reviewer answers and unique
   public solver solutions are still evaluated once.
2. After an observed failure, request a repair with the normal public feedback.
3. Request an independent draft from the original context with seed 84 in
   place of the default 83. It sees neither rejected code nor repair feedback.
   Adaptive mode skips this call after a passing repair and records
   independent_skipped as repair_passed. It still tries an independent
   draft after a failed, malformed, duplicate or declined repair when time
   remains. Compare mode samples the independent draft even after success
   so a reviewer can inspect disagreement.

All distinct proposals start at the same base revision. The first candidate
to pass every required public check wins. A duplicate, malformed answer,
abstention or partial pass cannot win. An unsuccessful comparison returns
the last checked candidate for review. A clarification request can still
escalate. The choice is deterministic given the observations. Model output
is not guaranteed reproducible.

The optional selection_examples list on each task accepts up to 16 public
examples with the same case, given and expected fields as clarifications.
For example, a normalizer can distinguish stripping from collapsing spaces
with the following fields added to the task plan.

~~~json
{
  "candidates": "adaptive",
  "selection_examples": [
    {"case": "CASE-001", "given": "' a    b '", "expected": "'a b'"}
  ]
}
~~~

These reviewed examples strengthen the public check even in serial mode.
They stay outside the initial generation prompt and may appear in repair or
review feedback. They must not overlap private inputs. Only the selected
commit advances to private checks and integration. Private failures escalate
without reranking other candidates.

The task's result.json retains chronological attempts and a selection record
with candidate statuses and the winning attempt number, or null if none
passed. Use candidate_commit and the selected receipt for downstream evidence.
The final attempt can disagree with the winner.

## Measure local work and model an API price

Local tasks and plans write usage.json in their output folders. Read one
record offline with the following command. The two example rates are
illustrative USD amounts per million tokens. Omit both to see raw counts.

~~~console
long-haul local usage --run RUN_DIRECTORY --input-per-million 2 --output-per-million 10
~~~

The plan includes its tasks. Sum distinct plan invocations across reviews
and resumptions, never the plan and its children together. A task verdict
covers public evaluation. Use the plan verdict and verification receipt
for end-to-end success, including private checks. The counters are local
observations and have no role in acceptance.

- Calls count completion requests including retries, discarded drafts and
  failed calls. Input tokens cover rendered local prompts. Generated tokens
  count reported output. A missing output count increments unmetered_calls
  and leaves same_token_api_usd null. A deterministic answer needs no call.
- Completion seconds cover the completion calls. Wall seconds cover execution
  after admission, including checks and any worker startup inside that span.
  A shared worker may load only on the first run. These times overlap.
- The report contains aggregate counters, without prompts or generated code.
  The price scenario multiplies local counts by the supplied input and output
  rates. It assumes no cache discount, extra reasoning tokens or tool charges.
  Different tokenizers and different implementation strategies can materially
  change API consumption.

For an actual savings study, freeze identical starting revisions, task
definitions, budgets and checks for both systems. Retain the provider model,
dated price schedule, actual billed token classes and tool charges. Measure
idle-adjusted energy over each local run and multiply kWh by the local
tariff. Report hardware amortization, operator time and paid escalations
separately. Include failures and retries in total cost. Divide by verified
project completions and report completion rate and latency alongside it.
Only compare savings at comparable delivered quality. With no verified
completion the cost per success is undefined.


## Compare supervised and direct implementation

The primary comparison holds the hosted model and approved work fixed.
One arm asks that model for all edits. The other asks it to supervise
Long Haul, resolve escalations and review the result. Both arms go through
the same evaluator. Include every hosted turn in each arm, even those
used to decide whether to delegate. Count each batched turn once across
the projects it serves. Price local inference through its measured power
and operating costs. Never substitute local token counts for hosted usage.

~~~console
long-haul local compare-cost --study study.json
~~~

An example study with illustrative rates follows. Each project lists
plan output directories relative to the study file, in execution order.
Supply actual counters from the hosted harness and include every resume.
The first run in this example escalated in the supervised arm.

~~~json
{
  "prices": {
    "model": "same-hosted-model",
    "as_of": "2026-12-29",
    "input_per_million": 8,
    "cached_per_million": 0.4,
    "output_per_million": 40,
    "usd_per_kwh": 0.15
  },
  "energy_scope": "Worker GPU above idle during local execution",
  "direct": {
    "turns": [
      {"id":"a","phase":"implementation","input_tokens":800,"cached_input_tokens":0,"output_tokens":300,"reasoning_output_tokens":60}
    ],
    "projects": {"demo":["direct/demo"]},
    "energy_wh": 0,
    "other_usd": 0
  },
  "supervised": {
    "turns": [
      {"id":"b","phase":"handoff","input_tokens":240,"cached_input_tokens":0,"output_tokens":40,"reasoning_output_tokens":0},
      {"id":"c","phase":"escalation","input_tokens":600,"cached_input_tokens":200,"output_tokens":150,"reasoning_output_tokens":20}
    ],
    "projects": {"demo":["supervised/demo","supervised/resume"]},
    "energy_wh": 3.5,
    "other_usd": 0
  }
}
~~~

Use one rate schedule for the whole study. The phases are planning,
handoff, implementation, escalation and review. Cached input is a subset
of input. Reasoning is a subset of output. Explicit cache writes are
unsupported. Record non-token expenses such as tool fees, hardware and
operator time in other_usd and document the breakdown with the study.
Keep shared preparation outside both arms or include it in both.

The report checks project admission, base, validator identity, reply order
and final verification receipts. It rejects reused run paths and turn IDs
and requires fully metered plans. It trusts the caller's turn list, prices,
energy measurements and project selection. Archive the raw usage events
alongside the study. It cannot detect omitted hosted turns or authenticate
a bill. Savings equal direct cost minus supervised cost. A negative amount
means delegation cost more. If verified project sets differ or are empty,
the savings estimate is null. Per-success estimates include failed work.


## Batch independent Python tasks in one supervisor session

The optional Python entry point `long_haul.work.local_project_batch.run_project_batch`
takes a pinned project, a trusted kit, a fresh output directory and a hosted
session supplied by the caller. It keeps that session for handoff, corrections
and review. Providers own session persistence and metering. Implement
`ask(phase, prompt, keys)` on the session and return a dictionary of exactly
the requested keys and nonempty string values. Preserve the same conversation
across calls. Keep an independent session for each control.

~~~python
from long_haul.work.local_project_batch import run_project_batch

summary = run_project_batch(
    git, project, output, kit=kit, session=hosted_session,
    session_factory=local_worker_factory, retries=1,
)
~~~

Omit the local factory for a direct implementation control. Use a fresh
output path. The ordinary plan runner remains the default for dependent
tasks, shared files, references, operations, scaffolds and checkpoints.
Batch mode requires independent features, one focused line replacement in
a separate Python file per feature, and private early and final checks.
Declare dependencies accurately. The bridge checks the declared shape but
does not infer independence from program semantics.

After the handoff, each local task is screened on its own pinned base.
Screen outputs are provisional. The first escalation groups all unresolved
tasks, including private failures. It includes each signature, requirements,
failure category and at most one matching public example. A reply of
`@inspect` requests the other public examples. Private inputs, logs and
rejected code stay out of the packet. Supplied bodies are rebound to the
original slots and rerun through the ordinary cumulative plan verifier.
Only its complete receipt counts. Remaining failures can trigger a bounded
correction in the same session. The hosted review cannot grant acceptance.
A declined handoff or malformed response interrupts the batch.

For accounting, include every screened task's usage record once, each
numbered plan's top-level record once, and every hosted turn including
handoff and review. The existing compare-cost command expects ordinary plan
chains and a common price schedule. Do not feed it screened subruns as if
they were independent verified projects.

## Estimate capacity before continuous operation

Use `long_haul.work.local_budget.savings_percent` with comparable totals in
one unit. Identify projects using their base, admission and verifier hashes.
The alternative must preserve every verified baseline project for savings
to be defined. Compare the same supervisor against direct implementation
first, then against a fixed reference model. Include model-specific cache
and reasoning charges once. A free endpoint with a zero baseline cost has
undefined dollar savings. Track its observed usage separately.

`Window` and `affordable_batches` in the same module are advisory pacing
helpers. Use a conservative upper bound on percentage points per batch
from isolated measurements for each provider window. Pass the meter's
resolution, outstanding reservations and concurrent demand in the
uncertainty allowance. The smallest capacity across windows wins. Refresh
on reset. Missing or zero charge observations cannot establish capacity.
The caller owns atomic reservations, polling, backoff and dispatch.

At a fresh weekly reset a 20% reserve permits average automated use of
80/168 percentage points per hour. A 10% reserve permits 90/168. An
already depleted window needs its own remaining balance and time to reset.
API prices, nominal credits and subscription percentages use different
units. A short run cannot demonstrate week-long availability.
