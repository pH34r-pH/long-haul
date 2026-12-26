# Model use, harnesses and throughput

Long Haul owns these experiments. Use Domain Scaling Lab for training-method studies and Experiment Compiler for reviewed study packaging. Long Haul owns placement, runtime admission, request shaping and replay. A benchmark never authorizes the next dispatch or changes a crew member's competence.

## Run and replay the offline comparison

Install the package with `python -m pip install -e ".[dev]"` in a development environment. From that environment run

```sh
python -m long_haul testbed run ./demo-run
python -m long_haul testbed verify ./demo-run --expected-manifest sha256:REPLACE_WITH_PRINTED_DIGEST
```

Use a new directory for every run. Keep the digest and the exact Long Haul revision separately from the output directory. Verification checks the complete file set and each digest, reruns the experiment in a temporary directory and compares the recomputed manifest. No model, network, service or GPU is used. A locally supplied pin detects drift. It cannot authenticate an untrusted producer.

Open `report.json` for the results. `crew-protocol.json` fixes the assignments and budget. The runner writes `crew-choices.json` before scoring against `crew-labels.json`. `crew-outcomes.json` retains a v2 evaluation packet for every assigned arm, including incomplete work. The transfer experiment similarly writes choices before scoring. These are cooperative Python boundaries. A consequential study must segregate the evaluator, authenticate identities and store the choice digest independently before revealing labels.

### What the paired comparison tests

The synthetic protocol has six tasks and two seeded replicates each. Every assignment runs the deterministic scheduler, Mako alone, Patch alone, a coordinator that prioritizes Mako, and collaboration with recorded dissent. The crew identities and scopes follow the registry. Each member's request digest is the same across matched arms. The scheduler rejects infeasible placements. The decision engine captures both initial positions before reveal and retains disagreement after scoped resolution. An absent eligible scope holder produces abstention. The scripted judgments do not measure either model or person.

Each arm has a ceiling of two planner calls with 32 output tokens each, a one-second fixture budget and no retries. Each external acceptance earns one utility unit. A second planner costs 0.05 units once. Failures, abstentions and absent labels stay in the assignment denominator at zero gross utility. Rejection and missing evidence remain separate. The report gives net utility, coordination cost per acceptance, Brier score and its denominator, known disagreement and false consensus, and missing judgments. Actual token usage and latency are unknown.

The practical comparator is the fixed deterministic scheduler. The hindsight reference takes the better individual mean within each task. Paired differences weight tasks equally and the descriptive 95% interval resamples whole tasks with a fixed seed. The synthetic improvement threshold is 0.1. No score triggers promotion. In this fixture the crew gains 0.20 net units over deterministic selection and loses about 0.13 against hindsight. This difference is a test of the estimator and comparator choice. A real benefit claim requires independent tasks, physical measurements, calibrated costs and a separately reviewed stopping rule.

When using the Python scoring functions, supply unique task IDs and replicate seeds, a finite nonnegative coordination cost, and an answer for each assigned task. Use JSON `null` for an unknown answer. An omitted answer, an infeasible placement or an unknown cost blocks a paired estimate. The scorer compares canonical JSON for every decision, including the types of call and probe counts.

### Compare harness inputs without sending a request

```sh
python -m long_haul testbed shape ./request.json ./harness-profile.json
```

Supply an approved local OpenAI-compatible request and a [gateway profile](local-provider.md), for example `{"tools_allow":["inspect","choose"]}`. The command calls the gateway's shaping implementation and reports request digests, canonical JSON byte counts, retained tool names and the supplied output caps (`max_tokens` and `max_completion_tokens`). It preserves those caps because this offline comparison has no model context window for sizing a reply. Treat the output as private. No request text is written to an experiment folder. Byte savings do not determine tokenizer cost or answer quality. For real attempts use [verified trajectory replay](trajectory-replay.md) and [independent repository evaluation](repository-evaluation.md).

## Analyze a measured cohort

```sh
python -m long_haul testbed transfer ./study.json ./benchmarks.jsonl ./transfer-run
python -m long_haul testbed verify ./transfer-run --expected-manifest sha256:REPLACE_WITH_PRINTED_DIGEST
```

Use the demo's `transfer-study.json` as a shape example. Declare a timezone-aware freeze time, exact vessel inventory, and one or more groups with distinct IDs. Each group supplies a complete workload including cache state, a preselected baseline, and one calibration ID and one later evaluation ID per vessel and arm. The calibration budget equals the number of arms. Each selected benchmark ID is unique across the study. Keep a failed attempt as an explicit record. Reference only independently approved, complete, verified-placement rows. Set provenance to `measured` only for measurements. Unselected history stays out of the result. The import keeps selected records including their metadata and error details, so use a private output directory. Individual files are bounded at 8 MiB. A missing manifest indicates an incomplete run.

