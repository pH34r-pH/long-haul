"""Bounded waits, durable results and a real independent Windows worker."""

import argparse
import json
import os
from pathlib import Path

import pytest

from long_haul import local_cli, local_job
from long_haul.work.local_handoff import digest


def test_status_timeout_and_orphan(tmp_path, monkeypatch):
    local_job._publish(tmp_path / "job.json", {"pid": 1, "created": 2, "job_id": "id"})
    monkeypatch.setattr(local_job, "_wait_for_pid", lambda *args: False)
    code, result = local_job.wait(tmp_path, 0)
    assert (code, result["state"]) == (3, "RUNNING")
    monkeypatch.setattr(local_job, "_wait_for_pid", lambda *args: True)
    assert local_job.wait(tmp_path, None)[1]["state"] == "INTERRUPTED"
    with pytest.raises(ValueError):
        local_job.wait(tmp_path, -1)


@pytest.mark.parametrize("state,code", [("ACCEPTED", 0), ("ESCALATED", 1)])
def test_receipt_replay_and_identity(tmp_path, state, code):
    local_job._publish(tmp_path / "job.json", {"job_id": "job"})
    result = {"disposition": "ACCEPTED" if code == 0 else "REJECTED", "gaps": [], "pending": []}
    if code:
        result["escalation"] = {"task": "T001"}
    (tmp_path / "run").mkdir()
    local_job._publish(tmp_path / "run/plan-result.json", result)
    marker = tmp_path / "finished.json"
    local_job._publish(marker, {"job_id": "other", "exit_code": code})
    with pytest.raises(ValueError, match="another job"):
        local_job.wait(tmp_path, 0)
    local_job._publish(marker, {"job_id": "job", "exit_code": code, "result_sha256": digest(result)})
    first = local_job.wait(tmp_path, None)
    assert first[0] == code and first[1]["state"] == state
    assert first == local_job.wait(tmp_path, 0)
    local_job._publish(tmp_path / "run/plan-result.json", {"disposition": "ACCEPTED"})
    with pytest.raises(ValueError, match="changed"):
        local_job.wait(tmp_path, 0)


@pytest.mark.skipif(os.name != "nt", reason="Needs Windows worker launch")
def test_submit_freezes_admission_and_reports_worker_error(tmp_path, capsys):
    parser = argparse.ArgumentParser()
    local_cli.add_commands(parser.add_subparsers(dest="command"))
    bad = tmp_path / "bad admission.json"
    bad.write_text("{}")
    out = tmp_path / "new job"
    args = parser.parse_args(
        [
            "local",
            "submit",
            "--admission",
            str(bad),
            "--repo",
            str(tmp_path),
            "--kit",
            str(tmp_path),
            "--llama-server",
            "server",
            "--model",
            "model",
            "--out",
            str(out),
        ]
    )
    assert args.audience == "agent" and local_cli.run(args) == 0
    job = json.loads(capsys.readouterr().out)
    assert job["state"] == "SUBMITTED" and Path(job["output"]) == out
    bad.write_text("changed")
    assert (out / "admission.json").read_text() == "{}"
    code, final = local_job.wait(out, 45)
    assert code == 2 and final["state"] == "ERROR"
    assert "revision" in (out / "worker.log").read_text()
