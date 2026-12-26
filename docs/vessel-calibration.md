# Calibrate a vessel and compare local runtimes

Use calibration to choose experiments and [benchmark campaigns](benchmark-campaigns.md) to test them. Only independent validation and the scheduler can admit a profile. Keep the generated directories private. They contain hardware identifiers, local paths, prompts and results.

## Collect local measurements

Run on an idle vessel with a fresh output directory. The default vessel ID is `local`. Choose a unique ID for a study across vessels and use the same ID and resource prefix throughout.

```sh
python -m long_haul calibrate baseline --vessel-id lab-a --storage .
```

Inspect `baseline/vessel.json` for the actual resource IDs, memory domains and sampled headroom. The [calibration record](../src/long_haul/experiments/calibration.py) in `baseline/calibration.json` binds the complete inventory, observation time, channel samples and optional probe failures. A failure returns a nonzero exit status. Keep the record and use another directory for a retry.

- The host copy probe warms two 32 MiB buffers, then measures seven copies. The payload rate describes one Python process and can include CPU cache effects.
- The optional storage probe writes and syncs a temporary 8 MiB file in the chosen directory. It measures warm, buffered reads at 4 KiB and 8 MiB. The slope estimates bandwidth. A negative intercept leaves latency unknown. This experiment cannot predict uncached SSD performance.
- For CUDA, supply `--cuda-library` with the absolute path to a trusted runtime library and `--gpu` with a discovered resource ID. The [isolated probe](../src/long_haul/experiments/cuda_probe.py) matches the UUID, warms the buffers and times 16 copies of 4 MiB in each direction between host and device and within device memory. Add `--peer` to measure a copy from that GPU to a distinct peer where direct access is available. Run a separate calibration for each direction. The worker has a 20-second deadline.
- Supply `--network link.json` to include a previously measured outbound Ethernet or Tailscale [network link record](../src/long_haul/models.py) from this vessel with `latency_ms` and `throughput_mbps`. The operator verifies the measurement time and path. The command sends no network traffic and cannot establish direct-link eligibility.

To estimate serial transfer cost, save an array like this in `demands.json` and run the estimator.

```json
[{"channel": "buffered_read", "total_bytes": 16777216, "operations": 2}]
```

```sh
python -m long_haul estimate-transfers baseline/calibration.json demands.json
```

Each part uses total bytes divided by median payload bytes per second, plus one measured startup cost per operation when available. Missing rates or startup times withhold the total. The result excludes overlap, computation, queueing and model initialization. Its provenance is always estimated.

## Compare Magnitude with llama.cpp

Install the desired engines separately. The [Magnitude adapter](../src/long_haul/adapters/magnitude.py) connects to a trusted, owner-managed loopback service. Start the service and obtain the exact served ID from `GET /inference/v1/models`. The owner verifies the server build, model revision and selected devices independently. The adapter checks the listing before sending a non-streaming request to `/inference/v1/chat/completions`. It never installs, launches, unloads or authenticates a remote service.

Replace the example paths, artifact identifiers, build, model ID and resources below with verified local values. Both targets must describe the same pinned artifact. Save as `comparison.json`.

```json
{
  "targets": [
    {
      "binary": "/opt/llama/llama-completion",
      "profile": {
        "id": "resident",
        "runtime_id": "llama.cpp",
        "strategy": "resident",
        "artifact": {"foundation": "example", "revision": "exact-revision", "quantization": "Q4_K_M"},
        "participating_resources": ["lab-a-CPU"],
        "options": {"model_path": "/models/example.gguf", "threads": 4, "context_size": 8192}
      }
    },
    {
      "runtime": {"runtime_id": "magnitude", "build_id": "verified-build"},
      "explore_unknown": true,
      "profile": {
        "id": "managed",
        "runtime_id": "magnitude",
        "strategy": "managed",
        "artifact": {"foundation": "example", "revision": "exact-revision", "quantization": "Q4_K_M"},
        "participating_resources": ["lab-a-CPU"],
        "options": {"model_id": "exact-served-id", "server_port": 10100}
      }
    }
  ],
  "parallelism": 1,
  "max_requests": 36,
  "timeout_seconds": 120,
  "budget_seconds": 1800
}
```

