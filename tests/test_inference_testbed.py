"""Small synthetic comparisons. No network, inference subprocess or device access."""
import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from long_haul.benchmarks import BenchmarkStore
from long_haul.experiments.crew_study import (
    ARMS,
    MEMBERS,
    crew_decisions,
    crew_protocol,
    harness_projection,
    score_crew,
)
from long_haul.experiments.testbed import run_demo, run_transfer, verify
from long_haul.experiments.transfer_study import (
    POLICIES,
    demo_transfer,
    plan_transfer,
    score_transfer,
)
from long_haul.models import canonical_json
from long_haul.registry import load_crew


def test_frozen_crew_comparison_keeps_all_attempts_and_no_labels_in_choices():
    protocol, _ = crew_protocol()
    for item in protocol["crew"]:
        registered = load_crew(Path(__file__).parents[1] / "crew" / f"{item['crew_id']}.yaml")
        assert registered.model_dump(include=set(item)) == item
    choices = crew_decisions(protocol)
    assert all("answer" not in row and "expected" not in row for row in choices)
    assert len(choices) == len(protocol["tasks"]) * len(protocol["seeds"]) * len(ARMS)
    for row in choices:
        if row["plan"] is not None:
            assert row["plan"]["crew"] == row["members"]
            assert row["choice"] not in row["ineligible"]
        if row["task"] == "memory-pressure":
            assert set(row["ineligible"]) == {"gpu"}
            assert all("mode is outside" not in reason for reason in row["ineligible"]["gpu"])
        else:
            assert row["ineligible"] == {}
        assert row["scripted_calls"] <= protocol["max_calls"]
        if row["arm"] == "dissent":
            assert row["members"] == list(MEMBERS)
            assert len(row["initial"]) == 2
            assert len(row["decision"]["initial_positions"]) == len(row["decision"]["final_positions"]) == 2
            assert row["decision"]["resolution"] in {"scoped_authority", "experiment"}
            for member in MEMBERS:
                solo = next(item for item in choices if item["arm"] == member and item["task"] == row["task"]
                            and item["seed"] == row["seed"])
                assert solo["request_digests"][member] == row["request_digests"][member]


def test_scoring_retains_every_assignment_and_rejects_changed_coverage():
    protocol, labels = crew_protocol()
    choices = crew_decisions(protocol)
    report, outcomes = score_crew(protocol, choices, labels)
    assert len(outcomes) == len(choices)
    assert {row["packet"]["schema_version"] for row in outcomes} == {2}
    assert {row["disposition"] for row in outcomes} == {"ACCEPTED", "REJECTED", "INCOMPLETE"}
    assert report["arms"]["dissent"]["abstentions"] > 0
    assert report["arms"]["dissent"]["unknown"] > 0
    assert report["arms"]["dissent"]["latency_ms"] is None
    assert report["false_consensus"]["unknown"] > 0
    assert report["false_consensus"]["true"] > 0
    assert report["paired"]["hindsight"] <= report["paired"]["versus_nav"]
    assert report["paired"]["unit"] == "task"
    assert report["arms"]["dissent"]["assigned"] * len(ARMS) == len(choices)
    assert report["harness"]["focused"]["request_bytes"] < report["harness"]["full"]["request_bytes"]
    assert report["harness"]["focused"]["max_tokens"] == report["harness"]["full"]["max_tokens"]
    with pytest.raises(ValueError, match="assignment"):
        score_crew(protocol, choices[:-1], labels)
    with pytest.raises(ValueError, match="assignment"):
        score_crew(protocol, [*choices, choices[0]], labels)


def test_external_labels_are_feasible_or_explicitly_unknown():
    protocol, labels = crew_protocol()
    choices = crew_decisions(protocol)
    for invalid in ("", "unknown", True, 0, "gpu"):
        with pytest.raises(ValueError, match="answer"):
            score_crew(protocol, choices, {**labels, "memory-pressure": invalid})
    del labels["memory-pressure"]
    with pytest.raises(ValueError, match="answer"):
        score_crew(protocol, choices, labels)
    _, outcomes = score_crew(protocol, choices, {**labels, "memory-pressure": None})
    unknown = [row for row in outcomes if row["task"] == "memory-pressure"]
    assert len(unknown) == len(ARMS) * len(protocol["seeds"])
    assert all(row["disposition"] == "INCOMPLETE" for row in unknown)


def test_unknown_cost_or_duplicate_assignment_cannot_produce_a_paired_estimate():
    protocol, labels = crew_protocol()
    choices = crew_decisions(protocol)
    cost = "coordination_cost_per_extra_call"
    del protocol[cost]
    for change in ({}, {cost: None}, {cost: False}, {cost: -1}, {cost: float("nan")}):
        with pytest.raises(ValueError, match="cost"):
            score_crew({**protocol, **change}, choices, labels)
    protocol[cost] = 0.0
    with pytest.raises(ValueError, match="seed"):
        crew_decisions({**protocol, "seeds": [17, 17]})
    with pytest.raises(ValueError, match="task"):
        crew_decisions({**protocol, "tasks": [*protocol["tasks"], protocol["tasks"][0]]})


