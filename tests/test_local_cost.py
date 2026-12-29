"""The hosted supervisor, including fallback, is the numerator under test."""

import json
from decimal import Decimal

import pytest

from long_haul.work import local_cost as cost
from long_haul.work.local_usage import Usage


def study(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cost, "project_receipt", lambda path, data: {"revision": "final"}
    )
    prices = {
        "model": "same",
        "as_of": "2026-12-29",
        "input_per_million": "8",
        "cached_per_million": "0.4",
        "output_per_million": "40",
        "usd_per_kwh": "0.15",
    }
    data = {"prices": prices, "energy_scope": "worker above idle"}
    for arm in ("direct", "supervised"):
        direct = arm == "direct"
        runs = ["baseline"] if direct else ["worker", "fallback"]
        for name in runs:
            folder = tmp_path / name
            folder.mkdir()
            disposition = "REJECTED" if name == "worker" else "ACCEPTED"
            summary = {
                "base_commit": "start",
                "disposition": disposition,
                "admission": cost.digest({}),
                "verification": {"revision": "final"},
                "escalation": {"request_id": "failed"},
            }
            if name == "fallback":
                summary["reply_to"] = "failed"
            row = Usage(
                scope="plan",
                disposition=disposition,
                calls=int(name == "worker"),
                generated_tokens=2000 if name == "worker" else 0,
            )
            for file, value in [
                ("usage", row.model_dump()),
                ("plan-result", summary),
                ("admission", {}),
                ("validators", {}),
            ]:
                (folder / (file + ".json")).write_text(json.dumps(value))
        data[arm] = {
            "turns": [
                {
                    "id": arm,
                    "phase": "implementation" if direct else "handoff",
                    "input_tokens": 100,
                    "cached_input_tokens": 50,
                    "output_tokens": 100 if direct else 5,
                    "reasoning_output_tokens": 2,
                }
            ],
            "projects": {"p": runs},
            "energy_wh": 0 if direct else 1,
            "other_usd": 0,
        }
    data["supervised"]["turns"].append(
        {
            "id": "fallback",
            "phase": "escalation",
            "input_tokens": 50,
            "cached_input_tokens": 0,
            "output_tokens": 40,
            "reasoning_output_tokens": 10,
        }
    )
    return data


def run(tmp_path, data):
    path = tmp_path / "cost.json"
    path.write_text(json.dumps(data))
    return cost.compare(path)


def test_same_model_with_handoff_and_fallback(tmp_path, monkeypatch):
    data = study(tmp_path, monkeypatch)
    result = run(tmp_path, data)
    assert result["direct"]["hosted_usd"] == Decimal("0.00442")
    assert result["supervised"]["estimated_usd"] == Decimal("0.00277")
    assert result["supervised"]["local"]["generated_tokens"] == 2000
    assert result["estimated_savings_usd"] == Decimal("0.00165")
    data["supervised"]["other_usd"] = "1"
    assert run(tmp_path, data)["estimated_savings_usd"] < 0
    data["supervised"]["projects"]["p"].pop()
    assert run(tmp_path, data)["estimated_savings_usd"] is None


@pytest.mark.parametrize(
    "issue",
    [
        "duplicate",
        "cache",
        "write",
        "missing",
        "validator",
        "scope",
        "receipt",
        "reasoning",
        "negative",
    ],
)
def test_unmatched_or_partial_evidence(tmp_path, monkeypatch, issue):
    data = study(tmp_path, monkeypatch)
    arm = data["supervised"]
    turn = arm["turns"][0]
    if issue == "duplicate":
        turn["id"] = "direct"
    if issue == "cache":
        turn["cached_input_tokens"] = 101
    if issue == "write":
        turn["cache_write_input_tokens"] = 5
    if issue == "reasoning":
        turn["reasoning_output_tokens"] = 10
    if issue == "negative":
        arm["energy_wh"] = -1
    if issue == "missing":
        arm["projects"]["p"].pop(0)
    if issue == "validator":
        (tmp_path / "baseline" / "validators.json").write_text('{"changed":true}')
    if issue == "scope":
        path = tmp_path / "worker" / "usage.json"
        path.write_text(path.read_text().replace('"plan"', '"task"'))
    if issue == "receipt":
        monkeypatch.setattr(cost, "project_receipt", lambda *args: {})
    with pytest.raises(ValueError):
        run(tmp_path, data)
