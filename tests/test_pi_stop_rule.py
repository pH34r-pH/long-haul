"""E2.1 stop rule production port: synthetic invariants plus a replay of the frozen E2 traces.

The frozen evidence under ``~/.long-haul/t3-eval/phase-e`` is read-only input. Nothing is written there. Node sees
only inert transcript data; the Python side independently reconstructs triggers from the ledger and must agree.
"""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from long_haul.work.leaf_verification import reconcile_stop_transcript

ROOT = Path(__file__).resolve().parents[1]
STOP = ROOT / "src" / "long_haul" / "adapters" / "pi_control" / "stop.mjs"
PHASE_E = Path.home() / ".long-haul" / "t3-eval" / "phase-e"
E2 = PHASE_E / "e2"
ARCHIVED = PHASE_E / "e21" / "replay.json"
IMAGE = "sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89"
SUITES = {
    "speed-up": ["protected", "implementation", "visible_tests", "benchmark"],
    "add-slugify": ["protected", "visible_tests", "slugify('Héllo, World!')", "slugify('  Multiple   spaces  ')",
                    "slugify('one two three', max_length=9)", "slugify('abcdefghij', max_length=4)",
                    "submitted_tests", "added_tests"],
}

NODE = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required for the stop rule")


def node(tmp_path: Path, body: str, data: object) -> object:
    """Run an ES module that imports the production stop rule; stdin carries inert JSON data."""
    script = tmp_path / f"driver-{hashlib.sha256(body.encode()).hexdigest()[:10]}.mjs"
    script.write_text(f"import * as stop from {json.dumps(STOP.as_uri())};\n"
                      "import assert from 'node:assert/strict';\nimport {readFileSync} from 'node:fs';\n"
                      "const input = JSON.parse(readFileSync(0, 'utf8'));\n" + body, encoding="utf-8")
    result = subprocess.run(["node", str(script)], input=json.dumps(data).encode(), capture_output=True,
                            timeout=60, check=False)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return json.loads(result.stdout)


# ------------------------------------------------------------------------------------------------ synthetic
SESSION = "session-a"
INITIAL = "a" * 64
DIGEST = "b" * 64
KIT = "c" * 64
PROTOCOL_SHA = "d" * 64


def binding(**overrides):
    return {"trial": "T1", "arm": "structured", "protocol": PROTOCOL_SHA, "initial": INITIAL, "task": "speed-up",
            "kit": KIT, **overrides}


def receipt(passed=True, digest=DIGEST):
    checks = [{"check": name, "passed": True, "detail": "0.1s"} for name in SUITES["speed-up"]]
    if not passed:
        checks[1]["passed"] = False
    return {"digest": digest, "mode": "public", "task": "speed-up", "kit_digest": KIT, "image": IMAGE,
            "passed": passed, "checks": checks, "feedback": "" if passed else "implementation failed"}


