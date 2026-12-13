# Check physical memory before dispatch

An adapter can report how much memory a particular model placement needs. Long Haul compares that demand with each physical store on the vessel. For example, if two GPUs need 10 and 8 GiB and have 14 and 6 GiB available, the second GPU is 2 GiB short. Spare capacity on the first GPU cannot cover that deficit.

## Describe physical stores

A [memory domain](../src/long_haul/models.py) identifies a single store within one vessel. Several resources can share it. Each resource belongs to at most one domain. Vessels without domains retain their previous serialized shape.

The [discovery helper](../src/long_haul/memory.py) groups GPU handles by physical UUID, using the lowest reported free space across aliases. Inconsistent totals leave capacity unknown. A single system RAM resource supplies the budget for CPUs and explicitly unified GPUs. Missing identifiers, multiple possible host stores or unavailable headroom never yield an inferred free-space value. Free bytes and sample time can change without changing the [hardware fingerprint](../src/long_haul/hardware.py).

## Supply an allocation census

The adapter supplies one row per participating resource. Each row names its physical domain and the bytes needed simultaneously for weights, the key/value cache, compute workspace, auxiliary allocations and overhead. Charge each allocation once even if several handles can access it. Use an explicit host resource for CPU offload and staging. Set unused categories to zero and leave the report unavailable if a required amount is unknown.

This example uses synthetic numbers for a single GPU. The host supplies the discovered `vessels`, the exact `profile` and `runtime`, and the result of an independent preflight run on that hardware. The profile specifies `options["context_size"]` and the resident or streamed strategy. In a live call, replace the example row with the adapter's census for that same profile.

```python
from datetime import timedelta

from long_haul.hardware import hardware_fingerprint
from long_haul.memory import PlacementReport
from long_haul.runtime import ProfileValidation
from long_haul.scheduler import Scheduler

gpu_id, = profile.participating_resources
domain, = (d for v in vessels for d in v.memory_domains if gpu_id in d.resources)
report = PlacementReport.from_census(profile, runtime, [{
    "resource_id": gpu_id, "domain_id": domain.id,
    "weights_bytes": 6 * 2**30, "kv_bytes": 2**30,
    "compute_bytes": 256 * 2**20, "auxiliary_bytes": 0,
    "overhead_bytes": 128 * 2**20,
}])
validation = ProfileValidation.for_profile(
    profile, runtime=runtime, state=result.state, rationale=result.rationale,
    timestamp=result.timestamp, depth=result.depth, provenance=result.provenance,
    hardware_fingerprint=hardware_fingerprint(vessels, profile.participating_resources),
)
scheduler = Scheduler(
    vessels, validations=[validation], current_runtimes=[runtime],
    placements=[report], headroom_max_age=timedelta(seconds=30),
)
```

Bind a new validation at observation time. Never attach today's hardware identity to historical results. For a scheduler using additional inter-vessel links, supply the same links to `hardware_fingerprint` and `Scheduler`.

## Select and recheck

Supplying `placements` requires exactly one matching report per candidate profile. The report binds the complete profile and runtime. A changed context, strategy or device mapping requires another assessment. Estimates can rule out a placement. They grant no runtime qualification or ranking credit.

For static planning, omit `headroom_max_age` to check total capacity. Dispatch requires an explicit age bound when using placement reports. Supply a new inventory through [PlanAdmission.refresh_inventory](../src/long_haul/scheduler/dispatch.py). Unknown, stale, future or simulated headroom fails the live check. A successful check reserves no memory, so the runtime must still handle allocation failure.

[Executable examples](../tests/test_memory_placement.py) cover shared stores, changed device identities and pressure between selection and dispatch.
