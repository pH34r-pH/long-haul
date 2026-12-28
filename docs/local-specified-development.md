# Execute a reviewed Specified Development plan

The Windows [local executor](windows-local-executor.md) supports a small, opt-in
profile for implementing a single feature. An owner reviews the behavior, plan,
independent tests and task split before admitting an exact Git commit. A person
or a separate model can draft these records. Drafts confer no authority.

The adapter uses the [Specified Development adoption kit](https://github.com/pH34r-pH/specified-development/tree/5fb712e3c5e990d4a0d5f048a75ae2586649cf94/kit)
and its actual layout and gap validators. It adds a local task format and
owner bindings. It does not dispatch the kit's central program, publish to
a queue, approve a spec, or implement the full authoring metadata format.

## Try the two-task fixture

Start at the Long Haul root in Windows PowerShell. Use the prerequisites in
the local executor guide. Point `$kit` at a separate, trusted checkout of
Specified Development at the revision linked above, and set `$server` and
`$model` to the local llama-server executable and GGUF paths. The kit runs
as trusted Python on the host. Keep it outside the repository being evaluated.
The tested kit source tree is identical at dcb6b721c45d3fa4173652bd22c74ffc4dbd78e3.
Use a fresh directory for each run.

```powershell
$demo = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
$repo = Join-Path $demo 'repo'
New-Item -ItemType Directory -Path $demo | Out-Null
Copy-Item -Recurse tests/fixtures/specified $repo
git -C $repo init -q
git -C $repo add -- .
git -C $repo -c user.name=Pilot -c user.email=pilot@example.invalid commit -qm "Pin freight plan"
$binding = Get-Content tests/fixtures/specified-admission.json -Raw | ConvertFrom-Json
$binding.revision = git -C $repo rev-parse HEAD
$admission = Join-Path $demo 'admission.json'
$binding | ConvertTo-Json -Depth 10 | Set-Content -Encoding ascii $admission
uv run --locked --with jsonschema==4.26.0 --with markdown-it-py==4.3.0 long-haul local plan --kit $kit --repo $repo --admission $admission --llama-server $server --model $model --profile single-cuda --devices 0 --cpu-moe-layers 0 --draft-depth 0 --kv-cache q8_0 --out (Join-Path $demo 'run')
```

The [example](../tests/fixtures/specified/spec/features/freight/index.md)
uses one file per task and intentionally starts with failing implementations.
The first task implements block rounding. The second sees the accepted helper
and implements pricing. Both cases must pass on the final candidate.

## Author a local plan

1. Use the kit's manifest, navigation, overview and self-contained
   `spec/features/<feature>/index.md`. Put observable rules and success
   criteria in the requirement tables. Give each requirement a case.
2. In [plan.md](../tests/fixtures/specified/build/freight/plan.md) keep the
   implementation targets and public interface. Add a section named exactly
   for each task, such as `## T001`. Cite exactly the requirement IDs traced
   by that task's cases. Include all necessary implementation instructions
   in that section. The worker sees the selected rules, section, task and
   acceptance text, its source file and the outputs of its direct parents.
3. Author [tests.md](../tests/fixtures/specified/build/freight/tests.md) and
   independent Python checks from the specification. Verify meaningful
   failures before implementation. Bind one tracked Python entry point per
   case. Keep checker dependencies out of editable paths. The worker receives
   case IDs, with checker output retained only in evaluation records.
4. In [tasks.md](../tests/fixtures/specified/build/freight/tasks.md) give
   each implementation task a heading matching the plan. End its section
   with the exact output path and comma-space separated case IDs as shown.
   Include YAML frontmatter on both the plan and tasks.
5. Use the [execution graph](../tests/fixtures/specified/build/execution-contract.yaml)
   as the sole ordering authority. This local profile accepts the JSON subset
   of YAML, version 1, status `local-reviewed`, one feature and task IDs
   of the form `T001`. Only parents, tests, one existing output path and an
   expected outcome are supported per task. Missing parents, cycles, missing
   cases and unknown fields block dispatch. Repository commands are forbidden.
6. Supply a trusted [admission](../tests/fixtures/specified-admission.json)
   outside the candidate. Pin the exact reviewed commit, feature, case-to-check
   mapping, task-to-slot mapping and per-task budget. Line ranges are one-based
   and inclusive. Integer and calculation slots use a module variable name.
   A previously edited span that moves or changes must be reviewed again.

## Read results

`plan-result.json` lists completed and pending tasks. Execution is serial and
stops on the first rejection, missing evidence or error. Each task starts
from the latest accepted candidate. Every subsequent candidate reruns all
checks accumulated so far under Windows AppContainer. The caller's branch
and working files are untouched. Detached worktrees support review.

Each evaluated task records its contract, patch, candidate ID, observations,
kit-compatible `evidence.json` and `gaps.json`. The gap report uses the
pinned specification and outcomes only from that candidate. Future cases
remain unverified, and a previously passing requirement can regress.
Only the complete plan with no remaining gaps receives `ACCEPTED`.
These are local execution receipts. Publication, merges and accepted
specification snapshots remain separate owner actions.

The kit integration is version-sensitive. Set `SPECIFIED_DEVELOPMENT_KIT`
to the trusted root and run `python -m pytest -q tests/test_local_specified.py`
in an environment containing the validator dependencies to exercise it.
