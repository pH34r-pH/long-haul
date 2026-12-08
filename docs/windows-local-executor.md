# Windows local executor

Install the CLI from a checkout containing the local executor with `uv tool install .`. Use an installed Windows CPython, Git on PATH, a compatible graphics driver, and a local llama.cpp executable and GGUF model. The Anchorage profile uses the Windows x64 CUDA 12.4 build of [llama.cpp b13041](https://github.com/ggml-org/llama.cpp/releases/tag/b13041) with its CUDA DLLs and the two [Qwen4 35B A3B UD-IQ2_XXS shards](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF). The two Pascal profiles use the embedded MTP head and two CUDA devices. The GGUF files occupy about 22 GiB. Keep the shards together on a drive with space for the model and the temporary repository files.

Run the bundled counter task first.

```powershell
long-haul local demo --llama-server 'C:/models/llama-server.exe' --model 'C:/models/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf'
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
long-haul local run --repo . --task C:/tasks/counter.json --llama-server 'C:/models/llama-server.exe' --model 'C:/models/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf'
```

Use strings or `{"path": "file", "start": 1, "end": 25}` objects for source selection. Required source belongs in `core`, optional references in `evidence`, and questions to resolve from those references in `research`. `--mode auto` selects direct input, deterministic passage selection, or one-level RLM. Each call uses the server tokenizer and an 8,192-token window. The independent check must be tracked at the base commit and outside the editable paths.

The executor applies unique exact replacements to the pinned base, verifies the changed paths, and streams the candidate’s regular Git blobs to a temporary tree. Native checks run in an [AppContainer](https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-for-legacy-applications-) with zero capabilities, read-only access to the staged candidate and standard library, private writable scratch space, and Job Object cleanup. Repository size is limited by available disk and the filesystem. A tree containing a submodule, symlink, or Windows name collision requires separate support.

The command prints the output directory, candidate commit, and acceptance evidence. An accepted result includes a detached review worktree. Use `--out` to select a new output directory. A failed check leaves its attempt record and patch there for inspection.

## Single-GPU tester setup

Install the tester wheel with `uv tool install --reinstall .\long_haul-0.1.0-py3-none-any.whl`, or install from this checkout. Choose the Windows x64 archives from the [b13041 release](https://github.com/ggml-org/llama.cpp/releases/tag/b13041) and extract the executable bundle and its matching CUDA DLL bundle into the same directory. Use a driver compatible with the selected runtime. For CUDA 13.5, use an R620 or newer driver branch for the first test. [NVIDIA CUDA driver requirements](https://docs.nvidia.com/cuda/cuda-toolkit-release-notes/index.html#cuda-driver)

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
long-haul local demo --llama-server $llama --model $model --profile single-cuda --out './qwen4-demo'
```

`single-cuda` selects device `0`. Use `--devices GPU-…` with the CUDA UUID from `nvidia-smi -L` when choosing among multiple cards. The baseline uses an 8,192-token context, Flash Attention, F16 target KV, MTP depth two, and a 1 GiB device cache for host-backed experts. Reads use the Windows file cache through mmap. Actual dispatch and allocation are visible in the server log. The model's CPU-backed n-gram table stays lazily mapped even when all routed experts are on the GPU.

### Qualification runs

1. Run the demo, then repeat a fixed `local run` task using `--profile single-cuda` and the same model and task revision. Give each attempt a distinct `--out` directory. Use at least one short task and one longer specification to expose both decode and prefill costs.
2. Change only `--cpu-moe-layers` first. Fewer host-backed layers put more expert weights in VRAM. 12 GB may be tight with roughly 10.8 GiB of expert and other GPU-side weights measured on Anchorage before KV, compute buffers, and the Windows desktop. Proceed to zero only with confirmed headroom. `--expert-io direct` is a comparison arm for host-backed experts and bypasses the page cache when the runtime can use it.
3. At the best stable placement, compare `--draft-depth 0`, `1`, and `2`. Then compare `--kv-cache q8_0` against `f16` while holding placement and draft depth fixed. Q8 changes the target KV representation and needs the same independent task checks.
4. Keep `result.json` and each attempt's `runtime.json`, `route.json`, and `llama-server.log`. Measure command wall time from launch to grading, record the GPU name, memory size, driver, and storage, and sample VRAM during execution. Compare acceptance first, then prefill, decode, time to accepted work, and lowest free VRAM. Keep cold and warm filesystem runs separate and retain load failures. Treat hardware performance and size guidance as provisional until measured on that host.
