"""Pilot protocol dry runs. The exact source is available only with full history."""
import json
import subprocess

import pytest
from historical_guard_fixture import BASE_COMMIT, GUARD
from repository_pilot import ROLES, actions, digest, prompt, read_proposals
from repository_pilot_native import collect


def source_bytes():
    result = subprocess.run(["git", "show", BASE_COMMIT + ":" + GUARD], capture_output=True, timeout=10, check=False)
    if result.returncode:
        pytest.skip("requires the historical public commit (full checkout)")
    return result.stdout


def test_precommit_initial_votes_and_restrict_dissent(tmp_path):
    source = source_bytes()
    root = tmp_path / "run"
    answers = iter(b"01231")

    def propose(argv):
        text = argv[argv.index("-p") + 1]
        assert (root / "plan.json").exists()
        assert ("Navigator chose" in text) == (root / "positions.json").exists()
        return bytes([next(answers)]), b"prompt eval time = 22ms / 98 tokens"

    pin = collect(root, source, {"synthetic": True}, propose)
    data = json.loads((root / "returns.json").read_bytes())
    record = read_proposals(source, data, pin)
    assert record.resolution == "experiment" and len(record.final_positions) == 2
    assert [p.participant for p in record.initial_positions] == list(ROLES[2:4])
    with pytest.raises(FileExistsError):
        collect(root, source, {}, propose)
    with pytest.raises(ValueError):
        prompt(source, "engineer", (0, 1))
    with pytest.raises(ValueError):
        actions(source, True)
    with pytest.raises(ValueError):
        actions(source + b" ", 1)
    data["calls"][2]["choice"] = 1
    with pytest.raises(ValueError):
        read_proposals(source, data, pin)
    with pytest.raises(ValueError):
        read_proposals(source, data, digest(data))


def test_malformed_choice_retains_failed_slot(tmp_path):
    root = tmp_path / "run"
    with pytest.raises(ValueError):
        collect(root, source_bytes(), {}, lambda _: (b"abstain", b""))
    assert (root / "single.requested.json").exists()
    assert (root / "single.failed.json").exists()
    assert not (root / "returns.json").exists()
    assert not (root / "reliability.requested.json").exists()
