# Long Haul architecture and offline tour

**Why would a crew choose a CPU when a planner asks for a GPU?** Follow a placement from a resource constraint through a recorded disagreement to an external check. Then compare the size of two model requests and see how a throughput prediction fares on a different host.

The tour uses scripted judgments and simulated benchmark rows. After installation it runs locally with no model, accelerator, service or network connection.

## Make a run you can verify

Use Python 3.11 or later in a virtual environment. From the checkout root, run the following in a POSIX shell with `mktemp`. The first command installs the package and may download dependencies. Skip it if this checkout is already installed.

```sh
python -m pip install -e .
work=$(mktemp -d)
git rev-parse HEAD > "$work/revision.txt"
python -m long_haul testbed run "$work/demo" > "$work/receipt.json"
cat "$work/receipt.json"
```

Expect `kind` of `demo`, `provenance` of `simulated`, `live_model_calls` of `0` and `promotion` of `none`. The receipt contains a `manifest_digest` beginning with `sha256:`. Retain that receipt and the revision separately from the run directory. Keep the same shell open for the rest of the tour.

```sh
pin=$(python -c 'import json, sys; print(json.load(sys.stdin)["manifest_digest"])' < "$work/receipt.json")
python -m long_haul testbed verify "$work/demo" --expected-manifest "$pin"
python -m json.tool "$work/demo/report.json"
```

Verification should print the same digest. [testbed.py](../src/long_haul/experiments/testbed.py) checks the exact file set and each digest, repeats the experiment in a temporary directory and compares the rebuilt manifest. A retained digest detects drift. Authenticating the producer requires separate evidence.

## Follow the data

The demo runs two comparisons. Each records choices before scoring them. The report also contains a small demonstration of how a claim changes when evidence is withdrawn.

```mermaid
flowchart TD
  LhProtocol["Crew assignments and simulated profiles"] --> LhPlans["Scheduler checks feasible placements"]
  LhPlans --> LhDecision["Record choices and any dissent"]
  LhDecision --> LhScore["Compare with fixture labels"]
  LhScore --> LhOutput["Report and hashed manifest"]
  LhInputs["Study and calibration rows"] --> LhPolicies["Freeze four policy choices per target"]
  LhPolicies --> LhMeasure["Compare with held-out rates"]
  LhMeasure --> LhOutput
  LhEvents["Six claim events"] --> LhView["Rebuild evidence views"]
  LhView --> LhOutput
```

### 1. Trace a model-use decision

Find task `memory-pressure`, seed `17` and arm `dissent`. The three fields together identify the assignment. This prints the matching choice and outcome from the compact files without changing them.

```sh
python - "$work/demo" <<'PY'
import json
import sys
from pathlib import Path

for name in ("crew-choices.json", "crew-outcomes.json"):
    rows = json.loads((Path(sys.argv[1]) / name).read_bytes())
    row, = [r for r in rows if (r["task"], r["seed"], r["arm"]) == ("memory-pressure", 17, "dissent")]
    print(name, json.dumps(row, indent=2))
PY
```

| Record | What to look for |
| --- | --- |
| `crew-protocol.json` | Six tasks, two seeds and five approaches make 60 assignments. This task needs 768 MiB and falls under `memory-fit`. |
| `crew-choices.json` | [Mako](../crew/NAV-01.yaml) proposes GPU. [Patch](../crew/ENG-01.yaml) proposes CPU. The simulated GPU has 512 MiB and the CPU has 1,024 MiB. The `ineligible` entry explains the GPU exclusion. |
| The same choice's `decision` | Both initial positions survive. `ENG-01` holds the relevant scope and selects `cpu`. Look for `scoped_authority` and the `local:cpu` plan. |
| `crew-labels.json` and `crew-outcomes.json` | The label is `cpu`. The packet for `memory-pressure:17:dissent` records a passing placement check. The outcome's `disposition` is `ACCEPTED`. |

[crew_study.py](../src/long_haul/experiments/crew_study.py) compares the deterministic scheduler, each member alone, a coordinator and a pair that records dissent. The [decision engine](../src/long_haul/decisions/engine.py) captures initial positions before reveal. The [read-only evaluator](../src/long_haul/work/evaluator.py) checks the candidate against a [work contract](../src/long_haul/work/contracts.py). A feasible plan still needs to satisfy that contract.

In `report.json`, the pair has seven acceptances, two rejections and three incomplete assignments. Its second scripted call costs 0.05 units per assignment. Its net utility is about 0.533 per assignment, 0.20 above the deterministic baseline and about 0.13 below the better individual chosen per task in hindsight. The denominator includes incomplete work. These numbers exercise the scoring rules. They tell us nothing about a real model's competence.

### 2. Compare harness inputs without calling a model

A harness controls which instructions and tools reach a model. In `report.json`, compare `crew.harness.full` and `crew.harness.focused`. Removing the unrelated tool reduces the canonical request from **660 to 271 bytes** while retaining `inspect`, `choose` and the 32-token output cap. Token count and latency are unknown.

Try the [same shaping code](../src/long_haul/provider/harness.py) on a smaller request. Write these inputs outside `demo` so its manifest still verifies.

