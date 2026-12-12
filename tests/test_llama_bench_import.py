import json
from datetime import UTC, datetime

import pytest

from long_haul.llama_bench_import import import_profile
from long_haul.models import InferenceProfile
from long_haul.runtime import RuntimeIdentity


def test_import_native_llama_bench_updates_matrix_report_and_store(tmp_path):
    manifest = tmp_path / "matrix.yaml"
    manifest.write_text(
        """
artifact:
  foundation: fixture/model
  quantization: Q4_K_M
profiles:
  - id: anc-g0
    strategy: gpu_offload
    resources: [ANC-G0]
    explore_unknown: true
    options:
      gpu_layers: 999
      cuda_visible_devices: "0"
workloads:
  - name: smoke
    prompt: hello
""".lstrip()
    )
    raw = tmp_path / "raw.json"
    raw.write_text(
        json.dumps(
            [
                {
                    "build_commit": "abcdef1234",
                    "build_number": 11146,
                    "backends": "CUDA",
                    "model_filename": "fixture.gguf",
                    "n_gpu_layers": -1,
                    "split_mode": "layer",
                    "main_gpu": 0,
                    "tensor_split": "0.00",
                    "n_prompt": 512,
                    "n_gen": 0,
                    "n_depth": 0,
                    "avg_ts": 321.5,
                    "stddev_ts": 4.2,
                },
                {
                    "build_commit": "abcdef1234",
                    "build_number": 11146,
                    "backends": "CUDA",
                    "model_filename": "fixture.gguf",
                    "n_gpu_layers": -1,
                    "split_mode": "layer",
                    "main_gpu": 0,
                    "tensor_split": "0.00",
                    "n_prompt": 0,
                    "n_gen": 128,
                    "n_depth": 0,
                    "avg_ts": 22.5,
                    "stddev_ts": 0.5,
                },
            ]
        )
    )

    record = import_profile(manifest, "anc-g0", raw, tmp_path / "out")

    assert record["measured_validation"]["state"] == "SUPPORTED"
    assert record["measured_validation"]["depth"] == "BENCHMARK"
    lines = (tmp_path / "out" / "benchmarks.jsonl").read_text().splitlines()
    assert len(lines) == 2
    observations = [json.loads(line) for line in lines]
    assert observations[0]["workload"]["name"] == "pp512"
    assert observations[0]["prefill_tps"] == 321.5
    assert observations[1]["workload"]["name"] == "tg128"
    assert observations[1]["decode_tps"] == 22.5
    report = json.loads((tmp_path / "out" / "matrix-report.json").read_text())
    assert report["profiles"][0]["profile"]["id"] == "anc-g0"
    assert report["profiles"][0]["measured_validation"]["runtime"]["build_id"] == "abcdef1234"



def test_import_retains_exact_runtime_identity_and_measurement_time(tmp_path):
    test_import_native_llama_bench_updates_matrix_report_and_store(tmp_path)
    manifest = tmp_path / "matrix.yaml"
    raw = tmp_path / "raw.json"
    identity = RuntimeIdentity(runtime_id="llama.cpp", version="b11146", build_id="source:binary:sm61", capabilities={"binary_sha256": "a" * 64})
    measured_at = datetime(2026, 9, 30, tzinfo=UTC)
    bound = import_profile(manifest, "anc-g0", raw, tmp_path / "bound", runtime_identity=identity, measured_at=measured_at)
    rows = [json.loads(line) for line in (tmp_path / "bound" / "benchmarks.jsonl").read_text().splitlines()]
    assert rows[0]["runtime"] == identity.model_dump(mode="json")
    assert datetime.fromisoformat(rows[0]["timestamp"]) == measured_at
    assert bound["measured_validation"]["runtime"] == identity.model_dump(mode="json")
    assert bound["measured_validation"]["profile_fingerprint"] == InferenceProfile.model_validate(bound["profile"]).fingerprint
    assert datetime.fromisoformat(bound["measured_validation"]["timestamp"]) == measured_at


def test_native_rows_preserve_unknowns_and_combined_throughput(tmp_path):
    test_import_native_llama_bench_updates_matrix_report_and_store(tmp_path)
    raw = tmp_path / "raw.json"
    rows = json.loads(raw.read_text())
    rows[0].pop("stddev_ts")
    rows[1]["stddev_ts"] = 0
    rows.append({**rows[0], "n_prompt": 32, "n_gen": 16, "avg_ts": 42.0, "stddev_ts": None})
    raw.write_text(json.dumps(rows))
    import_profile(tmp_path / "matrix.yaml", "anc-g0", raw, tmp_path / "mixed")
    observations = [json.loads(line) for line in (tmp_path / "mixed" / "benchmarks.jsonl").read_text().splitlines()]
    assert all(row["schema_version"] == 2 and row["workload"]["cold"] is None for row in observations)
    assert observations[0]["utilization"] == {}
    assert observations[1]["utilization"]["llama_bench_stddev_tps"] == 0
    mixed = observations[2]
    assert mixed["combined_tps"] == 42.0
    assert mixed["prefill_tps"] is None and mixed["decode_tps"] is None
    assert mixed["utilization"] == {}


@pytest.mark.parametrize(
    ("field", "value"),
    [("n_prompt", None), ("n_prompt", -1), ("n_prompt", True), ("n_prompt", 1.5),
     ("n_gen", None), ("n_gen", "128"), ("n_gen", False), ("n_depth", -1),
     ("n_depth", 1.5), ("n_depth", True), ("stddev_ts", -1),
     ("stddev_ts", float("inf")), ("stddev_ts", float("nan")),
     ("n_prompt", "missing"), ("n_gen", "missing"), ("both", 0)],
)
def test_invalid_later_native_row_does_not_append(tmp_path, field, value):
    test_import_native_llama_bench_updates_matrix_report_and_store(tmp_path)
    raw = tmp_path / "raw.json"
    rows = json.loads(raw.read_text())
    if value == "missing":
        del rows[1][field]
    elif field == "both":
        rows[1]["n_prompt"] = rows[1]["n_gen"] = 0
    else:
        rows[1][field] = value
    raw.write_text(json.dumps(rows))
    output = tmp_path / "out"
    before_store = (output / "benchmarks.jsonl").read_bytes()
    before_report = (output / "matrix-report.json").read_bytes()
    with pytest.raises(ValueError):
        import_profile(tmp_path / "matrix.yaml", "anc-g0", raw, output)
    assert (output / "benchmarks.jsonl").read_bytes() == before_store
    assert (output / "matrix-report.json").read_bytes() == before_report