def test_choice_objects_cannot_rewrite_the_protocol_or_change_numeric_types(tmp_path):
    protocol, labels = crew_protocol()
    original = deepcopy(protocol)
    choices = crew_decisions(protocol)
    choices[1]["scripted_calls"] = True  # Python treats True == 1.
    with pytest.raises(ValueError, match="assignment"):
        score_crew(protocol, choices, labels)
    choices[1]["initial"][MEMBERS[0]]["verdict"] = "abstain"
    assert protocol == original
    store = BenchmarkStore(tmp_path / "history.jsonl")
    study = demo_transfer(store)
    predictions = plan_transfer(study, store)
    predictions[0]["target_probes_used"] = False
    with pytest.raises(ValueError, match="choices"):
        score_transfer(study, store, predictions)


def test_every_policy_gets_the_same_frozen_inputs_and_budget(tmp_path):
    store = BenchmarkStore(tmp_path / "observations.jsonl")
    study = demo_transfer(store)
    choices = plan_transfer(study, store)
    assert len(choices) == len(study.groups) * len(study.vessels) * len(POLICIES)
    assert {row["policy"] for row in choices} == set(POLICIES)
    for group in study.groups:
        for vessel in study.vessels:
            rows = [row for row in choices if row["vessel"] == vessel.id and row["group"] == group.id]
            assert len({row["view_digest"] for row in rows}) == 1
            assert all(row["calibration_budget"] == group.calibration_budget for row in rows)
            assert not any(pair.evaluation_id in json.dumps(rows) for pair in group.pairs)


def test_changed_outcomes_never_feed_the_planner(tmp_path):
    store = BenchmarkStore(tmp_path / "observations.jsonl")
    study = demo_transfer(store)
    choices = plan_transfer(study, store)
    report, outcomes = score_transfer(study, store, choices)
    assert report["provenance"] == "simulated"
    assert report["eligible_for_dispatch"] is False
    assert report["failed_observations"]
    assert any(row["negative_transfer"] is True for row in outcomes)
    assert any(row["regret_tps"] is None for row in outcomes)
    assert any(row["choice"] is None for row in choices)
    assert any(row["interval_contains_result"] is not None for row in outcomes)
    changed = BenchmarkStore(tmp_path / "different.jsonl")
    hidden = {pair.evaluation_id for group in study.groups for pair in group.pairs}
    for observation in store.query():
        if observation.id in hidden:
            observation.decode_tps = observation.prefill_tps = 1.0
        changed.append(observation)
    assert plan_transfer(study, changed) == choices
    assert score_transfer(study, changed, choices) != (report, outcomes)


def test_transfer_excludes_mixed_provenance_spoofed_identity_future_and_budget_overrun(tmp_path):
    store = BenchmarkStore(tmp_path / "history.jsonl")
    study = demo_transfer(store)
    group = study.groups[0]
    pair = group.pairs[0]
    for field, value in (("provenance", "measured"), ("timestamp", study.freeze_time),
                         ("resources", ["unbound"])):
        mixed = BenchmarkStore(tmp_path / f"{field}.jsonl")
        for item in store.query():
            if item.id == pair.evaluation_id:
                setattr(item, field, value)
            mixed.append(item)
        with pytest.raises(ValueError):
            score_transfer(study, mixed, plan_transfer(study, store))
    bad = group.model_copy(update={"calibration_budget": 0})
    with pytest.raises(ValueError, match="budget"):
        plan_transfer(study.model_copy(update={"groups": (bad,)}), store)


