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