SYNTHETIC = r"""
const {protocol: spec, binding: b, session, receipt: r} = input;
const P = stop.createProtocol(spec);
let n = 0;
function event(alter = () => {}) {
  const id = "call-" + (++n);
  const m = {role: "assistant", stopReason: "toolUse", content: [{type: "toolCall", name: "bash", id, arguments: {check: "public"}}]};
  const x = {id, name: "bash", check: "public", exit: 0, changed: false, before: r.digest, after: r.digest, receipt: structuredClone(r)};
  alter(m, x, m.content[0]);
  return [m, x];
}
const mutate = {
  abort: m => m.stopReason = "aborted",
  truncated: m => m.stopReason = "length",
  mixed_turn: m => m.content.push({type: "toolCall", name: "edit", id: "other", arguments: {}}),
  no_call: m => m.content = [],
  raw_shell: (m, x, c) => c.arguments = {command: "echo success"},
  read: (m, x, c) => c.name = x.name = "read",
  denied: (m, x) => x.denied = true,
  stale_result: (m, x) => x.receipt.digest = b.initial,
  changed_after_check: (m, x) => x.after = b.initial,
  missing_receipt: (m, x) => delete x.receipt,
  missing_check: (m, x) => x.receipt.checks.pop(),
  wrong_verifier: (m, x) => x.receipt.image = "other",
  wrong_kit: (m, x) => x.receipt.kit_digest = "0".repeat(64),
  hidden: (m, x) => x.receipt.mode = "hidden",
  mismatched_id: (m, x) => x.id = "unrecognized",
  starting_tree: (m, x) => x.before = x.after = x.receipt.digest = b.initial,
  failed_check: (m, x) => { x.receipt.passed = x.receipt.checks[1].passed = false; x.exit = 1; },
  inconsistent_check: (m, x) => x.receipt.checks[1].passed = false,
  different_revision: (m, x) => x.before = x.after = x.receipt.digest = "0".repeat(64),
  reordered_checks: (m, x) => x.receipt.checks.reverse(),
  wrong_task: (m, x) => x.receipt.task = "add-slugify",
};
const out = {};
for (const [name, alter] of Object.entries(mutate)) {
  const observe = stop.createStopRule(P, b, session);
  out[name] = [event(), event(alter), event(), event(), event()].map(a => observe(...a).triggered);
}
const shadow = stop.createStopRule(P, b, session);
const shadowEvents = [event(), event(), event()];
const decisions = shadowEvents.map(a => shadow(...a));
const secondId = shadowEvents[1][1].id;
const dup = stop.createStopRule(P, b, session);
const same = event();
const duplicate = [dup(...same).triggered, dup(...same).triggered];
const iso = stop.createStopRule(P, b, session + "-new");
const fresh = stop.createStopRule(P, b, session);
fresh(...event());
const isolation = [iso(...event()).triggered, iso(...event((m, x) => x.receipt.checks.at(-1).detail = "new timing")).triggered];
const plain = stop.createStopRule(P, {...b, arm: "tools"}, session);
const tools = [plain(...event()).triggered, plain(...event()).triggered];
const unbound = stop.createStopRule(stop.createProtocol({...spec, protocols: ["e".repeat(64)]}), b, session);
const foreign = [unbound(...event()).triggered, unbound(...event()).triggered];
const kitBound = stop.createStopRule(stop.createProtocol({...spec, kits: {"speed-up": "f".repeat(64)}}), b, session);
const kits = [kitBound(...event()).triggered, kitBound(...event()).triggered];
process.stdout.write(JSON.stringify({out, decisions, secondId, duplicate, isolation, tools, foreign, kits,
  digest: stop.protocolDigest(P), digest2: stop.protocolDigest(stop.createProtocol(spec))}));
"""


def protocol_spec(**overrides):
    return {"image": IMAGE, "suites": SUITES, "protocols": [PROTOCOL_SHA], **overrides}


@NODE
def test_two_consecutive_clean_checks_and_every_mutation_resets(tmp_path):
    data = node(tmp_path, SYNTHETIC, {"protocol": protocol_spec(), "binding": binding(), "session": SESSION,
                                      "receipt": receipt()})
    assert len(data["out"]) == 21
    for name, observed in data["out"].items():
        assert observed == [False, False, False, True, False], name
    shadow = data["decisions"]
    assert [d["triggered"] for d in shadow] == [False, True, False]
    assert [d["streak"] for d in shadow] == [1, 2, 3]
    assert all(d["mode"] == "shadow" and d["terminate"] is False for d in shadow)
    assert shadow[1]["digest"] == DIGEST and shadow[1]["id"] == data["secondId"]
    assert data["duplicate"] == [False, False]
    assert data["isolation"] == [False, True]  # a new session starts its own streak; timing text is ignored
    assert data["tools"] == [False, False]
    assert data["foreign"] == [False, False]  # protocol digest outside the trusted binding
    assert data["kits"] == [False, False]  # checker kit outside the trusted binding
    assert data["digest"] == data["digest2"]


