# Windows local executor

For dependent tasks with requirement-level evidence, see [Execute a reviewed Specified Development plan](local-specified-development.md).

Open PowerShell at the root of the extracted source ZIP or your Long Haul checkout. Run the CLI with `uv run --locked long-haul`. On the first run, uv sets up the project's `.venv` from `uv.lock` and installs Long Haul in editable mode. Subsequent runs use Python files directly from the folder. Edits to those files take effect on the next invocation.

Use Windows CPython, Git on PATH, a compatible graphics driver, and a local llama.cpp executable and GGUF model. The Anchorage profile uses the Windows x64 CUDA 12.4 build of [llama.cpp b13041](https://github.com/ggml-org/llama.cpp/releases/tag/b13041) with its CUDA DLLs and the two [Qwen4 35B A3B UD-IQ2_XXS shards](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF). The two Pascal profiles use the embedded MTP head and two CUDA devices. The GGUF files occupy about 22 GiB. Keep the shards together on a drive with space for the model and the temporary repository files.

Run the bundled counter task first.

```powershell
uv run --locked long-haul local demo --llama-server 'C:/models/llama-server.exe' --model 'C:/models/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf'
```

`resident-mtp2` is the default profile and selects CUDA devices `0,1`. Use `--devices` to select a specific pair, or `--profile partial-mmap-mtp2` for the measured partial expert placement. `--profile cpu` is available for a small compatible GGUF. The tool records runtime and shard hashes, the executed profile, and the observed result. An answer alone does not qualify accelerator placement.

For your own repository, pin a local Git commit and supply a task file. The example uses a tracked `tests/verify.py` that imports and checks `src/counter.py` through the Python standard library.

```json
{
  "revision": "<full Git commit ID>",
  "contract": {
    "contract_id": "counter-label",
    "mission_id": "cleanup",
    "objective": "Render the singular item label for a count of one.",
    "allowed_paths": ["src/counter.py"],
    "budget": {"wall_seconds": 600, "max_attempts": 2},
    "success_predicates": [
      {
        "predicate_id": "counter-labels",
        "kind": "test",
        "description": "Render the correct labels for zero, one, and multiple items.",
        "command": ["python", "tests/verify.py"]
      }
    ]
  },
  "core": ["src/counter.py"],
  "evidence": [],
  "output_reserve": 2048
}
```

```powershell
uv run --locked long-haul local run --repo 'C:/source/counter' --task 'C:/tasks/counter.json' --llama-server 'C:/models/llama-server.exe' --model 'C:/models/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf'
```

Use strings or `{"path": "file", "start": 1, "end": 25}` objects for source selection. Required source belongs in `core`, optional references in `evidence`, and questions to resolve from those references in `research`. `--mode auto` selects direct input, deterministic passage selection, or one-level RLM. Each call uses the server tokenizer and an 8,192-token window. The independent check must be tracked at the base commit and outside the editable paths.

The executor applies unique exact replacements to the pinned base, verifies the changed paths, and streams the candidate’s regular Git blobs to a temporary tree. Native checks run in an [AppContainer](https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-for-legacy-applications-) with zero capabilities, read-only access to the staged candidate and standard library, private writable scratch space, and Job Object cleanup. Repository size is limited by available disk and the filesystem. A tree containing a submodule, symlink, or Windows name collision requires separate support.

The command prints the output directory, candidate commit, and acceptance evidence. An accepted result includes a detached review worktree. Use `--out` to select a new output directory. A failed check leaves its attempt record and patch there for inspection.

For an existing file with uniform LF or CRLF endings, the executor converts the proposed `before` and `after` spans to that convention before matching. Everything outside the span stays byte-for-byte identical. Whitespace and the final newline still matter. Overlapping matches, changes to line endings alone and bare carriage returns in a replacement are rejected. For files with mixed endings, use a replacement containing no line breaks.

## Let the controller select references

Use `--mode guided` with `local run` when the task names identifiers or reference documents. In this example the controller can follow a quoted value such as `ACTIVE = "RETAIL"` from code to the corresponding rule.

```json
{
  "evidence": ["src/settings.py", "docs/old.md", "docs/counts.md"],
  "superseded_evidence": ["docs/old.md"],
  "research": ["Which count rule in docs/counts.md applies to ACTIVE in src/settings.py?"]
}
```

In every mode, `superseded_evidence` removes all selections for each named supporting path before loading source text. Use exact repository paths from `evidence`. Unknown paths and conflicts with `core` fail validation. The task owner decides which references are obsolete. Active documents can still contain misleading instructions. Filtering affects model inputs only. Checks still run on the entire candidate.

Guided selection ranks ten-line passages by distinct words shared with the task and questions. It follows quoted identifiers on matching lines in required code and references once, within the admitted catalog. In Python references it prioritizes matching function and class declarations. For example, both `render_digest` and “render digest” can locate `def render_digest`. This is a text search. Similar names, comments and strings can mislead it.

A second passage from the same entry must add a new term. A named entry of at most ten lines can be included even without a content match. A filename alone cannot select a long manual. The controller returns up to eight passages, at most two per entry and 16 KiB per passage. A missing match or an oversized packet fails the attempt. An omitted passage does not prove a rule is absent.

Omit `research` for a single edit call. With questions, one preliminary call receives the questions and selected passages. The editor receives the original passages and the unverified answer. Repairs repeat selection and any requested reasoning against the pinned revision. Both `guided` and `inspect` enforce the input and generation budgets described below. Neither runs model-supplied code during retrieval.

## Constrain edits and delegate arithmetic

Two additional opt-in modes for `local run` use the same passage selection as `guided`. Both also accept tasks with only required source. Leave `auto` in place to use the existing automatic policy.

- `--mode structured` constrains the final edit JSON. As in guided mode, `research` enables one preliminary reasoning call. That call has no grammar.
- `--mode compute` uses one constrained calculator decision followed by a constrained edit. The decision replaces the free-form reasoning call. It sees the task, questions, required code and selected passages. An empty expression skips arithmetic. This still costs a decision call.

For example, a reference can specify 12 credits for each complete group of four crates. For 23 crates, a valid decision is `{"expression":"(23 // 4) * 12"}`. The host computes 60 and adds the formula and value to the editor's evidence alongside the original passages. The editor still proposes the edit. A request to implement a function over arbitrary inputs generally needs no fixed result.

The calculator accepts decimal integers, parentheses, unary minus, addition, subtraction, multiplication, floor division, remainder and two-argument `min` and `max`. Numeric literals must occur in the supplied data, except for zero and one. Occurrence cannot tell the controller whether a number is relevant. Labels and the system prompt are excluded from the operand check. The host interprets only these operations, with at most 128 characters, 48 syntax tree nodes and signed 64-bit intermediate results. Invalid expressions fail the attempt. No generated program is executed during calculation.

The decision is limited to 96 generated tokens and at most half the remaining attempt allowance. Actual usage is deducted before the edit. The controller requests a [JSON schema from llama.cpp](https://github.com/ggml-org/llama.cpp/blob/b13041/grammars/README.md#json-schemas--gbnf) separately for each constrained call. When the contract names only existing files, the schema enumerates permitted paths and requires an existing text span. Directory scopes and new files retain the general edit schema. The host independently checks the decoded object, scope, exact matches and candidate. A syntactically valid edit can still be wrong.

Completed attempts record the requested grammar digest and per-call profile fingerprint in `route.json`. Computation records the skip or the proposed expression and result. Treat receipts as task data. The runtime profile remains unqualified. See the [computation and structured generation review](computation-and-structured-edits.md) for research and evaluation design.

## Bind an edit to a source slot

For one known destination, add a `slot` to the task and use `--mode targeted` or leave the default `auto`. The task owner selects the tool by declaring the slot type. Source text and model output cannot select a different tool, path or range. A task without a slot keeps the previous automatic policy. Explicit modes other than `targeted` and `auto` reject a slot.

For example, suppose the tracked file `config.py` contains `VALUE = -1`. The objective asks for a payout for 139 units and the reference states a price of 29 per complete group of 13. Include these fields alongside the revision and contract, with `config.py` allowed for edits.

```json
{
  "core": ["config.py"],
  "evidence": ["pricing.md"],
  "slot": {"kind": "calculate", "path": "config.py", "name": "VALUE"}
}
```

| Intended change | Slot | Model output and host action |
| --- | --- | --- |
| Fixed arithmetic | `calculate` | One expression, for example `(139 // 13) * 29`. The host writes `290` directly. A skipped or invalid calculation fails without an editor call. |
| Integer lookup | `integer` | One object such as `{"value":37}`. The host validates a signed 64-bit integer and writes it without invoking the calculator. |
| Code or text | `lines` | One object with a `replacement` string. The host supplies the existing lines from the pinned file. It removes common indentation from the replacement, restores the indentation of the first selected line and checks Python syntax for `.py` files. |

For a code change, a slot such as `{"kind":"lines","path":"src/counter.py","start":2,"end":3}` replaces exactly those whole lines. Line numbers are one-based and inclusive. Include the complete target file once in `core`. Slots require a unique nonempty original span and uniform newlines. The host retains the line ending after the span, if present. Integer slots support a single plain module-level decimal assignment in a Python file. The host preserves surrounding spaces and a trailing comment.

Research questions accompany a calculation request. For integer and line slots they trigger the same preliminary reasoning call as structured mode. A repair uses the same pinned slot. Completed routes record the slot kind, location and SHA-256 of the matched text. The target and proposed edit still pass through the usual Git and independent acceptance checks. A well-formed expression can still select the wrong numbers. A code replacement can parse successfully and still fail the tests.

## Inspect references on demand

For a pinned `local run` task, try `--mode inspect` with a nonempty `evidence` list. For example, add these fields to the task above if the corresponding files exist at the base commit.

```json
{
  "evidence": ["docs/counts.md", {"path": "src/format.py", "start": 31, "end": 60}],
  "research": ["Which plural rule does the formatter use?"]
}
```

The model sees the task, required source and a numbered catalog. It can spend up to three serial actions finding a literal or reading exact lines. A search such as `{"id":"2","find":"plural"}` returns the first eight case-insensitive matching line numbers. A read such as `{"id":"2","start":1,"end":3}` returns lines 31–33 of the file in this example. Positions are one-based and relative to the admitted selection. The last action must be a read or `{"done":true}` after a read.

Each read allows 40 lines and 16 KiB of UTF-8. Only the selected excerpts accompany the task and required source into the final edit call. Every call must fit the smaller of 4,096 input tokens and the window left after the output reserve. The attempt shares its generation budget across calls. Invalid actions and oversized prompts fail the run. Narrow the catalog or required source if it does not fit.

The controller offers only actions available at the current step. It accepts a listed ID as a string or integer and records the canonical string. Repeating an identical read ends inspection and sends the existing excerpts to the editor. A repair starts a fresh inspection of the same pinned evidence.

For both `guided` and `inspect`, the host loads admitted references in memory and sends only selected excerpts for token counting. Each completed attempt's `route.json` records call costs and excerpt IDs, relative ranges, UTF-8 sizes and SHA-256 digests. Resolve IDs against the ordered `evidence` list in `task.json` after excluding superseded paths. These records establish what the editor saw. Independent checks still determine acceptance.

Both modes are opt-in and leave `auto` routing unchanged. See the [research audit and comparison plan](reasoning-core-audit.md) for scope and limitations.

## Build the tester ZIP

From a maintainer checkout, archive the commit you want testers to run. `git archive` packages committed files, so the ZIP includes the lockfile and omits the virtual environment, models, logs, and untracked files.

```powershell
$commit = git rev-parse --short HEAD
git archive --format=zip --prefix=long-haul/ -o "../long-haul-source-$commit.zip" HEAD
```

Extract it into a fresh directory with `Expand-Archive` and run `uv run --locked long-haul local demo --help` from the extracted `long-haul` folder to verify setup. Use `--repo` to point `local run` at a separate Git checkout containing the task's pinned commit.

## Single-GPU tester setup

From the extracted source folder, choose the Windows x64 archives from the [b13041 release](https://github.com/ggml-org/llama.cpp/releases/tag/b13041) and extract the executable bundle and its matching CUDA DLL bundle into the same directory. Use a driver compatible with the selected runtime. For CUDA 13.5, use an R620 or newer driver branch for the first test. [NVIDIA CUDA driver requirements](https://docs.nvidia.com/cuda/cuda-toolkit-release-notes/index.html#cuda-driver)

| GPU | CUDA build | First placement trial |
| --- | --- | --- |
| RTX 3080 10 GB (Ampere, SM 8.6) | 12.4 | Start at 32 host-backed expert layers, then try 16 if there is headroom |
| RTX 3080 12 GB (Ampere, SM 8.6) | 12.4 | Start at 32, then try 16 and 8 |
| RTX 5060 8 GB (Blackwell, SM 12.0) | 13.5 | Start at 32 and measure free VRAM under load |
| RTX 5060 Ti 16 GB or another compatible 16 GB card | GPU-appropriate bundle | Include `--cpu-moe-layers 0` to test resident experts |

The 12.4 x64 bundle targets SM 8.6 as well as Anchorage's SM 6.1. CUDA 12.8 added native Blackwell targets, and this release's 13.5 bundle includes them. CUDA 13 removed offline compilation for Pascal. [llama.cpp build targets](https://github.com/ggml-org/llama.cpp/blob/b13041/ggml/src/ggml-cuda/CMakeLists.txt), [CUDA 13 architecture support](https://developer.nvidia.com/blog/whats-new-and-important-in-cuda-toolkit-13-0/)

Download both shards of the same Qwen4 revision used on Anchorage to an NVMe volume. Run the following from PowerShell after substituting the directory containing your extracted runtime.

```powershell
uv tool run --from huggingface-hub hf download unsloth/Qwen4-35B-A3B-GGUF `
  --revision 85a51187d937d87d799be9a10fa30732ee31432c `
  --include 'UD-IQ2_XXS/*.gguf' --local-dir 'C:/models/qwen4'
$llama = 'C:/models/llama-b13041/llama-server.exe'
$model = 'C:/models/qwen4/UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf'
uv run --locked long-haul local demo --llama-server $llama --model $model --profile single-cuda --out './qwen4-demo'
```

`single-cuda` selects device `0`. Use `--devices GPU-…` with the CUDA UUID from `nvidia-smi -L` when choosing among multiple cards. The baseline uses an 8,192-token context, Flash Attention, F16 target KV, MTP depth two, and a 1 GiB device cache for host-backed experts. Reads use the Windows file cache through mmap. Actual dispatch and allocation are visible in the server log. The model's CPU-backed n-gram table stays lazily mapped even when all routed experts are on the GPU.

### Qualification runs

1. Run the demo, then repeat a fixed `local run` task using `--profile single-cuda` and the same model and task revision. Give each attempt a distinct `--out` directory. Use at least one short task and one longer specification to expose both decode and prefill costs.
2. Change only `--cpu-moe-layers` first. Fewer host-backed layers put more expert weights in VRAM. 12 GB may be tight with roughly 10.8 GiB of expert and other GPU-side weights measured on Anchorage before KV, compute buffers, and the Windows desktop. Proceed to zero only with confirmed headroom. `--expert-io direct` is a comparison arm for host-backed experts and bypasses the page cache when the runtime can use it.
3. At the best stable placement, compare `--draft-depth 0`, `1`, and `2`. Then compare `--kv-cache q8_0` against `f16` while holding placement and draft depth fixed. Q8 changes the target KV representation and needs the same independent task checks.
4. Keep `result.json` and each attempt's `runtime.json`, `route.json`, and `llama-server.log`. Measure command wall time from launch to grading, record the GPU name, memory size, driver, and storage, and sample VRAM during execution. Compare acceptance first, then prefill, decode, time to accepted work, and lowest free VRAM. Keep cold and warm filesystem runs separate and retain load failures. Treat hardware performance and size guidance as provisional until measured on that host.

### Blackwell smoke test on Colab

Eligible Google AI Pro accounts receive 200 Colab compute units monthly. The account's runtime menu and current capacity determine whether it can attach to G4. Choose **Runtime → Change runtime type → G4 GPU** and verify the actual assignment with the [Colab Qwen4 notebook](colab-blackwell-qwen4.ipynb). [Google AI Pro benefits](https://support.google.com/googleone/answer/14534406?hl=en), [Colab accelerator availability](https://research.google.com/colaboratory/faq.html)

G4 uses the RTX PRO 6000 Blackwell Server Edition with 96 GB VRAM and compute capability 12.0, which matches the RTX 5060's CUDA target. The notebook compares MTP off and MTP depth two using the pinned model, the Ubuntu CUDA 12.8 release, and a fixed public prompt. This exercises the Blackwell CUDA path on Linux. The 8 GB offload path and native Windows workflow still require the local tester runs above. [Colab release notes](https://colab.research.google.com/notebooks/relnotes.ipynb), [NVIDIA CUDA compute capabilities](https://developer.nvidia.com/cuda/gpus)