```sh
cat > "$work/request.json" <<'JSON'
{
  "messages": [{"role": "user", "content": "Choose a device."}],
  "max_tokens": 32,
  "tools": [
    {"type": "function", "function": {"name": "inspect"}},
    {"type": "function", "function": {"name": "extra"}}
  ]
}
JSON
printf '%s\n' '{"tools_allow":["inspect"]}' > "$work/profile.json"
python -m long_haul testbed shape "$work/request.json" "$work/profile.json"
```

Expect 183 bytes in `full` and 135 in `focused`. Only `inspect` remains and both output caps stay at 32. The command compares serialized inputs. To study what a worker actually did, use [harness trajectories](harness-trajectories.md) and [replay a retained trace](trajectory-replay.md) with an independently recorded result fingerprint and a read budget.

### 3. Test a throughput prediction

`transfer-study.json` specifies three vessels and separates **prefill** (processing the prompt) from **decode** (generating output). The [transfer study](../src/long_haul/experiments/transfer_study.py) rotates each vessel into the target position. The policies see calibration observations from a frozen view. Later evaluation rows stay hidden until scoring.

Read `transfer-choices.json` beside `transfer-outcomes.json` for group `decode` and vessel `lab-a`. Rates below are simulated tokens per second.

| Policy | Selected resource | Prediction | Held-out rate | Regret |
| --- | --- | ---: | ---: | ---: |
| `cold` (fixed baseline) | CPU | None | 25 | 0 |
| `hardware-neighbor` | GPU | 27 | 5 | 20 |
| `target-only` | GPU | 30 | 5 | 20 |
| `source-informed` | GPU | 28.5 | 5 | 20 |

Regret subtracts the chosen rate from the best observed rate in a complete group. Here the neighbor's GPU choice loses 20 tokens per second to the CPU baseline, so `negative_transfer` is true. On `lab-c` the GPU decode probe failed. Regret stays `null` because the best rate is unknown.

Replay just this part with the saved study and benchmark rows.

```sh
python -m long_haul testbed transfer "$work/demo/transfer-study.json" \
  "$work/demo/observations.jsonl" "$work/transfer"
```

Expect `kind` of `transfer` and a new manifest digest. The run is still simulated. For your own measured cohort, follow the [measurement and selection rules](inference-testbed.md#analyze-a-measured-cohort). The report leaves `eligible_for_dispatch` false.

## Where the runtime takes over

The demo stops at evaluation. The runtime separates the identity of a crew member from the resources used for one attempt, then binds evidence to the exact candidate.

```mermaid
flowchart TD
  LhTopology["Discovered vessels, typed resources and links"] --> LhScheduler["Scheduler"]
  LhProfiles["Validated profiles and compatible measurements"] --> LhScheduler
  LhScheduler --> LhProposal["Eligible plans and recorded decision"]
  LhCrew["Crew identities and scopes"] --> LhProposal
  LhProposal --> LhAttempt["Admitted adapter and work session"]
  LhContract["Work contract"] --> LhAttempt
  LhAttempt --> LhCandidate["Candidate and independent evaluation"]
  LhContract --> LhCandidate
  LhCandidate --> LhHistory["Append-only event history"]
  LhHistory --> LhCheckpoint["Rebuildable checkpoint for a fresh session"]
```

- [Registry](../src/long_haul/registry.py) and [discovery](../src/long_haul/discovery/) supply [domain records](../src/long_haul/models.py). A vessel is a host. An embodiment ties a member to a model artifact, runtime and placement. The member's role survives a change of embodiment.
- [Runtime validation](../src/long_haul/runtime.py) identifies the build and profile. The [scheduler](../src/long_haul/scheduler/core.py) checks resource fit and topology. Adding unrelated memory capacities cannot qualify a split plan. Reusing a [benchmark](../src/long_haul/benchmarks/store.py) also requires compatible workload, identity, placement and measured evidence.
- [Adapters](../src/long_haul/adapters/) perform admitted work. The [event store](../src/long_haul/events/store.py) preserves history. [Checkpoints](../src/long_haul/work/checkpoints.py) summarize that history for a fresh session. In the demo, `claim_projection.steps` illustrates a related distinction. Withdrawal of support and refutation changes the [current view](../src/long_haul/experiments/claim_view.py) to `unknown` while the original events remain readable.

## Recover or go deeper

- **Output already exists.** Choose a fresh directory. A missing manifest signals an incomplete run. Keep failed evidence separate.
- **Manifest or artifact differs.** Check the original receipt, checkout revision and file set. Keep notes outside the run directory. Recomputing a pin from altered files loses the comparison.
- **Transfer input rejected.** Check unique row IDs, calibration times, exact runtime and profile identities, and explicit failed probes. Missing values must remain unknown.

For live model use on Windows, start with the [local model provider](local-provider.md) or [local executor](windows-local-executor.md). For portable records, the [Experiment Compiler profiles](https://github.com/pH34r-pH/experiment-compiler/blob/2da288dbc15b73c50ab0f2f87cdb43e2f1cd54b1/docs/repository-agent-profiles.md) describe which Long Haul evidence can be packaged. Task acceptance stays with the evaluator.

See the [executable testbed cases](../tests/test_inference_testbed.py), [runtime architecture](architecture.md) and [repository map](repository-map.md) for implementation details. The [north star](north-star.md) describes design direction.
