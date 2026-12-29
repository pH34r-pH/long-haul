"""Public counterexamples are advisory. The original evaluator owns acceptance."""

import json
import subprocess
import sys

import pytest

from long_haul.work.local_repair import decode, fingerprint, probe, samples


def rows():
    return [
        {"case": "C1", "given": "('long string',)", "expected": "'LONG STRING'"},
        {"case": "C2", "given": "('a',)", "expected": "'A'"},
        {"case": "C3", "given": "('',)", "expected": "''"},
    ]


def execute(tmp_path, body):
    (tmp_path / "mod.py").write_text(f"def f(x):\n    {body}\n")
    cases = samples(rows())
    script = tmp_path / "probe.py"
    script.write_text(probe("mod.py", "f", cases))
    output = subprocess.check_output([sys.executable, str(script)])
    return decode(output, cases)


def test_shortest_failure_from_reviewed_examples(tmp_path):
    assert execute(tmp_path, "return x") == {
        "case": "C2",
        "input": "('a',)",
        "expected": "'A'",
        "actual": "'a'",
    }
    assert execute(tmp_path, "return x.upper()") is None


def test_exception_message_and_output_are_never_replayed(tmp_path):
    result = execute(tmp_path, "raise KeyError('sensitive')")
    assert result["exception"] == "KeyError" and "sensitive" not in str(result)
    assert execute(tmp_path, "print('noise'); return x") is None


@pytest.mark.parametrize(
    "payload",
    [
        b"not a record",
        b"{}",
        b'[true,"actual","1"]',
        b'[-1,"actual","1"]',
        b'[8,"actual","1"]',
        b'[0,"actual","call()"]',
        b'[0,"exception","leak"]',
        b'[0,"actual","1"]\n[1,"actual","2"]',
        b"x" * 9000,
        b"\xff",
    ],
)
def test_untrusted_diagnostic_fails_closed(payload):
    assert decode(payload, samples(rows())) is None


def test_layout_only_repair_is_a_repeat():
    def key(body):
        return fingerprint({"a.py": ("100644", body.encode())})

    assert key("def f(): return 1") == key("def f():\n    'notes'\n    return 1  # fix")
    assert key("def f(): return 1") != key("def f(): return 2")
    assert key("bad !") != key("bad !!")


@pytest.mark.parametrize(
    "predicate,revision,expected",
    [
        ("@public/t", "candidate", True),
        ("@public/other", "candidate", False),
        ("@public/t", "stale", False),
        ("@task/t", "candidate", False),
        ("@public/t", "unavailable", False),
    ],
)
def test_repair_only_for_own_failed_revision(
    tmp_path, monkeypatch, predicate, revision, expected
):
    from types import SimpleNamespace as Record

    from long_haul.work import local_executor as executor
    from long_haul.work.local_context import TaskContext

    task = Record(
        _functions=[("mod.py", "f")],
        _scripts={"@public/t": "code"},
        model_dump=lambda **kw: {},
    )
    contract = Record(contract_id="t", budget=Record(max_attempts=2, wall_seconds=30))
    monkeypatch.setattr(executor, "_admit_task", lambda *a: ("base", contract, {}))
    initial = TaskContext("instructions", [], [], [])
    monkeypatch.setattr(executor, "_task_context", lambda *a: initial)
    monkeypatch.setattr(executor, "resolve_mode", lambda *a: "targeted")
    seen = []

    def request(context, *a):
        seen.append(context)
        return {"previous": "rejected code"}, {}

    monkeypatch.setattr(executor, "_request", request)
    monkeypatch.setattr(executor, "_replacements", lambda *a: {})
    failure = Record(
        predicate_id=predicate,
        state=executor.EvidenceState.FAIL,
        detail="private detail",
        artifact_fingerprint="git:" + revision,
    )
    rejected = Record(disposition=executor.WorkDisposition.REJECTED)
    commit = "unavailable" if revision == "unavailable" else "candidate"
    monkeypatch.setattr(
        executor, "_check_edit", lambda *a: (commit, [failure], rejected, {})
    )
    calls = []

    def replay(git, current, pin, deadline):
        calls.append(pin)
        if pin == "unavailable":
            raise OSError("sensitive logs")
        return {"actual": "observed value"}

    monkeypatch.setattr(executor, "counterexample", replay)
    result = executor.run_task(
        None,
        task,
        tmp_path,
        mode="targeted",
        session_factory=None,
        include_check_details=False,
    )
    assert len(seen) == 2 and result["disposition"] == "REJECTED"
    assert not seen[0].repairing and seen[1].repairing is expected
    assert ("observed value" in seen[1].specification) is expected
    assert "private detail" not in repr(seen[1]) and "sensitive logs" not in repr(
        seen[1]
    )
    assert ("rejected code" in repr(seen[1])) is not expected
    assert calls == ([commit] if expected or revision == "unavailable" else [])
    if calls:
        record = json.loads((tmp_path / "attempt-1" / "repair.json").read_bytes())
        assert record["revision"] == commit and bool(record["example"]) is expected
    assert not (tmp_path / "attempt-2" / "repair.json").exists()


def test_trace_follows_only_failed_invocation(tmp_path):
    source = (
        "def helper(): return 42\n"
        "def f(x):\n"
        "    if x == '':\n"
        "        return ''\n"
        "    helper()\n"
        "    if x == 'a':  # ignore this\n"
        "        return x\n"
        "    return x.upper()\n"
    )
    (tmp_path / "mod.py").write_text(source)
    cases = samples(rows())
    script = tmp_path / "probe.py"
    script.write_text(probe("mod.py", "f", cases, trace=True))
    output = subprocess.check_output([sys.executable, str(script)])
    hint = decode(output, cases, source=source, name="f")
    assert hint["actual"] == "'a'"
    assert hint["executed"] == [
        "3: if x == ''",
        "5: helper()",
        "6: if x == 'a'",
        "7: return x",
    ]
    assert decode(output, cases) is None


@pytest.mark.parametrize("lines", [[True], [-1], ["print(secret)"], [1] * 17, {}])
def test_trace_rejects_untrusted_line_payload(lines):
    output = json.dumps([1, "actual", "'a'", lines]).encode()
    assert (
        decode(output, samples(rows()), source="def f(x): return x", name="f") is None
    )


def test_trace_does_not_echo_unrelated_source_or_exception(tmp_path):
    source = (
        "def f(x):\n    raise ValueError('sensitive')\ndef other(): return 'private'\n"
    )
    (tmp_path / "mod.py").write_text(source)
    cases = samples(rows())
    script = tmp_path / "probe.py"
    script.write_text(probe("mod.py", "f", cases, trace=True))
    output = subprocess.check_output([sys.executable, str(script)])
    hint = decode(output, cases, source=source, name="f")
    assert hint["exception"] == "ValueError" and hint["executed"] == ["2: raise"]
    forged = json.dumps([0, "exception", "ValueError", [3]]).encode()
    assert "executed" not in decode(forged, cases, source=source, name="f")
