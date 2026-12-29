# Hand a plan to Long Haul or work through chat

For multiple features in one repository, use the [project supervisor](local-projects.md).

The native Windows runner has two local entry points. A supervising agent
can submit a reviewed plan and leave the worker running between calls.
A person can open a terminal chat to direct that same plan, ask about
tracked source or make a small checked edit. Both leave the current branch
and uncommitted files alone.

## Setup

Use the installed CLI with the [local executor prerequisites](windows-local-executor.md).
For plans, install the trusted validator dependencies and prepare the
[pinned feature and admission](local-specified-development.md). Run
from a trusted environment. The kit executes locally as trusted code.
Keep private output directories outside the target repository.
The examples use PowerShell variables for absolute paths.

```powershell
$runtime = @('--llama-server', $server, '--model', $model,
             '--profile', 'single-cuda', '--devices', '0',
             '--cpu-moe-layers', '0', '--draft-depth', '0', '--kv-cache', 'q8_0')
$plan = @('--repo', $repo, '--kit', $kit, '--admission', $admission)
```

## A supervising agent

An agent with shell access can use the [delegation skill](../skills/long-haul-delegate/SKILL.md)
or follow the same CLI protocol directly. The agent and user develop the
specification, review independent expectations and agree on the scope first.
The agent prepares a Git commit and an external admission. Keep the original
planner available to resolve exceptions.

```powershell
$job = long-haul local submit @plan @runtime | ConvertFrom-Json
$result = long-haul local wait --out $job.output | ConvertFrom-Json
$result.state
```

Submission returns a local job directory and ID. Save both. The worker
freezes the admission and reply, then runs the plan in a child process.
Wait blocks on that worker's Windows process handle. It checks process
creation time against the job record to avoid waiting on a reused PID.
Use `--timeout 0` for immediate status or `--timeout 600` for a bounded
wait. Exiting wait leaves the worker alone. Reattach to the same directory
after a timeout. The foreground equivalent is `local plan --audience agent`.

| Wait result | Exit | Supervisor action |
| --- | --- | --- |
| ACCEPTED | 0 | Check the candidate ID, final gaps, cumulative evidence and complete diff. |
| ESCALATED | 1 | Inspect the task, failed cases and draft. Resolve within the approved scope. |
| INCOMPLETE or REJECTED | 1 | Inspect the retained result before taking further action. |
| ERROR or INTERRUPTED | 2 | Inspect the private worker log and reconcile the run. |
| RUNNING | 3 | Keep waiting on the same job. |

