"""Cost counters are local observations, never acceptance evidence."""

import argparse
import json
from types import SimpleNamespace

import pytest

from long_haul import local_cli
from long_haul.work.local_context import _budgeted_completion
from long_haul.work.local_usage import measure, report


def test_usage_includes_rejected_and_failed_calls_once(tmp_path):
    child = tmp_path / "task"
    child.mkdir()
    summary = {"disposition": "REJECTED"}
    session = SimpleNamespace(
        prepare=lambda m: ("sensitive", 7),
        complete=lambda *a, **k: ("secret", {"generated_tokens": 3}),
    )

    def timeout(*a, **kw):
        raise RuntimeError("failed transport")

    ask = _budgeted_completion(session, 100, [])
    with measure(tmp_path, "plan", summary), measure(child, "task", summary):
        ask("implementation", [], 4096)
        session.complete = timeout
        with pytest.raises(RuntimeError):
            ask("implementation", [], 4096)
    for folder in (tmp_path, child):
        row = report(folder, "2", "10")
        assert row["calls"] == 2 and row["unmetered_calls"] == 1
        assert row["input_tokens"] == 14 and row["generated_tokens"] == 3
        assert row["same_token_api_usd"] is None
        assert row["disposition"] == "REJECTED"
        assert "secret" not in str(row) and "sensitive" not in str(row)
        assert row["wall_seconds"] >= row["completion_seconds"] >= 0


def test_local_usage_cli_is_offline(tmp_path, capsys):
    session = SimpleNamespace(
        prepare=lambda m: ("p", 100),
        complete=lambda *a, **k: ("x", {"generated_tokens": 20}),
    )
    with measure(tmp_path, "task", {"disposition": "ACCEPTED"}):
        _budgeted_completion(session, 60, [])("implementation", [], 4096)
    parser = argparse.ArgumentParser()
    local_cli.add_commands(parser.add_subparsers())
    args = parser.parse_args(
        [
            "local",
            "usage",
            "--run",
            str(tmp_path),
            "--input-per-million",
            "2",
            "--output-per-million",
            "10",
        ]
    )
    assert local_cli.run(args) == 0
    row = json.loads(capsys.readouterr().out)
    assert float(row["same_token_api_usd"]) == 0.0004 and row["scope"] == "task"
    assert "same_token_api_usd" not in report(tmp_path)
    for invalid in (("1", None), ("NaN", "2"), ("1", "-1"), ("bad", "1")):
        with pytest.raises(ValueError):
            report(tmp_path, *invalid)


def test_no_model_work_and_exception_are_distinct(tmp_path):
    with (
        pytest.raises(ValueError),
        measure(tmp_path, "task", {"disposition": "ACCEPTED"}),
    ):
        raise ValueError("not a completed task")
    row = report(tmp_path)
    assert row["calls"] == 0 and row["disposition"] == "ERROR"


def test_incomplete_usage_cannot_be_priced(tmp_path):
    (tmp_path / "usage.json").write_text('{"scope":"task","calls":1}')
    with pytest.raises(ValueError):
        report(tmp_path, "1", "1")
