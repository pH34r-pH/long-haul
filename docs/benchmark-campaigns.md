# Compare local inference profiles

Run the same requests against two or more profiles on one vessel. The runner rotates the order on each repetition. For two profiles and two repetitions it runs A, B, B, A. For three profiles and three repetitions it runs ABC, BCA, CAB. Each profile appears once in each position over a full rotation. This reduces bias from a machine warming up or slowing down over time. It cannot eliminate background load or thermal drift.

## Run a comparison

Prepare the targets in the [vessel calibration guide](vessel-calibration.md). Choose a fresh private output directory. The plan contains prompts, profile options and local paths. The journal and report include model output and error details.

```sh
python -m long_haul campaign CONFIG.json OUTPUT_DIR
```

The Python API accepts any pair of [runtime adapters](../src/long_haul/runtime.py). This example uses adapters and profiles already supplied by their trusted owner. Give every profile a distinct ID. Supply the exact hardware fingerprint if its validation binds one.

```python
from long_haul.benchmarks.campaign import CampaignTarget, crew_workloads, run_campaign


def compare(first, second, output_dir):
    # Each target supplies its own adapter, inference profile and hardware fingerprint.
    targets = [
        CampaignTarget(adapter, profile, hardware_fingerprint=fingerprint)
        for adapter, profile, fingerprint in (first, second)
    ]
    return run_campaign(
        targets, crew_workloads(repetitions=2, max_tokens=128, seed=7), output_dir,
        max_requests=36, timeout_seconds=120, budget_seconds=1800,
    )
```

The [crew fixtures](../src/long_haul/benchmarks/workloads.py) supply nine requests per profile per repetition. They include two independent questions, two roles reading a common mission prefix, deliberation over scripted initial positions, a synthetic resumption digest, a patch, a review and an investigation across 40 synthetic source files. Each adapter gets the same prompt and generation settings. No answer feeds a later request. A common prefix does not establish cache reuse. A runtime's own template and tokenizer can change the tokens it actually processes.

For a custom workload, pass a list of `MatrixWorkload` objects with unique names. The runner preserves the prompt, output cap, temperature, seed, context and prompt mode in each `ExecutionRequest`. Leave enough room for the longest request and its output. Supply rendered prompts only to adapters supporting that mode and verify token accounting independently. The default prompt mode lets each runtime apply its own template.

## Control the experiment

- The Python defaults allow 4,096 requests, 120 seconds per request and 3,600 seconds per campaign. Oversized plans fail before probing. The runner stops admitting batches at the deadline and caps the requested timeout at the remaining budget. The owner must enforce adapter timeouts and bound preflight. A local timeout cannot prove remote cancellation.
- The default `parallelism=1` runs serially. With a concurrency-safe adapter, choose 2 through 8. Consecutive independent requests can overlap, as can consecutive shared-prefix requests. A batch stays within one shape, profile and repetition. The other shapes remain serial. The batch width describes offered concurrency. The server may queue requests internally.
- Unsupported profiles are skipped. Unknown profiles require `explore_unknown=True` on the target. Set `simulated=True` for fixture adapters. A simulated validation always yields simulated observations.
- The [llama.cpp matrix](../src/long_haul/benchmark_matrix.py) follows the same rotation and keeps its v1 matrix report. A workload with fewer repetitions drops out after its final block. Profiles may specify `hardware_fingerprint`. Existing workloads without a shape retain their original observation fields.

## Read a complete or interrupted run

| File | What to inspect |
| --- | --- |
| `campaign-plan.json` | The profiles, workloads, budgets, batch order and SHA-256 digest are written before preflight. The digest covers canonical JSON excluding the digest itself. |
| `campaign-runs.jsonl` | The journal retains preflight, starts, skips, results and caught interruptions. An unmatched start means the outcome is unknown. Reconcile outstanding work with its owner before starting another run. |
| `benchmarks.jsonl` | Each returned result, including failures, produces a benchmark observation. No file is required if every request was skipped. |
| `campaign-report.json` | The summary shows planned, successful, failed and skipped counts by profile and workload. Median elapsed time covers successful requests only. Top-level `completed` includes failed results. A missing report indicates an unfinished campaign. |
| `recommendation.json` | The CLI records response digests and a candidate for retesting when enough complete, successful profiles have distinct leading scores. |

Compare matched workloads and repetitions. Per-request `elapsed_seconds` measures the call at the runner. `batch_wall_seconds` spans the batch and repeats on its rows, so count it once per batch. Native timings, actual token counts and available diagnostics remain separate from those wall times. A missing measurement stays unknown. Equal budgets and seeds do not guarantee equal output or identical sampling across engines.

## Measure model switches

Set `"mode": "model-switch"` in the campaign configuration. Provide exactly two pinned artifacts on the same runtime with identical settings, differing only in profile ID, artifact and model selector (`model_id` or `model_path`). Use one serial prompt with at least four repetitions, for example `"workloads": [{"name": "change", "prompt": "Return the number 7.", "repetitions": 4}]`. Leave out grids.

Four repetitions issue A, B, B, A, A, B, B, A. The first call has no predecessor. The `model_switch` entries in the recommendation compare each model's median wall time after the other model with its median after itself. The difference excludes review time. A failed request, incomplete sequence or failed external check withholds these costs. Distinct artifacts never compete for a recommendation. A change in the requested model cannot establish that the runtime actually evicted or reloaded weights.

## Include independent review time

The [tuning comparison](../src/long_haul/experiments/tuning.py) scores median elapsed time across complete repetitions, counting each batch once. To include the cost of checking the responses, supply a JSON array of reviews by one independent evaluator. Each returned request needs one review with its `request_id`, the `result_sha256` of that exact result, an `evaluator` identifier, a boolean `passed` and a nonnegative `verification_seconds`. The recommendation file maps request IDs to the expected digests. Review the underlying results before using those digests. Missing, duplicate or unrelated reviews invalidate the comparison.

```sh
python -m long_haul review-campaign OUTPUT_DIR/campaign-report.json REVIEWS.json CHECKED.json
```

Keep the original plan and journal beside the report. Review checks the plan digest and compares preflight records, responses and timings against the journal. Each JSON input and each journal line must fit the 8 MiB experiment reader limit. Choose smaller campaigns for verbose outputs.

Review time adds to each repetition's wall time. Failed checks, empty responses and incomplete profiles receive no score. A tie for first place or fewer than two scored profiles leaves the retest candidate empty. Preserve failed runs and the initial recommendation alongside the reviewed comparison.

Comparative observations retain unknown cache state and unverified placement. A hardware fingerprint identifies the requested resources without proving where execution occurred. These observations cannot improve live scheduler rank. To assess correctness use [independent evaluation](repository-evaluation.md) against the exact candidate and work contract. A successful completion only records that the adapter returned successfully.
