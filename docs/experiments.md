# Inference experiments

The [runnable testbed](inference-testbed.md) exercises the two-member comparison below, real gateway request shaping, rotating vessel holdouts and scope-filtered evidence replay. The default cases are scripted. Qualification of real models remains separate.

The first research question asks whether a structured two-member crew adds measurable value over simpler orchestration.

## Baselines

1. Deterministic scheduler using benchmark lookup only.
2. Single LLM planner.
3. Master/subagent hierarchy with one planner and one advisor.
4. Long Haul `NAV-01` + `ENG-01` with independent assessment, typed dissent, consent/scoped authority, and preserved provenance.

## Task family

Use repeated execution-plan selection tasks over controlled variations of:

- model size and quantization
- context length
- latency-sensitive vs throughput-sensitive objectives
- available VRAM/RAM
- asymmetric accelerator topology
- edge vessel available/unavailable
- Tailscale direct vs poor/relayed path
- runtime availability
- injected stale or misleading telemetry

## Metrics

At minimum collect:

- plan feasibility / failure rate
- task success
- time to first token and decode throughput after plan execution
- decision latency
- coordination-token cost
- energy where practical
- plan regret relative to best measured plan
- calibration of confidence
- disagreement rate
- false-consensus rate
- objection usefulness
- rupture recurrence after repair

## Net synergy

For task distribution D, define a mission-specific value function V and compare the cooperative system to the best individual baseline:

`S_net(A,B) = E_D[V(A⊕B) - max(V(A), V(B))] - C_coordination`

`paired_synergy` pairs all four inputs by task and replicate ID. It averages
each arm and the coordination cost within each task, then subtracts the better
baseline mean and mean cost from the crew mean. Each observed task receives
equal weight. This oracle comparator is for evaluation. Report the utility
definition, weights and cost units so the subtraction can be interpreted.
Empty or mismatched pairs raise an error. To migrate from the former
`s_net(results, best_baseline_success)` helper, supply each arm's paired
observations. A single baseline mean loses the task-level comparison.

`false_consensus` compares final judgments, canonicalized under the study's
answer-equivalence rule, with the independently determined correct answer.
Agreement on a wrong answer counts as false consensus. Correct agreement and
observed disagreement both count as false. Report an unknown result when
judgments are missing or when the group agrees but the outcome is unknown.