ENABLED = r"""
const {protocol: spec, binding: b, session, receipt: r} = input;
const P = stop.createProtocol({...spec, mode: "enabled"});
const S = stop.createProtocol(spec);
const ev = id => [{role: "assistant", stopReason: "toolUse", content: [{type: "toolCall", name: "bash", id, arguments: {check: "public"}}]},
  {id, name: "bash", check: "public", exit: 0, changed: false, before: r.digest, after: r.digest, receipt: r}];
const observe = stop.createStopRule(P, b, session);
const first = observe(...ev("1")), second = observe(...ev("2"));
const good = {pendingDrained: true, cancelled: false, remainingMs: 1000, queued: false, resnapshot: r.digest, recheck: r};
const cases = {
  ok: stop.settle(P, b, second, good),
  shadow: stop.settle(S, b, second, good),
  not_triggered: stop.settle(P, b, first, good),
  pending: stop.settle(P, b, second, {...good, pendingDrained: false}),
  cancelled: stop.settle(P, b, second, {...good, cancelled: true}),
  deadline: stop.settle(P, b, second, {...good, remainingMs: 0}),
  queued: stop.settle(P, b, second, {...good, queued: true}),
  resnapshot: stop.settle(P, b, second, {...good, resnapshot: "9".repeat(64)}),
  recheck_failed: stop.settle(P, b, second, {...good, recheck: {...r, passed: false, checks: r.checks.map((c, i) => ({...c, passed: i !== 1}))}}),
  recheck_stale: stop.settle(P, b, second, {...good, recheck: {...r, digest: "9".repeat(64)}}),
};
const errors = [];
for (const bad of [{...spec, image: "latest"}, {...spec, mode: "on"}, {...spec, suites: {}},
                   {...spec, suites: {"speed-up": ["a", "a"]}}, {...spec, protocols: ["short"]}, null]) {
  try { stop.createProtocol(bad); errors.push(false); } catch { errors.push(true); }
}
process.stdout.write(JSON.stringify({first, second, cases: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, v.ok])),
  reasons: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, v.reason])), errors,
  frozen: Object.isFrozen(P) && Object.isFrozen(P.suites.get("speed-up"))}));
"""


@NODE
def test_enabled_mode_terminates_and_requires_clean_settlement(tmp_path):
    data = node(tmp_path, ENABLED, {"protocol": protocol_spec(), "binding": binding(), "session": SESSION,
                                    "receipt": receipt()})
    assert data["first"]["terminate"] is False and data["second"]["terminate"] is True
    assert data["cases"] == {"ok": True, "shadow": False, "not_triggered": False, "pending": False, "cancelled": False,
                             "deadline": False, "queued": False, "resnapshot": False, "recheck_failed": False,
                             "recheck_stale": False}
    assert data["reasons"]["shadow"] == "stop rule is in shadow mode"
    assert data["errors"] == [True] * 6
    assert data["frozen"] is True


STALL = r"""
const guard = stop.createStallGuard();
const fail = {name: "bash", check: "public", exit: 1, after: "a".repeat(64), changed: false,
  receipt: {passed: false, checks: [{check: "protected", passed: true}, {check: "visible_tests", passed: false, detail: "3.2s"}]}};
const timing = structuredClone(fail); timing.receipt.checks[1].detail = "9.9s";
const seq = [guard(fail, {check: "public"}), guard(timing, {check: "public"}), guard(fail, {check: "public"})];
const reset = stop.createStallGuard();
const r1 = [reset(fail, {}), reset(fail, {}), reset({name: "edit", changed: true, after: "b".repeat(64)}, {}),
            reset({...fail, after: "b".repeat(64)}, {}), reset({...fail, after: "b".repeat(64)}, {})];
const other = stop.createStallGuard();
const r2 = [other(fail, {}), other({...fail, name: "read", error: "denied", receipt: undefined, exit: undefined}, {}), other(fail, {})];
process.stdout.write(JSON.stringify({seq, r1, r2}));
"""


@NODE
def test_third_identical_failure_stalls_and_change_resets(tmp_path):
    data = node(tmp_path, STALL, {})
    assert [(d["count"], d["warn"], d["stall"]) for d in data["seq"]] == [(1, False, False), (2, True, False),
                                                                          (3, False, True)]
    assert [d["count"] for d in data["r1"]] == [1, 2, 0, 1, 2]
    assert not any(d["stall"] for d in data["r1"])
    assert [d["stall"] for d in data["r2"]] == [False, False, False]


