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

## Held-out transfer evidence boundary

`long_haul.experiments.transfer.freeze_transfer_view` reads explicitly selected observation IDs from the existing benchmark store and returns immutable serialized copies plus a digest. A typed vessel inventory binds every selected resource to a unique owner. Source observations must exclude all resources on the target vessel, including cross-node placements; calibration observations may use any subset of its resources and must fit the declared observation-count budget. Unknown or ambiguous ownership is rejected. Selected observations require bound runtime version/build, artifact revision, profile and exact resource identities. The digest includes the ordered selections, contents, target, ownership map, budget, and a canonical stable-facts projection of vessel class, nominal resource kind/model/architecture/capacity, and in-vessel link endpoints, kind and directness. `stable_facts()` returns a fresh copy for each policy. Names, notes, metadata, measured link rates, latency, paths and lease state are excluded; unknown nominal values remain unknown. These facts are supplied by the trusted inventory and are not proof of measured capability. An offline comparison can check that policies used the same frozen view. Unselected target outcomes are not returned. Fixture provenance is retained; it is not converted into measurement.

This is a cooperative data boundary, not process isolation or proof that a policy did not read the original store. The experiment orchestrator must withhold the store and held-out outcomes, enforce the same digest for every arm, and decide the calibration IDs and budget before analysis. The function neither chooses anchors nor evaluates transfer accuracy. Physical vessel measurements, anchor rationale, stable-fact separation, policy baselines and compiler packaging remain open under [#169](https://github.com/pH34r-pH/long-haul/issues/169).
