"""Compare read-only synthetic log scans, including subprocess startup."""
import json
import os
import statistics
import tempfile
import time
from pathlib import Path

from long_haul.events import EventStore, integrity, rust_scanner


def run(path: Path, size: int) -> None:
    prev = integrity.genesis_hash("example")
    with path.open("wb") as stream:
        for i in range(1, size + 1):
            rec = {"id": f"e{i}", "seq": i, "log_id": "example", "event_type": "observation",
                       "timestamp": "2026-12-29T12:00:00Z", "payload": {"label": "x" * 80},
                       "prev_hash": prev}
            prev = rec["event_hash"] = integrity.compute_event_hash(rec)
            stream.write((json.dumps(rec) + "\n").encode())
    timings: dict[str, list[float]] = {}
    for trial in range(6):
        for mode in (("rust", "python") if trial % 2 else ("python", "rust")):
            os.environ[rust_scanner.BACKEND_ENV] = mode
            for typed in (False, True):
                start = time.perf_counter()
                if typed:
                    result = EventStore(path).read_replay()
                    assert len(result.events) == size
                    head = result.checkpoint
                elif mode == "rust":
                    head = rust_scanner.scan_log_rust(path, include_records=False).checkpoint
                else:
                    parsed = [(n, off, json.loads(text))
                              for n, off, _, text, _, _ in integrity.iter_jsonl_spans(path)]
                    _, head = integrity.verify_chain_records(path, parsed)
                    del parsed
                elapsed = 1000 * (time.perf_counter() - start)
                assert head and head.head_hash == prev and head.seq == size
                if trial:
                    label = mode + ("-typed" if typed else "-verify")
                    timings.setdefault(label, []).append(elapsed)
    print(size, path.stat().st_size, {k: round(statistics.median(v), 2) for k, v in timings.items()})


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        for count in (100, 3000, 10000):
            run(Path(folder) / "events.jsonl", count)
