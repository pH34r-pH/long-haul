"""The benchmark history is the same bytes and the same records whatever the platform, locale or line-separator characters."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import long_haul
from long_haul.benchmarks import BenchmarkObservation, Workload
from long_haul.benchmarks.store import BenchmarkStore
from long_haul.models import ExecutionMode, InferenceProfile, ModelArtifact

PROFILE = InferenceProfile(id="p", runtime_id="r", strategy="s", artifact=ModelArtifact(foundation="m"), participating_resources=["gpu"])
TEXTS = {
    "ascii": "boom",
    "e_acute": "café",
    "arrow": "a→b",
    "line_separator": "line sep",
    "paragraph_separator": "para sep",
    "next_line": "nel\u0085x",
    "form_feed": "ff\x0cx",
    "vertical_tab": "vt\x0bx",
    "emoji": "boom \U0001f600",
    "carriage_return": "cr\rx",
}


def observation(label: str, text: str) -> BenchmarkObservation:
    return BenchmarkObservation(id=label, profile=PROFILE, plan_mode=ExecutionMode.LOCAL, resources=["gpu"], workload=Workload(name="w"), provenance="measured", error=text)


def test_every_record_round_trips_including_line_and_paragraph_separators(tmp_path: Path) -> None:
    store = BenchmarkStore(tmp_path / "b.jsonl")
    for label, text in TEXTS.items():
        store.append(observation(label, text))
    assert {o.id: o.error for o in store.query()} == TEXTS
    assert len((tmp_path / "b.jsonl").read_bytes().split(b"\n")) == len(TEXTS) + 1, "one record per LF-terminated line"


_WRITER = """
import sys
from long_haul.benchmarks import BenchmarkObservation, Workload
from long_haul.benchmarks.store import BenchmarkStore
from long_haul.models import ExecutionMode, InferenceProfile, ModelArtifact
p = InferenceProfile(id="p", runtime_id="r", strategy="s", artifact=ModelArtifact(foundation="m"), participating_resources=["gpu"])
BenchmarkStore(sys.argv[1]).append(BenchmarkObservation(id="x", profile=p, plan_mode=ExecutionMode.LOCAL, resources=["gpu"],
    workload=Workload(name="w"), provenance="measured", error=bytes.fromhex(sys.argv[2]).decode("utf-8")))
"""


@pytest.mark.parametrize("text", [TEXTS["e_acute"], TEXTS["arrow"], TEXTS["line_separator"], TEXTS["emoji"]])
def test_history_written_under_a_non_utf8_locale_reads_back_identically(tmp_path: Path, text: str) -> None:
    """A writer whose default text encoding is not UTF-8 (cp1252 on Windows, ASCII under LC_ALL=C) must produce the same bytes."""
    src = str(Path(long_haul.__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": src, "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"}
    path = tmp_path / "b.jsonl"
    # argv itself is decoded with the child's locale, so the text travels hex-encoded: only the store's own I/O varies.
    subprocess.run([sys.executable, "-c", _WRITER, str(path), text.encode("utf-8").hex()], env=env, check=True, capture_output=True)
    assert [o.error for o in BenchmarkStore(path).query()] == [text]
    assert text.encode("utf-8") in path.read_bytes() or text in path.read_text(encoding="utf-8")


def test_records_written_with_crlf_by_an_old_windows_build_still_read(tmp_path: Path) -> None:
    path = tmp_path / "b.jsonl"
    lines = [observation(label, text).model_dump_json() for label, text in list(TEXTS.items())[:3]]
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
    assert [o.id for o in BenchmarkStore(path).query()] == ["ascii", "e_acute", "arrow"]


def test_a_bom_and_blank_lines_are_tolerated(tmp_path: Path) -> None:
    path = tmp_path / "b.jsonl"
    path.write_bytes(b"\xef\xbb\xbf" + observation("a", "x").model_dump_json().encode() + b"\n\n  \n" + observation("b", "y").model_dump_json().encode() + b"\n")
    assert [o.id for o in BenchmarkStore(path).query()] == ["a", "b"]


def test_a_corrupt_line_is_quarantined_without_hiding_the_rest(tmp_path: Path) -> None:
    """One torn or future-schema line must degrade only that record, never the whole history."""
    path = tmp_path / "b.jsonl"
    good = observation("good", "x").model_dump_json()
    path.write_bytes((good + "\n" + "{this is not json" + "\n" + good + "\n").encode())
    assert [o.id for o in BenchmarkStore(path).query()] == ["good", "good"]


def test_legacy_locale_encoded_history_is_an_explicit_opt_in(tmp_path: Path) -> None:
    path = tmp_path / "b.jsonl"
    path.write_bytes((observation("legacy", "café").model_dump_json() + "\n").encode("cp1252"))
    with pytest.raises(ValueError, match="legacy_encoding"):
        BenchmarkStore(path).query()
    assert [o.error for o in BenchmarkStore(path, legacy_encoding="cp1252").query()] == ["café"]
