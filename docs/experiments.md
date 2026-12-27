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

## Held-out transfer evidence boundary

`long_haul.experiments.transfer.freeze_transfer_view` reads explicitly selected observation IDs from the existing benchmark store and returns immutable serialized copies plus a digest. A typed vessel inventory binds every selected resource to a unique owner. Source observations must exclude all resources on the target vessel, including cross-node placements; calibration observations may use any subset of its resources and must fit the declared observation-count budget. Unknown or ambiguous ownership is rejected. Selected observations require bound runtime version/build, artifact revision, profile and exact resource identities. The digest includes the ordered selections, contents, target, ownership map, budget, and a canonical stable-facts projection of vessel class, nominal resource kind/model/architecture/capacity, and in-vessel link endpoints, kind and directness. `stable_facts()` returns a fresh copy for each policy. Names, notes, metadata, measured link rates, latency, paths and lease state are excluded; unknown nominal values remain unknown. These facts are supplied by the trusted inventory and are not proof of measured capability. An offline comparison can check that policies used the same frozen view. Unselected target outcomes are not returned. Fixture provenance is retained; it is not converted into measurement.

This is a cooperative data boundary, not process isolation or proof that a policy did not read the original store. The experiment orchestrator must withhold the store and held-out outcomes, enforce the same digest for every arm, and decide the calibration IDs and budget before analysis. The function neither chooses anchors nor evaluates transfer accuracy. Physical vessel measurements, anchor rationale, stable-fact separation, policy baselines and compiler packaging remain open under [#169](https://github.com/pH34r-pH/long-haul/issues/169).