Use the exact request ID when [replying to an escalation](local-specified-development.md#delegate-wait-and-reply).
The following example uses additional guidance. A typed answer is also
supported for direct supervisor corrections.

```powershell
$reply = Join-Path $job.output 'review.json'
@{ request_id = $result.result.escalation.request_id
   guidance = 'Keep completed items out of the remaining list.' } |
    ConvertTo-Json | Set-Content -Encoding ascii $reply
$job = long-haul local submit @plan @runtime --resume $result.run --reply $reply | ConvertFrom-Json
$result = long-haul local wait --out $job.output | ConvertFrom-Json
```

A reply is a new run, with fresh checks of the retained inputs and any
new edit. Preserve unsuccessful attempts. A changed test or requirement
requires a new commit and admission. Admit all related features together to run the
project integration checks. For work beyond the approved set, prepare
a new admission on the cumulative candidate. The supervising agent owns
final review and delivery. Local jobs depend on the Windows session and available
model slot. There is no unattended reboot recovery or multi-host queue.
The worker reports local results and does not publish branches.

## Bounded automatic review

For a [focused project prepared with Ministral](local-preparation.md#prepare-for-a-measured-worker),
`local submit` and `local plan` accept `--auto-reviews N`. Omit this
option for the usual handoff at the first escalation. A value of one
through three authorizes that many extra project continuations in this
invocation. Each continuation can spend the admitted task budgets again.
The option selects the pinned Ministral preset. Supply the matching model
and server and omit manual tuning flags.

```powershell
$plan = @('--repo', $repo, '--kit', $kit, '--admission', $prepared)
$runtime = @('--llama-server', $server, '--model', $gguf, '--devices', '1')
$job = long-haul local submit @plan @runtime --auto-reviews 2 --review-policy guided-then-neutral | ConvertFrom-Json
$result = long-haul local wait --out $job.output | ConvertFrom-Json
$result.run
```

The reviewer uses deterministic checks on a rejected complete function,
the public examples, prerequisite signatures and approved steps. It can
flag a missing direct helper call, a selection from a list of matching
items, sorting during an order-preserving filter, or string formatting.
For a [declared operation](local-preparation.md#declare-an-operation-and-its-boundary-cases),
the reviewer uses the approved ordering, required helpers and public boundary
examples in place of guessing these constraints from the rejected code.
These are hints for a new implementation. The reviewer cannot supply a
replacement, edit a test, change scope or accept work. No extra reviewer
model runs. Checks still decide the outcome.

Choose a retry order per task with `--review-policy`. The default
`guided` offers one supported hint. The `neutral` policy requests a
fresh implementation from the approved plan. Use `guided-then-neutral`
or `neutral-then-guided` to try each style once if the same task still
blocks progress. If guidance has no applicable hint, the supervisor
can still use a remaining neutral retry. Every continuation spends one
of the project-wide `--auto-reviews` rounds and revalidates the retained prefix under the
same admission and validators. Both styles require a checked rejection
of a complete function on that task's public cases. If a malformed
response follows a checked rejection, the reviewer can use the earlier
rejected function. Integration, checkpoint and unknown results return
control to the caller.

Projects with [per-task checks](local-preparation.md#check-each-producer-before-using-it)
allow one automatic continuation per blocked task within the submission.
The first applicable style wins. If the task still fails, the caller
receives an escalation even when there are unused project rounds.
A private gate failure goes directly to the caller. The request binds
a public `brief` with the signature, boundary, plan steps, invariant,
required helper signatures and up to two clarification examples.
The agent that called `submit` can reason over that brief and send
guidance using the request ID and run directory above. In human mode
the operator makes the same decision. Long Haul never selects an
external reasoning service or forwards private examples.

When the [independent suite](local-preparation.md#require-independent-examples-before-acceptance)
blocks acceptance, the caller receives an `adversarial_review` request.
Inspect `adversarial.json` for the tested commit and producer outcomes.
The request retains only the prefix before the earliest blocked task.
A manual continuation revalidates that prefix, reruns the suffix and
must pass the suite on the new commit. Keep the examples private.

Each `round-N` directory preserves a complete run. Inspect `review.json`
for the proposed guidance and `reply.json` in the next round for the
request-bound reply. Use the final directory returned as `run` by
`wait` or `output` by `plan` for manual continuation. The outer
`plan-result.json` records the final round number. An accepted job
still requires a matching receipt for all cumulative checks.

## A person in terminal chat

```powershell
long-haul local chat --repo $repo --check verify.py @runtime
```

The starting point is the committed HEAD. For example, ask these questions
or give these directions one turn at a time.

- What does counter.py do?
- What happens when the count is zero?
- Fix counter.py:2 so one item uses the singular and all other counts use the plural.
- What changed?
- Create a branch called review/count
- List branches

Free-text questions go to the local model with a tracked file and one
prior exchange. Replies are informational. The host recognizes explicit
edit verbs such as fix, update and rewrite. Name one exact tracked path
without spaces, optionally with a one-based inclusive line range, such as
`guide.md:4-7`. Edits are limited to 80 lines of existing Python, Markdown,
plain text or reStructuredText outside the spec and build trees. The model
sees the whole selected file within its context limit. Follow-up edits
can refer to the previous file. Use a check relevant to the edit. If omitted,
the chat asks for a tracked Python checker. The checker stays fixed for
that session. On rejection, describe a correction or say cancel.

For a reviewed task list, start a separate chat.

```powershell
long-haul local chat @plan @runtime
```

Say ?Implement the plan.? The runner works through the tasks and returns
any escalation to you. Read the named case and patch, then describe your
correction. To leave, say ?quit?. Add `--resume` with the reported turn
directory to continue later. Plan chat accepts review guidance and
operational commands. It does not accept arbitrary source edits alongside
a plan. A human escalation cannot be resumed as an agent escalation.

Branch creation uses the session's current accepted commit or its starting
commit before edits. It never switches the checkout, overwrites a branch,
deletes a ref or pushes to a remote. Review checked changes before use.
CLI output, kit files and job receipts assume a trusted local operator.
The MCP gateway and its authorization policy are unchanged.