```sh
python -m long_haul campaign comparison.json comparison-run --vessel-id lab-a
```

The CLI takes the shared Long Haul workstation slot. External services may retain a loaded model across requests and cannot be excluded by that lock. Ensure sufficient independent headroom or run separate matched campaigns. The CLI requires serial execution when using llama.cpp because each call launches a new process. For managed services, set `parallelism` up to eight only when the service supports overlapping requests. After a managed service timeout or transport failure the campaign skips remaining batches. Reconcile any outstanding work before a retry.

By default each target receives nine synthetic crew requests twice. For a shorter campaign supply `workloads`, an array of [MatrixWorkload](../src/long_haul/benchmarks/workloads.py) objects. A minimal entry has `name` and `prompt`. Choose equal repetitions for comparable rounds. Service wall time includes a model-list request. The CLI process pays launch cost on each call. Compare the actual end-to-end paths, separate initial loads from steady operation, and inspect token counts and native timings before making claims about engine speed. Missing timings stay unknown.

## Search profiles within a budget

For a llama.cpp target, add a `grid` alongside `binary` and `profile`. This example samples four configurations.

```json
{"axes": {"threads": [2, 4, 6], "context_size": [4096, 8192]}, "budget": 4, "seed": 7}
```

Raise the request cap to cover all selected trials. The [search](../src/long_haul/experiments/tuning.py) samples without replacement from up to 4,096 combinations, using a deterministic hash order and at most 128 trials per grid. Each trial has its own profile ID. The CLI caps the whole campaign at 4,096 requests. No result automatically changes a runtime configuration.

For a compatible accelerated llama.cpp build, use the `gpu-offload` strategy with a positive `gpu_layers` option. Additional axes include `gpu_layers`, `cpu_moe_layers` (0–32), `expert_io` (`mmap` or `direct` with host-backed experts), `kv_cache` (`f16` or `q8_0`) and `draft_depth` (0, 1 or 2). These flags depend on the exact binary and model. Unknown profiles require explicit `explore_unknown`. An unsupported command or a failed run remains visible.

The first recommendation uses measured wall time. Follow the [review procedure](benchmark-campaigns.md#include-independent-review-time) for independent quality checks and verification time. An evaluator can attach observed `expert_cache_hit_rate`, `expert_transfer_bytes`, `prefetch_accuracy`, `storage_stall_seconds`, `memory_wait_seconds`, `kv_pressure` and `speculative_acceptance_rate` to each review. Rates and pressure are fractions from zero to one. Omit unavailable counters. Review checks the report against its sibling campaign plan and the preflight records. Retain the original plan digest separately since local files cannot authenticate their own origin.

## Test transfer between vessels

The [offline transfer study](inference-testbed.md#analyze-a-measured-cohort) keeps its original v1 behavior. Version 2 adds a `calibrations` array containing one successful calibration per vessel, with matching provenance and identical channel sets frozen by the cutoff. Use matching probe protocols, physical roles and storage paths across vessels. Bind every selected observation to its actual profile resources using [hardware_fingerprint](../src/long_haul/hardware.py). A calibration covers the whole vessel, so its digest may differ from a profile's. Never attach a new fingerprint to historical data.

The additional `calibrated-neighbor` policy chooses the other vessel with the smallest mean relative difference in median channel rates. It breaks distance ties by vessel ID. It then uses that vessel's calibration observations to choose an arm. Compare mean absolute prediction error, held-out regret, missing results, extra probes and negative transfer with the four original policies. Only pairs with a forecast and a measured outcome count toward prediction error. A better forecast can motivate another experiment. It grants no scheduling or acceptance authority.
