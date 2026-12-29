# Local model provider for T3 Code

`long-haul provider` offers the models on a Windows workstation to the T3 Code on that machine as
one provider. T3 lists every configured model under it, so a user picks the model per thread the
same way as for a cloud provider. The [Pi coding agent](https://github.com/earendil-works/pi) runs
the conversation and sends each request to a loopback gateway, which starts the server for the
selected model when it is first needed.

## Lifecycle

Install once. After that, one command turns the provider on and one turns it off. Turning it off
stops everything it runs and hides it in T3, but keeps the installation, so `on` brings it straight
back. Only `uninstall` removes it.

```mermaid
stateDiagram-v2
    [*] --> Off: install
    Off --> On: on
    On --> Off: off
    Off --> Off: install (update)
    Off --> [*]: uninstall
    On --> [*]: uninstall (turns off first)
    state On {
        [*] --> Idle
        Idle --> Starting: request admitted
        Starting --> Loaded: ready and still admitted
        Starting --> Stopping: cancelled or failed after spawn
        Loaded --> Loaded: request for the same model
        Loaded --> Stopping: switch, idle timeout, policy deferral or unload
        Stopping --> Idle: process exit confirmed
        Stopping --> StopUnconfirmed: cleanup failed
        StopUnconfirmed --> Stopping: retry unload
    }
```

| Command | What it does | What stays |
| --- | --- | --- |
| `long-haul provider install --config <file>` | Writes the configuration, a private gateway environment and the generated Pi agent folder under one root, registers a disabled per-user logon task, and adds the provider to T3 hidden. Re-running it updates a provider that is off. | Nothing runs yet |
| `long-haul provider on` | Enables and starts the task, waits for the gateway, and shows the provider in T3 | No model loads until a request needs one |
| `long-haul provider off` | Stops the gateway and its model server, disables the task, and hides the provider in T3 | The whole installation |
| `long-haul provider status [--json]` | Reports on/off, the T3 entry, the admission decision, the loaded model and the model list | — |
| `long-haul provider unload` | Cancels startup, stops a loaded model or retries an unconfirmed stop | The provider stays on |
| `long-haul provider uninstall` | Turns the provider off, deletes the task and the T3 entry, and deletes the root | Model files, which are referenced by path |

The task runs as the current user with least privilege, so no command needs an elevated shell. The
root defaults to `%LOCALAPPDATA%\LongHaul\provider`; `--root` selects another folder for every
command. `--t3-settings` selects a T3 settings file other than `~/.t3/userdata/settings.json`.

When `~/.local/bin` is on `PATH`, install also writes `long-haul-provider.cmd` there. It runs the
provider's private copy of Long Haul, so `long-haul-provider on`, `long-haul-provider off` and
`long-haul-provider status` work from any shell. Install prints the full path to use instead when
that folder is not on `PATH`. Uninstall removes the shim with everything else.

## Configuration

One JSON file names the models. Each has a T3 label, a serving context and the server the gateway
starts for it. Relative file paths are resolved from the configuration file's folder. The first
release is pinned to these three backend kinds:

| `backend.kind` / `profile` | Server | Use |
| --- | --- | --- |
| `llama-server` with `resident-mtp2`, `partial-mmap-mtp2`, `single-cuda` or `cpu` | llama.cpp with the measured flags of the [Windows executor](windows-local-executor.md), including MTP drafting and host-backed expert placement, at the configured context | Qwen4 35B A3B GGUF |
| `llama-server` with `kolibri` | CPU mmap with repacking disabled and batch size 64 | Kolibri 1 IQ1_S |
| `llama-server` with `ministral` | One GPU with Q8 KV cache, no MTP or host expert offload | Mistral Ministral 3 8B Instruct 2512 Q4_K_M |
| `llama-server` with `generic` | llama.cpp with every layer on the selected device and a quantized KV cache | A dense GGUF that fits one GPU |
| `command` | Any OpenAI-compatible server started from a command line, such as a LookAtMyQuant server | Models that need their own runtime |

```json
{
  "port": 8812,
  "default_model": "qwen4-35b-a3b",
  "idle_seconds": 900,
  "admission": {"command": ["pwsh", "-NoProfile", "-File", "C:/ops/Invoke-AnchoragePolicy.ps1", "admit", "local_inference"]},
  "pi": {"binary": "C:/Users/me/.long-haul/pi/node_modules/.bin/pi.cmd"},
  "models": [
    {"id": "qwen4-35b-a3b", "label": "Qwen4 35B A3B (GGUF, MTP)", "context": 32768, "max_output": 4096,
     "backend": {"kind": "llama-server", "server": "C:/models/llama-b13041/llama-server.exe",
                 "model": "C:/models/qwen4/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
                 "profile": "resident-mtp2", "devices": "0,1"}},
    {"id": "qwen4-35b-a3b-lamq", "label": "Qwen4 35B A3B (LookAtMyQuant)", "context": 8192, "max_output": 2048,
     "backend": {"kind": "command", "health_path": "/health", "api_key_environment": "LAMQ_API_KEY",
                 "command": ["C:/lamq/.venv-pascal/Scripts/python.exe", "-I", "-X", "utf8", "-u",
                             "C:/lamq/serve_anchorage.py", "C:/lamq/snapshot", "--port", "{port}", "--context", "{context}"],
                 "environment": {"CUDA_VISIBLE_DEVICES": "GPU-<uuid>"}}},
    {"id": "kolibri-1", "label": "Kolibri 1 (CPU)", "context": 8192, "max_output": 2048,
     "backend": {"kind": "llama-server", "server": "C:/models/kolibri/llama-server.exe",
                 "model": "C:/models/Kolibri-1-IQ1_S.gguf", "profile": "kolibri"}},
    {"id": "ministral-3-8b", "label": "Mistral Ministral 3 8B Instruct", "context": 16384, "max_output": 4096,
     "backend": {"kind": "llama-server", "server": "C:/models/cuda/llama-server.exe",
                 "model": "C:/models/mistralai_Ministral-3-8B-Instruct-2512-Q4_K_M.gguf",
                 "profile": "ministral", "devices": "1"}},
    {"id": "qwen3.5-9b", "label": "Qwen3.5 9B", "context": 49152, "max_output": 8192,
     "backend": {"kind": "llama-server", "server": "C:/models/llama-b10443/llama-server.exe",
                 "model": "C:/models/Qwen3.5-9B-Q4_K_M.gguf", "profile": "generic", "devices": "1"}}
  ]
}
```

The `kolibri` and `ministral` profiles reuse the local worker launch flags for direct Pi chat.
Use a compatible llama-server build for each GGUF. Omit manual cache, draft, placement and
extra argument overrides. Only Ministral takes a CUDA device. Both disable hidden reasoning.
The provider loads the configured file without claiming worker qualification. Selecting a model
in T3 starts an ordinary conversation. Use `local submit` for the supervised project workflow
with pinned artifact and runtime checks.

A model entry with `variant_of` names another entry and differs from it only in `label` and
`harness`; it takes that entry's backend, context and other serving settings. T3 lists it as its
own model, and the gateway answers it with the base model's server, so moving between the two never
restarts the server. Requests for a variant are logged under the variant's id with `served_by` set
to the base model. This makes it cheap to compare harness profiles on one loaded model, such as
T3's full catalog against a narrowed one:

```json
{"id": "qwen4-35b-a3b-full", "label": "Qwen4 35B A3B (full T3 tools)", "variant_of": "qwen4-35b-a3b"}
```

`command` and `environment` accept `{port}` and `{context}`; an environment value may also use
`{api_key}`. The key never appears on a command line: the gateway hands it to a llama.cpp server as
`--api-key-file` and to a command backend through `api_key_environment`.

A llama.cpp server runs with a minimal environment, so its CUDA build finds `cudart` and cuBLAS only
next to `llama-server.exe` or in a folder listed in `backend.library_path`, such as a CUDA toolkit's
`bin`. A CUDA build that finds neither loads no CUDA backend and runs on the CPU without an error.
To prevent that, install and every server start run `llama-server --list-devices` in the server's
environment and refuse a profile that sees fewer CUDA devices than it needs: two for
`resident-mtp2` and `partial-mmap-mtp2`, one for `single-cuda` and `generic`.

### Optional startup checks

By default, a successful health response makes the server available for the final admission
check. Both backend kinds also accept a `readiness` object. Configure only fields the server
exposes. For example, a server returning model identities at `/v1/models` can use this setting
inside its backend object.

```json
{"readiness": {"path": "/v1/models", "expected": {"data.0.id": "my-model"}}}
```

The gateway reads one authenticated JSON response from the same loopback port after health
succeeds. The default path is `/props`. The response must fit in 1 MiB and the request has up to
five seconds within the startup budget. Dotted field paths select nested keys or array indices.

- `context_field`, such as `default_generation_settings.n_ctx`, must hold the configured integer
  context size.
- `expected` maps fields to exact strings, integers, booleans or ordered lists of strings. This
  can check a reported artifact identifier or device list.
- `sha256` maps string fields such as `chat_template` to the expected lowercase SHA-256 digest of
  their UTF-8 bytes.

Configure at least one check and use each path once. Missing fields, mismatches or unreadable
metadata fail the start before forwarding a request. Status and readiness logs list checked
field names without their values. These comparisons detect configuration drift. They provide
no executable attestation, hardware measurements or qualification evidence.

## Request path

```mermaid
flowchart LR
    T3["T3 thread with a selected model"] --> Pi["Pi with the generated agent folder"]
    Pi -->|"OpenAI request naming the model"| Gateway["Loopback gateway with its own key"]
    Gateway --> Admit{"Admission policy"}
    Admit -->|deferred| Deferred["HTTP 503 with the policy's reason"]
    Admit -->|admitted| Slot{"Workstation model slot"}
    Slot -->|held by a native run| Busy["HTTP 503 slot_busy"]
    Slot -->|free| Server["Server for that model, started or switched"]
    Server --> Stream["Streamed reply to Pi"]
    Gateway --> Log["Request sizes, usage and timings"]
```

- **One model at a time.** A request for another model waits for in-flight requests, then stops the
  current server and starts the requested one. The gateway holds the same workstation lock as
  `long-haul local`, so a T3 thread and a native task run never load models onto the GPUs together.
- **Admission.** An optional command decides whether local inference may run. It admits work by
  exiting 0 and printing a JSON object with `"admitted": true`. Exit code 3 or `false` is its
  answer that work must wait. An error, a timeout (`timeout_seconds`, default 45) or missing JSON
  means it did not answer. A model starts only on a clear yes. An answer is cached for
  `recheck_seconds` (default 60) on a monotonic clock. Both warm requests and five-second
  housekeeping check freshness during continuous use. A single caller refreshes the policy
  outside the request lock. A waiting model switch keeps its place ahead of later arrivals.
  Once a denial arrives, the gateway refuses new work immediately with HTTP 503. The last
  active request triggers unloading. During an unanswered check the gateway also refuses new
  work, retaining the server for recovery for up to `unanswered_grace_seconds` (default 300)
  from the first missing answer. Retries use the smaller of 10 seconds and `recheck_seconds`.
  Active requests can finish even if the grace period ends.
- **Timing.** Request telemetry records queue wait (`queue_s`), acquisition including queue,
  admission and startup (`acquire_s`), and generation plus relay (`backend_s`). Lifecycle
  records report the time from the drain decision to the last release (`drain_s`). An external
  policy change can take a cache interval plus the hook timeout to become visible on the request
  path. Housekeeping alone adds up to one polling interval.
- **Unloading.** A model unloads after `idle_seconds` without requests. Each start receives
  a new `generation` number within the gateway process. An unload during startup marks that
  generation as `cancelling`. A late ready response cannot put it back into service.
  A replacement waits until the previous process has exited. If the gateway cannot confirm
  exit, it retains the process handle and workstation slot, reports `stop_unconfirmed` in
  `long-haul provider status --json` and rejects new starts with HTTP 503. Retry
  `long-haul provider unload` to finish cleanup. Windows job ownership also ends assigned
  model servers when the gateway exits.

## Sizing in T3

Pi compacts a conversation when it exceeds the model's `contextWindow` minus a reserve. Pi's defaults
(16,384 reserved and 20,000 recent tokens kept) cannot work in an 8K or 32K window, so the generated
`settings.json` scales both per model. `pi.tools` in the configuration becomes Pi's `--tools`
allowlist.

The gateway records every request's message, tool and character counts and the tool names in
`logs/requests.jsonl`. On one Windows host with Qwen4 35B A3B, the opening request of a T3 thread
measured as follows:

| Client | Tools | Tool schema characters | System prompt characters | Prompt tokens |
| --- | ---: | ---: | ---: | ---: |
| T3 thread on the provider | 82: Pi's 4, `tool_search` and 77 T3 tools | 60,290 | 8,885 | 19,195 |
| Pi run directly with the same agent folder | 4: `read`, `bash`, `edit`, `write` | 2,956 | 3,463 | 1,657 |

Later turns reused the cached prefix: the next request evaluated 17 new tokens against 19,300
cached ones. The opening request is therefore the cost to plan for. It took 102 seconds there, 98 of
them prefill. A model whose serving context is smaller than that request cannot answer in T3 until
what it receives is narrowed, which is what a model's harness profile does.

## Per-model harness

T3 hands Pi one tool catalog and one system prompt whatever model a thread uses, and most of both
describe T3's own tools: subagents, threads, previews, secrets and schedules. A local model pays for
all of it in prefill on every new thread, and a smaller model picks tools less reliably when it is
offered many overlapping, single-purpose ones. The gateway knows which model a request names, so
each model's optional `harness` profile decides what of the request that model receives:

| Field | Effect |
| --- | --- |
| `tools_allow` | Tool-name globs in priority order; a tool matching none is removed. Omit it to keep every tool. |
| `tools_deny` | Globs removed even when allowed. |
| `tool_description_chars` | Trims tool and parameter descriptions, at a sentence end when possible. |
| `tool_budget_chars` | Caps the serialized size of the kept tools; lower priorities drop first. |
| `system_drop_blocks` | Names of `<name>…</name>` sections removed from the system prompt. |
| `system_drop_lines` | Whole system prompt lines removed wherever they appear. |

A tool the gateway removes also leaves the `- name: …` list in the system prompt's `<tools>`
section, so the prompt never names a tool the model cannot call, and a forced `tool_choice` naming a
removed tool is dropped. User, assistant and tool messages are never changed.

Pi sizes `max_tokens` from the prompt it built: it subtracts its estimate of that prompt from the
model's context and falls back to one token when the estimate overflows. T3's full catalog
overflows an 8,192-token window, so before this correction the LookAtMyQuant model received
`max_tokens: 1` on the first turn of every thread although its shaped prompt was 3,105 tokens. When
a profile removes content, the gateway therefore estimates the forwarded prompt at three
characters per token, which over-counts English and code, and raises a smaller `max_tokens` or
`max_completion_tokens` to the room left, up to the model's `max_output`. It never lowers what the
client asked for. Later turns need no correction, because Pi then counts from the usage the server
reported. Kept tools stay in the
client's order and every rule is a pure function of the request, so a thread's prompt prefix stays
identical from request to request and the server's prompt cache keeps working. Each shaped
request's `harness` entry in `logs/requests.jsonl` records the tool and system prompt sizes before
and after, and the names of the removed tools and sections.

The Anchorage profiles follow from each model's limits:

```json
"harness": {
  "tools_allow": ["read", "edit", "write", "bash"],
  "system_drop_blocks": ["t3_code_orchestration", "docs"],
  "system_drop_lines": ["Additional tools may be available."]
}
```

- Every model keeps only Pi's four general tools. `tool_search` goes too, because the gateway would
  remove any tool it loaded, and Pi's note that more tools may load goes with it.
- `t3_code_orchestration` is T3's guidance for its own tools, none of which these models receive.
  `docs` points at Pi's documentation for questions about Pi itself, which a T3 user does not ask
  through a local model.
- The LookAtMyQuant model also drops `skills`: in an 8,192-token window, one skill file (the Android
  skill installed on Anchorage is 33 KB) would not fit.

On one dual-GTX-1070 Windows host, a T3 child thread asked each model to write one file, and the
file was checked afterwards. The opening request of each thread measured as follows. System
prompt sizes here are characters of text; the request log's `chars.system` counts the same prompt
JSON-encoded (8,885).

| Model | Harness | Tools | Tool schema characters | System prompt characters | Prompt tokens | Prefill | Task |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| Qwen4 35B A3B GGUF | none | 82 | 60,290 | 8,760 | 19,195 | 98.3 s warm | written |
| Qwen4 35B A3B GGUF | tools only | 5 | 3,459 | 8,760 | 3,234 | 50.9 s cold | written |
| Qwen4 35B A3B GGUF | tools and system | 4 | 2,956 | 2,112 | 1,486 | 23.4 s cold | written |
| Qwen3.5 9B | tools only | 4 | 2,956 | 8,760 | 3,208 | 19.1 s cold | written |
| Qwen3.5 9B | tools and system | 4 | 2,956 | 2,112 | 1,588 | 15.2 s cold | written |
| Qwen4 LookAtMyQuant | tools only | 4 | 2,956 | 8,760 | 3,105 | not reported | failed: `max_tokens: 1` |
| Qwen4 LookAtMyQuant | tools, system and output cap | 4 | 2,956 | 1,056 | 1,255 | not reported | written |

A cold row is the first request after the server started, which also pays a one-time warmup: on
the same servers a request of under 40 tokens took 18 s cold on Qwen4 and 13 s cold on Qwen3.5 9B,
and under a second warm. Later turns of the llama.cpp threads reused the cached prefix and
evaluated only the new messages. The LookAtMyQuant server reports no timings and keeps no prefix
cache, so each of its turns evaluated the whole prompt again. With the full profile its three
turns took 243 s (after a 39 s start), 167 s and 79 s, generating 89, 55 and 2 tokens. Before the
output correction, its first turn returned one token and Pi then started compacting the thread.

### Multi-step eval in T3

The opening request shows the cost; a multi-step eval shows whether narrowing costs quality. Six
coding tasks ran as T3 child threads on the same host, one thread per run, each from a fresh copy
of its task folder:

- fixing two bugs without touching the tests;
- implementing a function from a written spec;
- renaming a function across a package;
- changing one setting among decoys;
- counting log entries where INFO lines mention "ERROR" as a trap;
- fixing and extending a small command-line tool.

Each run was checked afterwards against hidden tests or a checker script, never against the
model's own report. Variants of Qwen4 35B A3B shared one server through `variant_of` and
alternated per task, so neither variant always started with a cached prefix.

| Comparison | Variant | Passed | Total time | Median per task | Prompt tokens evaluated | Largest context |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Full catalog vs narrowed, 6 tasks × 2 | narrowed (4 tools, trimmed prompt) | 10/12 | 416 s | 33 s | 33,371 | 14,965 |
| | full T3 request (82 tools) | 10/12 | 875 s | 86 s | 159,592 | 32,344 |
| Search tools, 6 tasks × 1 | narrowed | 5/6 | 315 s | 38 s | 25,932 | 15,035 |
| | narrowed plus Pi's `grep`, `find`, `ls` | 4/6 | — | 45 s | 31,204 | 25,352 |

Both variants of the first comparison solved the same number of tasks, but the narrowed one
took less than half the time and evaluated a fifth of the prompt tokens. The full request lost one
task outright: after its 19,195-token opening, reading the 13K-token log exceeded the 32,768-token
window, and Pi could not compact enough to continue. The narrowed variant read the same log in its
own run and passed. Adding Pi's bounded search tools cost 640 tokens per opening request and did
not help: one of its failures counted every line containing "ERROR" with `grep`. The remaining
failures were the model's own and occurred in every variant, such as printing `6.0` where the task
asked for `6`. One search-variant run included an 87-second reload caused by a single slow
admission check, which is why its total time is omitted; the gateway now keeps a loaded model
through such a check.

To see what a model receives, create an empty `state/capture-prompts` file under the root. The
gateway then writes each distinct system prompt and tool catalog once to `logs/captures/`, as
received and as forwarded. It never writes user, assistant or tool messages. Delete the file to stop.

## Files

| Path under the root | Contents |
| --- | --- |
| `config.json`, `manifest.json` | Normalized configuration; what install created, including the original T3 settings backup |
| `venv/` | Private Python environment for the gateway (omitted with `--runtime current`) |
| `pi/` | Pi, when install placed it there rather than using `--pi` or `pi.binary` |
| `pi-agent/` | Generated `models.json`, `settings.json` and schema extension; Pi keeps its sessions here |
| `state/` | Gateway and current model-server keys, gateway process record |
| `logs/` | `gateway.log`, `backend-<model>.log` per model, `requests.jsonl`; `captures/` while `state/capture-prompts` exists |
| `backups/` | T3 settings before the first install; retired legacy provider, when replaced |
| `~/.local/bin/long-haul-provider.cmd` | The command shim, the only file install writes outside the root |

T3 owns its settings file. Each change is a short read, modify and atomic write of the provider's
own `providerInstances` entry, read back to confirm it was kept. The file as it was before the first
install is copied once and never overwritten.

`install --replace-legacy` retires the earlier `long_haul.bridge.t3_provider` setup: it saves and
deletes the `Long Haul Fleet model` task, stops the llama.cpp server that task supervised and
removes the `long_haul_fleet` T3 entry. `uninstall --restore-legacy` puts the task and entry back.

## Current limits

- Windows only, because the task, the job object and the model slot use Windows facilities.
- The configured contexts are serving targets. The VRAM fit of each model at that context on the
  host's GPUs has to be measured before treating a profile as qualified.
- The native `long-haul local` executor and the benchmark harnesses still start their own servers;
  they share the model slot with the gateway but not its request path. T3-form benchmarks should
  drive Pi against an installed provider so that the measured path is the one users run.