# ------------------------------------------------------------------------------------------- frozen E2 replay
def _read(path: Path):
    return json.loads(path.read_text("utf-8"))


def _lines(path: Path):
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _traces():
    """Port of E2.1 replay.py ``prepare``: provenance-checked, read-only, no model, shell or gateway access."""
    frozen = _read(E2 / "profiles-v1.json")
    ledger = E2 / "E2-trials.csv"
    assert _sha(ledger.read_bytes()) == frozen["ledger_sha256"]
    rows = list(csv.DictReader(ledger.read_text("utf-8").splitlines()))
    assert [int(r["order"]) for r in rows] == list(range(1, 25))
    assert Counter(r["arm"] for r in rows) == {"structured": 12, "tools": 12}
    sessions = list((E2 / "isolated-pi" / "sessions").rglob("*.jsonl"))
    return frozen, [_trace_for_row(r, frozen, sessions) for r in rows]


def _trace_for_row(r, frozen, sessions):
    out = E2 / "evidence" / r["evidence"]
    assert out.parent == E2 / "evidence" and not (out / "quarantine.json").exists()
    b, score = _read(out / "trial.json"), _read(out / "score.json")
    assert b["protocol"] == frozen["protocol"] == r["protocol"]
    assert r["session"] == score["session"] == (out / "session.lock").read_text()
    log = _lines(out / "events.jsonl")
    assert log[0]["kind"] == "start" and log[0]["session"] == r["session"]
    tools = [x for x in log[1:] if x["kind"] == "tool"]
    path, = [p for p in sessions if p.name == score["file"]]
    turns = _assistant_turns(path, r["session"])
    calls = [c["id"] for m in turns for c in m["content"] if c["type"] == "toolCall"]
    assert calls == [x["id"] for x in tools] and len(calls) == len(set(calls))
    return {"binding": b, "session": r["session"], "turns": turns, "tools": tools}


def _assistant_turns(path, session):
    entries = _lines(path)
    assert entries[0]["id"] == session
    messages = [e["message"] for e in entries if "message" in e]
    return [m for m in messages if m["role"] == "assistant"]


REPLAY = r"""
const P = stop.createProtocol(input.protocol);
const hits = input.traces.map(({binding, session, turns, tools}) => {
  const observe = stop.createStopRule(P, binding, session);
  const found = [];
  let cursor = 0;
  for (const [i, message] of turns.entries()) {
    const calls = message.content.filter(c => c.type === "toolCall");
    const batch = tools.slice(cursor, cursor + calls.length);
    assert.deepEqual(batch.map(x => x.id), calls.map(c => c.id));
    const decision = observe(message, batch.length === 1 ? batch[0] : null);
    if (decision.triggered) {
      assert.equal(batch.length, 1);
      assert.equal(decision.terminate, false);
      found.push({id: batch[0].id, turn: i + 1, position: cursor, digest: decision.digest});
    }
    cursor += calls.length;
  }
  assert.equal(cursor, tools.length);
  return found;
});
process.stdout.write(JSON.stringify({hits}));
"""


def _assert_ledger_reconstruction_agrees(traces, hits):
    """Independent ledger reconstruction (driver.py audit) agrees with the JavaScript decision on every trace."""
    for trace, found in zip(traces, hits, strict=True):
        if trace["binding"]["arm"] != "structured":
            assert found == []
            continue
        assert reconcile_stop_transcript(trace["turns"], trace["tools"], trace["binding"]["initial"]) == \
            [h["id"] for h in found]


@NODE
@pytest.mark.skipif(not (E2 / "E2-trials.csv").is_file() or not ARCHIVED.is_file(),
                    reason="frozen E2 evidence is not present on this host")