def test_replay_requires_an_independent_pin_and_rejects_changed_artifacts(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    receipt = run_demo(first)
    assert receipt == run_demo(second)
    assert receipt["promotion"] == "none" and receipt["live_model_calls"] == 0
    assert verify(first, receipt["manifest_digest"]) == receipt
    assert {p.name: p.read_bytes() for p in first.iterdir()} == {p.name: p.read_bytes() for p in second.iterdir()}
    with pytest.raises(FileExistsError):
        run_demo(first)
    with pytest.raises(ValueError, match="manifest"):
        verify(first, "sha256:" + "0" * 64)
    target = first / "crew-choices.json"
    target.write_bytes(target.read_bytes() + b" ")
    with pytest.raises(ValueError, match="crew-choices"):
        verify(first, receipt["manifest_digest"])


def test_cli_runs_in_a_new_directory(tmp_path, monkeypatch, capsys):
    from long_haul.__main__ import main

    output = tmp_path / "demo"
    monkeypatch.setattr("sys.argv", ["long-haul", "testbed", "run", str(output)])
    main()
    receipt = json.loads(capsys.readouterr().out)
    assert (Path(output) / "report.json").is_file()
    monkeypatch.setattr("sys.argv", ["long-haul", "testbed", "verify", str(output),
                                     "--expected-manifest", receipt["manifest_digest"]])
    main()
    assert json.loads(capsys.readouterr().out) == receipt


def test_import_replays_only_selected_records_and_rejects_missing_or_duplicate_ids(tmp_path):
    demo = tmp_path / "demo"
    run_demo(demo)
    design = demo / "transfer-study.json"
    history = demo / "observations.jsonl"
    selected = history.read_bytes()
    history.write_bytes(selected + b'{"id":"unselected","error":"PRIVATE"}\n')
    output = tmp_path / "import"
    receipt = run_transfer(output, design, history)
    assert verify(output, receipt["manifest_digest"]) == receipt
    assert receipt["provenance"] == "simulated"
    assert b"PRIVATE" not in (output / "observations.jsonl").read_bytes()
    assert (output / "transfer-choices.json").read_bytes() == (demo / "transfer-choices.json").read_bytes()
    history.write_bytes(selected + selected)
    with pytest.raises(ValueError, match="ambiguous"):
        run_transfer(tmp_path / "repeat", design, history)
    history.write_bytes(selected.split(b"\n", 1)[1])
    with pytest.raises(ValueError, match="all assigned"):
        run_transfer(tmp_path / "missing", design, history)


def test_transfer_import_rejects_coercion_and_ambiguous_keys_before_scoring(tmp_path):
    history = tmp_path / "history.jsonl"
    study = demo_transfer(BenchmarkStore(history))
    design = tmp_path / "study.json"
    design.write_text(study.model_dump_json(), encoding="utf-8")
    raw = history.read_text(encoding="utf-8")
    output = tmp_path / "result"
    for key, bad in (("decode_tps", "true"), ("prefill_tps", '"5"'), ("decode_tps", "1e999"),
                     ("decode_tps", '25,"decode_tps":1')):
        field = f'"{key}":'
        sample = "25.0" if key == "decode_tps" else "44.0"
        altered = raw.replace(field + sample, field + bad, 1)
        assert altered != raw
        history.write_text(altered, encoding="utf-8")
        with pytest.raises(ValueError, match="duplicate|finite"):
            run_transfer(output, design, history)
        assert not output.exists()
    history.write_text(raw, encoding="utf-8")
    design.write_text('{"provenance":"measured",' + study.model_dump_json()[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        run_transfer(output, design, history)
    assert not output.exists()


def test_transfer_rejects_overlap_incomplete_design_and_rehashed_report(tmp_path):
    store = BenchmarkStore(tmp_path / "history.jsonl")
    study = demo_transfer(store)
    design = tmp_path / "study.json"
    design.write_bytes(study.model_dump_json().encode())
    root = tmp_path / "result"
    receipt = run_transfer(root, design, store.path)
    report = root / "report.json"
    report.write_bytes(b"{}\n")
    with pytest.raises(ValueError, match="report.json"):
        verify(root, receipt["manifest_digest"])
    manifest = root / "manifest.json"
    value = json.loads(manifest.read_bytes())
    value["files"]["report.json"] = "sha256:" + hashlib.sha256(report.read_bytes()).hexdigest()
    manifest.write_bytes((canonical_json(value) + "\n").encode())
    with pytest.raises(ValueError, match="recomputed"):
        verify(root, "sha256:" + hashlib.sha256(manifest.read_bytes()).hexdigest())
    altered = study.model_dump(mode="json")
    pairs = altered["groups"][0]["pairs"]
    pairs[0]["evaluation_id"] = altered["groups"][1]["pairs"][0]["calibration_id"]
    design.write_bytes(canonical_json(altered).encode())
    with pytest.raises(ValueError, match="globally distinct"):
        run_transfer(tmp_path / "overlap", design, store.path)
    pairs.pop(0)
    design.write_bytes(canonical_json(altered).encode())
    with pytest.raises(ValueError, match="same candidate arms"):
        run_transfer(tmp_path / "omitted", design, store.path)


def test_harness_preserves_completion_cap_and_rejects_invalid_caps():
    request = {"max_completion_tokens": 1024, "tools": None}
    result = harness_projection(request, None)
    assert result["max_completion_tokens"] == 1024 and result["tools"] == []
    for key in ("max_completion_tokens", "max_tokens"):
        for value in (True, -1, "private text", {"nested": "private text"}):
            with pytest.raises(ValueError, match=key) as exc:
                harness_projection({key: value}, None)
            assert "private text" not in str(exc.value)


def test_harness_command_preserves_output_constraints_without_logging_prompts(tmp_path, monkeypatch, capsys):
    from long_haul.__main__ import main

    body = tmp_path / "request.json"
    profile = tmp_path / "profile.json"
    body.write_text(json.dumps({"messages": [{"role": "user", "content": "private fixture"}],
                                "tools": [{"type": "function", "function": {"name": "unused"}}],
                                "max_tokens": 16}))
    profile.write_text(json.dumps({"tools_allow": ["load"]}))
    monkeypatch.setattr("sys.argv", ["long-haul", "testbed", "shape", str(body), str(profile)])
    main()
    output = capsys.readouterr().out
    assert "private fixture" not in output
    result = json.loads(output)
    assert result["full"]["tools"] == ["unused"] and result["focused"]["tools"] == []
    assert result["focused"]["max_tokens"] == 16