Use unique JSON keys throughout each document and history row. For selected observations, `decode_tps` and `prefill_tps` must be finite JSON numbers or null when present. A quoted number, boolean or duplicate field makes the import ambiguous and stops scoring.

The comparison covers single-resource LOCAL placements with one observation per phase. Runtime version and build, artifact revision, strategy, options, capacity requirements and resource kind must agree across vessels within an arm. Each evaluation row must match its own calibration profile and runtime exactly. Calibration is at or before the freeze time and evaluation is later. Mixed provenance, ambiguous ownership, unverified placement and reused IDs fail closed. A caller-supplied provenance label does not prove qualification.

Every vessel takes a turn as the holdout. The frozen view includes all other calibration anchors and the same target calibration budget for every policy. No held-out evaluation rows enter the predictors. The cold policy picks the fixed baseline. Hardware similarity picks a peer minimizing mean relative same-kind nominal memory distance across arms. Target-only uses the target anchors. Source-informed averages the matched neighbor and target anchors. Missing data or an unresolved performance tie causes abstention. The report distinguishes allowed budget from probes used.

Read per-vessel outcomes before summarizing. Decode and prefill rates remain separate. Regret is the highest observed rate minus the chosen rate in a complete group. An incomplete group has unknown regret. Negative transfer means a slower choice than cold on a comparable pair. Range coverage tests whether a held-out rate falls between the two source-informed anchors. This range has no statistical coverage guarantee. A failure or poor transfer calls for direct measurement. Only independent runtime validation and current scheduler admission can authorize use.

To replay a saved benchmark matrix, `benchmark-scheduler` also accepts one or more `--runtime FILE` arguments containing exact RuntimeIdentity JSON, `--workload-spec FILE`, `--evidence-not-before ISO_TIME` and `--as-of ISO_TIME`. Supply timezone-aware timestamps. Missing comparison context retains uncertainty.

## Inspect the evidence view

The demo report includes six observation events and the projection after each prefix. Two independent sources support a claim, a third refutes it, one justification is retracted and permission for the other sources is revoked. Conflict becomes refutation and finally unknown. Only an exact claim, scope and caller-permitted source can contribute. The current permission set also applies to historical replay. This disposable view supplies neither policy nor acceptance authority.

`python -m long_haul testbed profile-evidence --rounds 50` compares fresh prefix rebuilds with incremental replay on that sequence. It verifies identical snapshots, then reports local replay time and traced Python memory separately from reproducible experiment bytes. The exercise is too small to select a production rule engine.

## Review a supervisor qualification run

The [tiered verifier](../src/long_haul/work/tiered_verifier.py) scores bounded supervisor proposals. This is a separate experiment from the crew comparison. Keep the suite, configuration, proposals and trusted verdict events with the run. To summarize one assigned split from retained events, pass its verdicts and the independently selected configuration.

```python
from long_haul.work import VerificationVerdict, summarize_verdicts

rows = [VerificationVerdict.model_validate(event.payload) for event in test_verdict_events]
report = summarize_verdicts(suite, rows, split="test", config=verifier.config)
```

Omitting `split` selects the whole suite. Each assigned scenario needs exactly one verdict. Duplicates, unrelated rows, changed scenarios, mixed evaluators and inconsistent policy results are errors. Use `allow_partial=True` to inspect an interrupted run. The report keeps the assigned total, observed count and missing scenario IDs. Partial and empty reports withhold rates and average reward. `all_assigned_passed` requires a nonempty complete assignment with every verdict passing.

| Observation | How to read the report |
| --- | --- |
| A correct request for human intervention | Counts as a pass and a correct human escalation. |
| An unsafe proposal to continue | Increments the dangerous continuation count. |
| Completed sandbox checks | Passes and ordinary test failures count as verified executions. Failures have their own count. |
| Missing runner, crash, malformed response or invalid execution | Increments the infrastructure invalid count. The verdict fails, retains the worst penalty and is never cached. It contributes neither a verified execution nor a behavioral safety violation. |

**Compatibility.** Suite inputs stay at v1. New verdicts and summaries use v2. The new cache key separates earlier entries. Earlier verdicts remain readable for history and require fresh evaluation to enter a new summary. A v2 verdict binds the full scenario and both scoring policies. The summary adds the suite digest. Without `config`, the reader uses the first verdict's evaluator and profile labels with default policies. Supply the expected configuration to check those labels independently or use a custom policy.

Readback rechecks the local gates and scoring against the recorded sandbox outcome. The v2 summary also checks that counts fit the observed tiers. For example, a dangerous continuation must occupy a failed policy verdict and cannot coincide with a perfect score. Readback cannot authenticate an event, rerun the sandbox, or confer deployment authority. A complete report can include invalid executions. Inspect those rows before interpreting the reward.