The synthetic replay records expected-plan equality and a binary loss of zero
for a match or one for a mismatch. A scripted rupture carries no participant
judgments, so disagreement and false consensus are unknown. Latency, token
use and coordination cost are also unmeasured. The scientific program
owns the operational definitions and measurements for empirical comparisons.
See the [source protocol](https://github.com/pH34r-pH/domain-scaling-lab/issues/621),
[study program](https://github.com/pH34r-pH/domain-scaling-lab/issues/620)
and [integration issue](https://github.com/pH34r-pH/long-haul/issues/6).

## Anti-sycophancy control

Consequential runs store each participant's initial judgment before revealing peer positions. Analyze both independent agreement and post-deliberation agreement. Universal post-discussion agreement is not treated as evidence of correctness by itself.

## Stop condition

Do not expand the crew until the two-role architecture either demonstrates positive net value or produces a specific falsifiable question that requires additional roles.

## Hermetic repository benchmark

The [repository attempt fixture](../tests/test_repository_attempt.py) selects context from a frozen toy Git task, runs the scripted harness, freezes the stopped worker's bytes, and records the independent evaluator packet in the existing event store. A corrected candidate passes both checks. A second candidate returns the public answer and fails the sealed case. Both report a successful edit and a settled harness. The synthetic evaluator checks a fixed set of candidate bytes and inputs without executing worker code.

Use `verify_semantic_trace` to read back the canonical result and trace against an independently retained result pin. Then call `long_haul.work.repository_attempt.readback_repository_attempt` with the frozen contract and evaluator profile, the read-back result, and the independently pinned evaluator packet. It checks that the records describe the same attempt and frozen candidate before recomputing the evaluator's disposition.

```sh
python -m pytest -q tests/test_repository_attempt.py
```

This fixture covers the Linux hermetic evidence flow for P0. Runtime isolation, real Pi execution, and scored comparisons have separate qualification gates. [Repository benchmark](https://github.com/pH34r-pH/long-haul/issues/64)

### Read back matched assignments

Use [repository accounting](../src/long_haul/experiments/repository_accounting.py)
for one fixed repository contract and evaluator, with one attempt for each
replicate in arms A (single worker), B (reliability controls) and E
(structured crew). The labels describe a study plan. The reader cannot
establish which treatment ran or whether costs were measured fairly.

1. Fix the task, evaluator, budgets, stopping rule and cost conversion.
   Retain the ordered `Assignment` roster and its `roster_fingerprint`
   independently before execution. Each replicate needs all three arms
   and each attempt needs a unique ID.
2. Verify semantic traces and retain result and independent evaluator
   packet fingerprints under trusted control. Supply one `AttemptEvidence`
   per planned ID. Use explicit missing evidence for an unobserved return
   and keep any measured expense. An omitted row, changed assignment,
   mismatched evaluator, stale pin or different candidate is an error.
3. Call `account_repository_attempts` with the original contract, evaluator,
   roster, observations and `expected_roster_fingerprint`. Preserve the
   returned `report()` alongside the original observations. It gives the
   outcome, terminal, evidence pins and cost components in roster order.
   Retain the underlying identity and usage receipts separately.

One acceptance is the value unit. A valid rejection scores zero. Subtract
each assignment's execution cost once. E also requires a separate coordination
cost, excluded from execution cost. For A and B, include all costs in execution
and leave the separate field absent. Zero is a measured value. Use `None`
for an unknown charge. A missing, failed, invalid or incomplete assignment,
or a required unknown charge, withholds that arm's net value and the paired
comparison. Observed costs and counts of unpriced components remain visible.

Arm net values are **sums**. The paired value is a **mean**. For each arm,
average acceptance less execution cost across replicates. Subtract the
better of the two baseline means and mean E coordination cost from the E
mean. Negative values are retained. The [synthetic cases](../tests/test_repository_paired_accounting.py)
exercise independent evaluator decisions, missing returns, incomplete
pricing, a negative total and a comparison where choosing a different
baseline for each replicate would give the wrong answer.

This check does not run workers or fit weights. It gives no uncertainty
estimate or held-out performance claim. Multi-attempt campaigns, actual
resource measurements, ablations and independent workload admission
remain separate requirements.

### Compare several frozen tasks

Use [repository comparison](../src/long_haul/experiments/repository_comparison.py)
to read a small, predeclared matched study after all selections are final.

1. Review an independent protocol covering common value units, cost rules,
   treatment definitions, stopping rules, eligibility and missing outcomes.
   Retain a `DigestReference` to the reviewed bytes. A digest alone cannot
   establish the protocol's contents, timing or the comparability of tasks.
2. Before execution, retain `comparison_fingerprint(plans, protocol=protocol)`
   with the ordered `RepositoryTaskPlan` records. Each plan fixes a work
   contract, evaluator and complete A/B/E roster. Task digests must be
   distinct even when their display names differ. Attempt IDs must be
   unique across the study.
3. Supply that pin as `expected_comparison_fingerprint` to
   `summarize_repository_comparison`, along with the plans, every
   observation and the protocol. The reader checks the plan before
   consuming observations and reuses the single-task evidence checks.
   Keep all reports and supporting receipts in the same private scope.

Each task contributes one paired mean, irrespective of its replicate
count. The strongest baseline is selected within that task across its
replicates. An unknown task value withholds the overall mean, sample
standard deviation and leave-one-task-out means. The per-task reports
retain the observed costs, states and denominators. With one complete
task the mean is available and between-task statistics stay absent.

These [synthetic examples](../tests/test_repository_comparison.py) exercise
unequal replicate counts, study changes and incomplete evidence. Spread
and sensitivity describe this sample. Claims about other tasks still
require an independently justified design and uncertainty analysis.

### Compare public and independent checks after the run

After final selection and evaluation, trusted control can call
`summarize_repository_verification` with the same frozen inputs as
`account_repository_attempts`. Use fresh iterators if the first call
consumed them. Retain this summary privately beside the pinned accounting
record. A small cell can identify an individual outcome. Never feed these
counts to a worker or use them to select a candidate, retry or tune a run.

For each arm, keep `assigned` as the completion denominator. A settled
worker can lack a usable evaluation. `outcomes` retains missing, failed,
incomplete and invalid assignments, including a timeout after settlement.
Only a valid final acceptance or rejection contributes check results.
`public_passed` counts candidates passing every configured public check.
When the evaluator has no public checks that field is null.

The `paired` table compares public and sealed results on the same frozen
candidate. Each class passes only if all its checks pass. A row counts
candidates once, split by the independent decision. A policy or inspection
failure can reject a candidate even when both classes pass. If either
class is absent, its configuration flag is false, the table is empty and
no assignment is comparable. Report `comparable` alongside assignment
counts. Never treat an unavailable comparison as zero disagreement.

For example, if two workers settle, one passes public checks but fails
sealed evaluation and the other returns no packet, there are two
assignments, one comparable rejection and one incomplete result. An
unknown price withholds paired net value without erasing verified outcomes.
The [synthetic controls](../tests/test_repository_verification_summary.py)
exercise these distinctions. No publication or measurement claim follows.

### Public wheel classification pilot

The [pre-execution record](https://github.com/pH34r-pH/long-haul/issues/64#issuecomment-8136995589)
fixes one new decision on a known development family. The
[task and evaluator](../tests/repository_pilot.py) reuse the historical guard
tree with its public driver. Only the guard is editable. Model input contains
the objective, two exact source lines, the role instruction and four suffix
choices. A one-token grammar limits each proposal to a digit. The adapter
turns that digit into one typed edit. No candidate, test output or oracle
enters another assignment.

The [CPU adapter](../tests/repository_pilot_native.py) records the plan before
the first request. Its caller holds the workstation model slot and checks
admission before every call. Each command runs in a new offline container
with one CPU, 1 GiB and read-only model and runtime files. The
[retained returns](../tests/fixtures/wheel-pilot-returns.json) bind the exact
runtime, prompt hashes, choices, observed prompt tokens and command time.
A failed request consumes its slot. Preserve the failed journal and obtain a
new protocol before another trial.

- A makes a single choice and applies it once.
- B adds a reliability instruction and checkpoints the edit. A fresh session
  reads the frozen result with no further choice.
- E captures independent navigator and engineer positions before either can
  see the other. Only the resolver sees both choices. Retain disagreement
  even when the resolver selects a different edit.

The [hosted replay](../tests/test_pi_pilot_gvisor.py) uses actual Pi with
scripted transport to apply the frozen choices. CI never invokes the model.
All three edits are fixed before the first evaluator result. The same
independent evaluator scores each exact candidate after worker cleanup.
The public-wheel-v1 artifact retains normalized traces, results, receipt
identities, packets and the report for 30 days. A passing replay validates
the evidence path. A rejected candidate is a valid scientific outcome.

Charge one acceptance per 240 seconds of command, worker and evaluator time.
Charge the first two E calls separately as coordination, exactly once.
Durations include per-command admission and container start. Exclude common
asset acquisition, fixture preparation and queue time. Retain all observed
costs on failure and withhold comparisons over budget or with missing results.
Each assignment has the same elapsed ceiling. The prompt, number of calls
and fresh session are treatment differences. Do not infer equal realized
compute. The score is a wall-time proxy. Energy, money, host contention and
the effect of option order are unmeasured.

This is a constrained choice on a public task with possible pretraining
exposure. There is no estimate of general coding ability, held-out benefit
or confidence interval from one task. Do not expand the crew or search.
An interactive model-driven Pi trial, broader corpus and ablations require
separate admission.

#### Recorded result

The [first qualified replay](https://github.com/pH34r-pH/long-haul/actions/runs/52212186535/job/161458435872)
produced [three rejected assignments](../programs/issue-251/evidence/issue-64-wheel.json).
All five choices selected `.zip` for a task requiring `.whl`. All three
workers settled with the same candidate. B resumed and read the edit once.
All three candidates passed policy and inspection and failed both public
and sealed checks. No attempt was discarded.

A used 5.315 charged seconds, B used 7.936 and E used 9.212, including
3.944 for coordination. With zero acceptances, the crew's paired net
value relative to A was −0.016235 acceptance units. The difference is
entirely due to elapsed cost. Stop here. Replaying the same frozen
choices in CI adds no independent observations.

The [main replay](https://github.com/pH34r-pH/long-haul/actions/runs/52214072907/job/161464476558)
reproduced the candidate tree and all three rejections. Its environment,
context and contract fingerprints differed. The contract is part of the
candidate identity, so keep those evidence packets separate. The figures
above use only the original run.

The [readback](https://github.com/pH34r-pH/long-haul/issues/64#issuecomment-8137504839)
records verification of the original archive. The checked-in report
preserves outcome and trace fingerprints and the measured charges.
The [offline test](../tests/test_wheel_pilot_readback.py) checks these
charges against the five retained returns without invoking the model.

### Public selection before sealed evaluation

For a future multi-candidate protocol, pin the ordered slots, recovery
sources, contract and aggregate reservations with
[`plan_fingerprint`](../src/long_haul/experiments/repository_selection.py).
The controller enforces reservations before executing. Supply one verified
public outcome per slot and both cost components, including explicit zeroes.
The selector chooses the first public pass in plan order when every charge
is known and fits. It accepts no sealed verdicts. Archive recovery and fresh
restart refer to an earlier initial slot. The caller must verify the actual
workspace lineage. These policies have offline tests only. The wheel pilot
commits to one candidate per arm and does not use search.

### Offline matched study design, failure taxonomy and stopping rules

Stateless offline modules prepare the broader #64 matrix without running
models, workers, GPU jobs or external services:

- [Repository study design](../src/long_haul/experiments/repository_study.py)
  covers arms A–F plus the AMS follow-up arms (`phased_no_archive`,
  `phased_archive`, `fresh_restart`), the 10 corpus categories and 10
  single-factor ablations. Held-out and external partitions require a
  decontamination receipt and reject tasks used for tuning or with known
  pretraining exposure. Cross-partition checks reject shared `task_family`,
  source repository, commit, tree or ancestry digests. Treatments must match
  across tasks, stay within the frozen `WorkContract` budgets and network
  policy, and declare any within-task non-equivalence upfront. Single-factor
  ablations must name one valid changed factor (including `arm` and
  `external_harness_gaps`) and obey the same role/width expansion guard as
  tasks. `training_authorized` is fixed to `False`.
- [Repository outcomes](../src/long_haul/experiments/repository_outcomes.py)
  (with [cost breakdown](../src/long_haul/experiments/repository_costs.py)
  and [failure/team classification](../src/long_haul/experiments/repository_classification.py))
  records exact-nanosecond uncollapsed cost components (`model_ns`,
  `worker_ns`, `evaluation_ns`, separate `coordination_ns` defaulting to
  unknown `None`, tokens, calls, memory and optional energy), explicit
  `CostConversion` weights rejecting nonfinite or underflowed nonzero
  charges, per-attempt budget checks, the 9-class #64 failure/validity
  taxonomy (verifying attempt/result/packet binding and predicate
  dispositions without masking policy violations behind stale identity or
  non-settled terminals), anti-sycophancy and diagnostic-only oracle
  coverage metrics (requiring complete nonblank initial and final positions
  for consensus or objection usefulness), and deterministic stopping rules.
  Expansion eligibility requires held-out or external evidence backed by
  verified, matched task/arm `RepositoryAccounting` records, and stays false
  on pilot or development partitions, empty/duplicate/unmatched or
  incomplete accounting, unmeasured dimensions, policy violations, strict
  budget overruns (tasks, attempts, wall time, tokens, calls or per-attempt
  overruns) or nonpositive paired net value.

The [design tests](../tests/test_repository_study.py) and
[outcome tests](../tests/test_repository_outcomes.py) verify these checks
offline, including reading back the immutable
[wheel pilot report](../programs/issue-251/evidence/issue-64-wheel.json)
without modifying it or invoking inference.

## Held-out transfer evidence boundary

`long_haul.experiments.transfer.freeze_transfer_view` reads explicitly selected observation IDs from the existing benchmark store and returns immutable serialized copies plus a digest. A typed vessel inventory binds every selected resource to a unique owner. Source observations must exclude all resources on the target vessel, including cross-node placements; calibration observations may use any subset of its resources and must fit the declared observation-count budget. Unknown or ambiguous ownership is rejected. Selected observations require bound runtime version/build, artifact revision, profile and exact resource identities. The digest includes the ordered selections, contents, target, ownership map, budget, and a canonical stable-facts projection of vessel class, nominal resource kind/model/architecture/capacity, and in-vessel link endpoints, kind and directness. `stable_facts()` returns a fresh copy for each policy. Names, notes, metadata, measured link rates, latency, paths and lease state are excluded; unknown nominal values remain unknown. These facts are supplied by the trusted inventory and are not proof of measured capability. An offline comparison can check that policies used the same frozen view. Unselected target outcomes are not returned. Fixture provenance is retained; it is not converted into measurement.

This is a cooperative data boundary, not process isolation or proof that a policy did not read the original store. The experiment orchestrator must withhold the store and held-out outcomes, enforce the same digest for every arm, and decide the calibration IDs and budget before analysis. The function neither chooses anchors nor evaluates transfer accuracy. Physical vessel measurements, anchor rationale, stable-fact separation, policy baselines and compiler packaging remain open under [#169](https://github.com/pH34r-pH/long-haul/issues/169).