def test_frozen_e2_traces_replay_identically_through_production_rule(tmp_path):
    frozen, traces = _traces()
    before = {p: _sha(p.read_bytes()) for p in (E2 / "E2-trials.csv", ARCHIVED)}
    protocol = {"image": IMAGE, "suites": SUITES, "protocols": [frozen["protocol"]], "mode": "shadow"}
    data = node(tmp_path, REPLAY, {"protocol": protocol, "traces": traces})
    hits = data["hits"]
    assert len(traces) == 24 and sum(len(t["tools"]) for t in traces) == 429
    assert sum(t["binding"]["arm"] == "structured" for t in traces) == 12

    triggered = {t["binding"]["order"]: h[0] for t, h in zip(traces, hits, strict=True) if h}
    assert list(triggered) == [2, 8, 12, 15, 21]
    archived = {t["order"]: t["first_trigger"] for t in _read(ARCHIVED)["trials"] if t["first_trigger"]}
    assert {o: (h["turn"], h["digest"]) for o, h in triggered.items()} == \
        {o: (a["turn"], a["digest"]) for o, a in archived.items()}
    assert [o for o, a in archived.items() if a["independent_pass"]] == [15]

    _assert_ledger_reconstruction_agrees(traces, hits)
    assert {p: _sha(p.read_bytes()) for p in before} == before  # frozen evidence untouched


@NODE
@pytest.mark.skipif(not (E2 / "E2-trials.csv").is_file(), reason="frozen E2 evidence is not present on this host")
def test_real_trace_under_untrusted_bindings_never_triggers(tmp_path):
    frozen, traces = _traces()
    structured = [t for t in traces if t["binding"]["order"] == 15]
    other = {k: v for k, v in SUITES.items() if k != structured[0]["binding"]["fixture"]}
    for protocol in ({"image": "sha256:" + "0" * 64, "suites": SUITES, "protocols": [frozen["protocol"]]},
                     {"image": IMAGE, "suites": SUITES, "protocols": ["0" * 64]},
                     {"image": IMAGE, "suites": other, "protocols": [frozen["protocol"]]},
                     {"image": IMAGE, "suites": SUITES, "protocols": [frozen["protocol"]],
                      "kits": {structured[0]["binding"]["fixture"]: "0" * 64}}):
        data = node(tmp_path, REPLAY, {"protocol": protocol, "traces": structured})
        assert data["hits"] == [[]]


def test_python_reconciliation_detects_ledger_mismatch():
    turns = [{"stopReason": "toolUse", "content": [{"type": "toolCall", "id": "a", "name": "bash",
                                                     "arguments": {"check": "public"}}]}]
    with pytest.raises(ValueError, match="ledger mismatch"):
        reconcile_stop_transcript(turns, [{"id": "b"}], INITIAL)
    with pytest.raises(ValueError, match="without transcript"):
        reconcile_stop_transcript([], [{"id": "b"}], INITIAL)


@NODE
def test_guard_admits_structured_public_check_and_blocks_arbitrary_bash(tmp_path):
    guard = ROOT / "src" / "long_haul" / "adapters" / "pi_control" / "guard.mjs"
    script = tmp_path / "guard-check.mjs"
    script.write_text(
        f"import guard from {json.dumps(guard.as_uri())};\n"
        "process.env.LONG_HAUL_ATTEMPT_BINDING = JSON.stringify({trial: 'T1'});\n"
        "let handler;\n"
        "guard({ on(name, fn) { if (name === 'tool_call') handler = fn; } });\n"
        "const calls = [];\n"
        "const ctx = { hasUI: true, signal: new AbortController().signal, ui: { async confirm(k, payload) { calls.push([k, JSON.parse(payload)]); return true; } } };\n"
        "const okPublic = await handler({ toolCallId: 'c1', toolName: 'bash', input: { check: 'public' } }, ctx);\n"
        "const badCmd = await handler({ toolCallId: 'c2', toolName: 'bash', input: { command: 'echo hi' } }, ctx);\n"
        "const badExtra = await handler({ toolCallId: 'c3', toolName: 'bash', input: { check: 'public', extra: 1 } }, ctx);\n"
        "console.log(JSON.stringify({ okPublic: okPublic ?? null, badCmd, badExtra, confirmed: calls.length }));\n",
        encoding="utf-8",
    )
    res = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30, check=True)
    out = json.loads(res.stdout)
    assert out["okPublic"] is None and out["confirmed"] == 1
    assert out["badCmd"]["block"] is True and out["badCmd"]["terminate"] is True
    assert out["badExtra"]["block"] is True and out["badExtra"]["terminate"] is True
