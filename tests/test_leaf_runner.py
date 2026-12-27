"""Verified coding leaf state machine: offline fixture generator, sealed grading, hand backs, receipts and the CLI."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from long_haul import leaf_cli
from long_haul.events.anchors import FileAnchorSink
from long_haul.events.store import EventStore
from long_haul.work.leaf import (
    TRANSITIONS,
    FixtureGenerator,
    GatewayGenerator,
    IllegalTransition,
    LeafPhase,
    LeafReceipt,
    LeafRequest,
    LeafRunner,
    record_resolution,
    verify_run,
)
from long_haul.work.leaf_policy import (
    OFFLINE_FIXTURE_PROFILE,
    AdmissionRequest,
    EscalationReason,
    PolicyRefusal,
    ProfileRegistry,
    TerminalFacts,
    TrustedProfile,
    admit,
    builtin_registry,
    effective_budget,
    escalation_reason,
    may_repair,
    offline_fixture_hook,
)
from long_haul.work.leaf_signals import (
    AttemptSummary,
    FrontierBaseline,
    LeafOutcome,
    LeafSignalEmitter,
    leaf_metrics,
    metrics_digest,
    replay_signals,
)
from long_haul.work.leaf_verification import (
    AppContainerCheckRunner,
    GraderIdentity,
    PublicCheck,
    SubprocessCheckRunner,
    plan_from_contract,
)
from long_haul.work.local_executor import LocalTask
from long_haul.work.local_git import LocalGit
from long_haul.work.repository_models import content_digest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="Git fixture is required")

SENTINEL = "SEALED-SENTINEL-7f3a"
BEFORE = 'return f"{count} items"'
RIGHT = '''return f"{count} {'item' if count == 1 else 'items'}"'''
HALF = 'return f"{count} item"'  # passes the public singular check, fails sealed plurals
WRONG = 'return f"{count} itemz"'  # fails the public check

PUBLIC = (b"import sys\nfrom counter import counter_label\n"
          b"got = counter_label(1)\n"
          b"if got != '1 item':\n"
          b"    print('LONG_HAUL_FAILURE_TAG: boundary', file=sys.stderr)\n"
          b"    sys.exit(f'public: counter_label(1) returned {got!r}, expected 1 item')\n")
SEALED = (b"import sys\nfrom counter import counter_label\n"
          b"for n, want in ((0, '0 items'), (1, '1 item'), (2, '2 items'), (12, '12 items')):\n"
          b"    got = counter_label(n)\n"
          b"    if got != want:\n"
          b"        print('LONG_HAUL_FAILURE_TAG: boundary', file=sys.stderr)\n"
          b"        sys.exit('" + SENTINEL.encode() + b" hidden case %d: %r' % (n, got))\n")


def make_repo(root: Path) -> tuple[LocalGit, LocalTask]:
    root.mkdir(parents=True)
    git = LocalGit(root)
    git.run("init", "--quiet", "--template=")
    (root / "counter.py").write_bytes(b'def counter_label(count: int) -> str:\n    return f"{count} items"\n')
    (root / "checks").mkdir()
    (root / "checks" / "public_labels.py").write_bytes(PUBLIC)
    (root / "checks" / "sealed_labels.py").write_bytes(SEALED)
    git.run("add", "--", "counter.py", "checks")
    git.run("commit", "--quiet", "-m", "Seed the leaf fixture")
    task = LocalTask.model_validate({
        "revision": git.run("rev-parse", "HEAD").decode().strip(),
        "contract": {
            "contract_id": "counter-label", "mission_id": "feature-42",
            "objective": "Render singular and plural labels correctly.", "allowed_paths": ["counter.py"],
            "budget": {"wall_seconds": 600, "max_attempts": 2, "max_tokens_per_attempt": 2048},
            "success_predicates": [{"predicate_id": "counter-labels", "kind": "test",
                                    "description": "Pass the specified formatting contract.",
                                    "command": ["python", "checks/sealed_labels.py"]}],
        },
        "core": ["counter.py"],
    })
    return git, task


def make_plan(task):
    return plan_from_contract(task.contract, public=[PublicCheck(
        check_id="public-singular", description="counter_label(1) renders the singular label.",
        command=["python", "checks/public_labels.py"])], grader=GraderIdentity(grader_id="counter-sealed", version="1"))


def reply(after: str, path: str = "counter.py", before: str = BEFORE) -> dict:
    return {"edits": [{"path": path, "before": before, "after": after}]}


class Harness:
    def __init__(self, tmp_path: Path, replies, *, hook=offline_fixture_hook, registry=None, runner=None):
        self.git, self.task = make_repo(tmp_path / "repo")
        self.plan = make_plan(self.task)
        self.events = tmp_path / "events" / "leaf.jsonl"
        self.anchor_path = tmp_path / "anchor" / "leaf.anchor.json"
        self.store = EventStore(self.events, anchor_sink=FileAnchorSink(self.anchor_path))
        self.generator = FixtureGenerator(replies)
        self.runner = LeafRunner(self.git, registry=registry or builtin_registry(), admission_hook=hook,
                                 generator=self.generator, check_runner=runner or SubprocessCheckRunner(),
                                 emitter=LeafSignalEmitter(self.store))
        self.out = tmp_path / "run"

    def run(self, run_id="leaf-001", **request) -> LeafReceipt:
        params = {"profile_id": "offline-fixture", "caller": "opus", "task_family": "format"} | request
        return self.runner.run(LeafRequest(run_id=run_id, task=self.task, plan=self.plan, **params), self.out)

    @property
    def anchor(self):
        return FileAnchorSink(self.anchor_path).latest()

    def signals(self):
        return replay_signals(self.store, anchor=self.anchor)


# ---------------------------------------------------------------------------------------------- end to end
def test_public_failure_repairs_once_then_sealed_grading_accepts(tmp_path):
    h = Harness(tmp_path, [reply(WRONG), reply(RIGHT)])
    receipt = h.run()
    assert receipt.terminal == "accepted" and receipt.disposition == "ACCEPTED"
    assert receipt.escalation_reason is None and receipt.usage.attempts == 2
    assert receipt.phases == ["admit", "freeze_base", "pack_context", "generate", "validate_edit", "public_checks",
                              "repair", "generate", "validate_edit", "public_checks", "freeze_candidate",
                              "independent_grading", "accepted"]
    assert receipt.candidate_identity.base_commit == h.task.revision
    assert h.git.changed(h.task.revision, receipt.candidate_commit) == {"counter.py"}
    assert receipt.failed_predicates == [] and receipt.failure_tags == []
    # The repair saw the exact public diagnostic, the previous patch, and nothing sealed.
    first, repair = h.generator.prompts
    assert "public: counter_label(1) returned '1 itemz'" in repair and "itemz" in repair
    assert "public:" not in first
    for prompt in h.generator.prompts:
        assert SENTINEL not in prompt and "sealed_labels.py" not in prompt
    # Original attempt preserved.
    assert json.loads((h.out / "attempt-1" / "proposal.json").read_text())["edits"][0]["after"] == WRONG
    assert json.loads((h.out / "attempt-1" / "public.json").read_text())["state"] == "FAIL"
    verified = verify_run(h.out, git=h.git, plan=h.plan, expected_base=h.task.revision, store=h.store, anchor=h.anchor)
    assert verified.ok, verified.errors
    signals = h.signals()
    attempts = [s for s in signals if isinstance(s, AttemptSummary)]
    assert [(a.verification.pass_, a.verification.public, a.verification.independent) for a in attempts] == \
        [(1, "FAIL", "NOT_RUN"), (2, "PASS", "PASS")]
    assert attempts[0].verification.failure_tags == ["boundary"]
    assert attempts[1].candidate_fingerprint == receipt.candidate_identity.tree_sha256
    outcome, = [s for s in signals if isinstance(s, LeafOutcome)]
    assert outcome.final.receipt_digest == receipt.receipt_digest and not outcome.escalation.escalated
    assert outcome.first_pass.public == "FAIL" and outcome.repair.independent == "PASS"
    metrics = leaf_metrics(signals)
    assert metrics["repair"]["rescued"] == 1 and metrics["final"]["accepted"] == 1
    assert metrics_digest(metrics) == metrics_digest(leaf_metrics(h.signals()))


def test_public_pass_sealed_failure_hands_back_without_leaking_sealed_diagnostics(tmp_path):
    h = Harness(tmp_path, [reply(HALF)])
    receipt = h.run(caller="sonnet")
    assert receipt.terminal == "handed_back" and receipt.disposition == "REJECTED"
    assert receipt.escalation_reason == EscalationReason.ACCEPTANCE_FAILED.value
    assert receipt.failed_predicates == ["counter-labels"] and receipt.failure_tags == ["boundary"]
    assert receipt.failed_public_rules == [] and receipt.patch and "item" in receipt.patch
    serialized = (h.out / "receipt.json").read_text(encoding="utf-8")
    assert SENTINEL not in serialized and "sealed_labels.py" not in serialized
    assert SENTINEL in (h.out / "sealed" / "grade.json").read_text(encoding="utf-8")  # owner side only
    assert all(SENTINEL not in p for p in h.generator.prompts)
    assert verify_run(h.out, git=h.git, plan=h.plan, store=h.store, anchor=h.anchor).ok
    outcome, = [s for s in h.signals() if isinstance(s, LeafOutcome)]
    assert outcome.escalation.escalated and outcome.escalation.caller == "sonnet"
    assert outcome.escalation.eventual_outcome == "pending" and outcome.first_pass.independent == "FAIL"
    # The frontier caller later resolves it at higher cost than the matched baseline: negative savings persist.
    baseline = FrontierBaseline(baseline_version=1, task_family="format", matched_on=content_digest(b"match"),
                                expected_frontier_tokens=10_000, expected_frontier_usd=0.30)
    emitter = LeafSignalEmitter(h.store)
    record_resolution(emitter, run_id="leaf-001", caller="sonnet", eventual_outcome="frontier_accepted",
                      frontier_tokens=14_000, frontier_usd=0.42, baseline=baseline, evidence=b"pr-review")
    metrics = leaf_metrics(h.signals())
    assert metrics["counterfactual"]["frontier_tokens_saved"] == -4_000
    assert metrics["counterfactual"]["frontier_usd_saved"] == -0.12
    assert metrics["escalation"] == {"reasons": {"acceptance_failed": 1}, "resolved": {"frontier_accepted": 1}}
    with pytest.raises(ValueError, match="duplicate escalation resolution"):
        record_resolution(emitter, run_id="leaf-001", caller="sonnet", eventual_outcome="abandoned",
                          frontier_tokens=None, frontier_usd=None, baseline=None, evidence=b"again")
    with pytest.raises(ValueError, match="escalated leaf outcome"):
        record_resolution(LeafSignalEmitter(EventStore(tmp_path / "other.jsonl")), run_id="leaf-001", caller="x",
                          eventual_outcome="abandoned", frontier_tokens=None, frontier_usd=None, baseline=None,
                          evidence=b"")


def test_public_failure_twice_exhausts_budget(tmp_path):
    h = Harness(tmp_path, [reply(WRONG), reply('return f"{count} itemzz"')])
    receipt = h.run()
    assert receipt.escalation_reason == "budget_exhausted" and receipt.disposition == "REJECTED"
    assert receipt.usage.attempts == 2 and receipt.failed_public_rules == ["public-singular"]
    assert "public: counter_label(1)" in receipt.public_diagnostics["public-singular"]
    assert "independent_grading" not in receipt.phases
    assert verify_run(h.out, git=h.git, store=h.store, anchor=h.anchor).ok


def test_single_attempt_budget_never_repairs(tmp_path):
    h = Harness(tmp_path, [reply(WRONG), reply(RIGHT)])
    h.task = h.task.model_copy(update={"contract": h.task.contract.model_copy(
        update={"budget": h.task.contract.budget.model_copy(update={"max_attempts": 1})})})
    h.plan = make_plan(h.task)
    receipt = h.run()
    assert receipt.usage.attempts == 1 and receipt.escalation_reason == "budget_exhausted"


@pytest.mark.parametrize(("proposal", "tag"), [
    (reply('print("bypass")', path="checks/sealed_labels.py", before="import sys"), "scope"),
    (reply(RIGHT, before="not present"), "delivery"),
    ("this is not JSON", "delivery"),
    ({"edits": []}, "delivery"),
])
def test_ambiguous_or_out_of_scope_edits_hand_back(tmp_path, proposal, tag):
    h = Harness(tmp_path, [proposal])
    receipt = h.run()
    assert receipt.escalation_reason == "ambiguous_edit" and receipt.disposition == "INCOMPLETE"
    assert receipt.failure_tags == [tag] and receipt.candidate_identity is None
    assert verify_run(h.out, git=h.git, store=h.store, anchor=h.anchor).ok
    attempt, = [s for s in h.signals() if isinstance(s, AttemptSummary)]
    assert attempt.verification.escalated and attempt.verification.failure_tags == [tag]


def test_generator_infrastructure_failure_hands_back(tmp_path):
    h = Harness(tmp_path, [])  # the scripted generator has nothing to say
    receipt = h.run()
    assert receipt.escalation_reason == "infrastructure" and receipt.failure_tags == ["infrastructure"]


@pytest.mark.parametrize(("profile", "hook", "reason"), [
    ("unknown-profile", offline_fixture_hook, "not in the trusted registry"),
    ("offline-fixture", None, "missing admission policy"),
    ("offline-fixture", lambda request: {"admitted": False, "target": "defer"}, "admission refused"),
    ("offline-fixture", lambda request: 1 / 0, "admission hook unavailable"),
])
def test_policy_refusals_hand_back_before_any_attempt(tmp_path, profile, hook, reason):
    h = Harness(tmp_path, [reply(RIGHT)], hook=hook)
    receipt = h.run(profile_id=profile)
    assert receipt.escalation_reason == "policy_refusal" and reason in receipt.detail
    assert receipt.phases == ["admit", "handed_back"] and receipt.usage.attempts == 0
    assert h.generator.prompts == []
    outcome, = h.signals()
    assert isinstance(outcome, LeafOutcome) and outcome.first_pass.public == "NOT_RUN"


def test_live_profile_cannot_run_on_fixture_generator_and_sealed_checker_cannot_be_packed(tmp_path):
    live = TrustedProfile(profile_id="qwen4-local", backend="local-gateway", strategy="resident-mtp2",
                          model_digest=content_digest(b"m"), runtime_digest=content_digest(b"r"),
                          protocol_digest=content_digest(b"p"), max_wall_seconds=600, max_tokens_per_attempt=2048)
    h = Harness(tmp_path, [reply(RIGHT)], registry=ProfileRegistry([OFFLINE_FIXTURE_PROFILE, live]),
                hook=lambda r: {"admitted": True, "remaining_window_seconds": 3600, "slot_owner": r.slot_owner})
    assert h.run(profile_id="qwen4-local").escalation_reason == "policy_refusal"
    h2 = Harness(tmp_path / "second", [reply(RIGHT)])
    h2.task = h2.task.model_copy(update={"core": ["counter.py", "checks/sealed_labels.py"]})
    receipt = h2.run()
    assert receipt.escalation_reason == "policy_refusal" and "sealed" in receipt.detail
    assert h2.generator.prompts == []


def test_stale_revision_hands_back(tmp_path):
    h = Harness(tmp_path, [reply(RIGHT)])
    h.task = h.task.model_copy(update={"revision": "0" * 40})
    receipt = h.run()
    assert receipt.escalation_reason == "stale_candidate" and receipt.usage.attempts == 0


# ---------------------------------------------------------------------------------------------- receipts
def test_mutated_and_stale_receipts_fail_verification(tmp_path):
    h = Harness(tmp_path, [reply(RIGHT)])
    receipt = h.run()
    assert receipt.terminal == "accepted"
    path = h.out / "receipt.json"
    original = path.read_bytes()

    # Mutated receipt: any field change breaks the digest.
    data = json.loads(original)
    data["disposition"] = "REJECTED"
    path.write_text(json.dumps(data))
    result = verify_run(h.out)
    assert not result.ok and "mutated receipt: digest mismatch" in result.errors

    # A forger who reseals a receipt for a different candidate commit still fails identity and history gates.
    other = h.git.commit(h.task.revision, {"counter.py": ("100644", b"x = 1\n")}, tmp_path / "forge.index")
    forged = LeafReceipt.model_validate_json(original).model_copy(update={"candidate_commit": other}).sealed()
    path.write_text(forged.model_dump_json())
    result = verify_run(h.out, git=h.git, store=h.store, anchor=h.anchor)
    assert not result.ok
    assert {"candidate identity does not match receipt bindings", "patch differs from the candidate",
            "receipt is not the recorded leaf outcome"} <= set(result.errors)

    # Stale receipts: the caller's base moved, or the controller's check plan changed.
    path.write_bytes(original)
    assert verify_run(h.out, git=h.git, plan=h.plan, expected_base=h.task.revision, store=h.store, anchor=h.anchor).ok
    moved = h.git.commit(h.task.revision, {"README.md": ("100644", b"new\n")}, tmp_path / "moved.index")
    result = verify_run(h.out, git=h.git, plan=h.plan, expected_base=moved)
    assert "stale receipt: base revision moved" in result.errors
    changed = make_plan(h.task).model_copy(update={"public": []})
    result = verify_run(h.out, git=h.git, plan=changed)
    assert "stale receipt: check plan changed" in result.errors
    assert any(e.startswith("stale candidate") for e in result.errors)

    # The run's task was swapped for another contract after the fact.
    task = json.loads((h.out / "task.json").read_text())
    task["contract"]["objective"] = "Something else"
    (h.out / "task.json").write_text(json.dumps(task))
    assert "stale receipt: contract fingerprint differs from the run's task" in verify_run(h.out).errors


def test_tampered_event_history_fails_receipt_verification(tmp_path):
    h = Harness(tmp_path, [reply(RIGHT)])
    h.run()
    raw = h.events.read_bytes()
    h.events.write_bytes(raw.replace(b'"terminal":"accepted"', b'"terminal":"handed_back"', 1))
    result = verify_run(h.out, git=h.git, store=h.store, anchor=h.anchor)
    assert not result.ok and any(e.startswith("event history rejected") for e in result.errors)


# ---------------------------------------------------------------------------------------------- policy units
def test_admission_fails_closed():
    request = AdmissionRequest(workload="local_inference", run_id="r", profile_id="p", required_seconds=600,
                               slot_owner="leaf", uses_gpu=True)
    ok = {"admitted": True, "target": "anchorage", "remaining_window_seconds": 900, "slot_owner": "leaf"}
    assert admit(request, lambda r: ok).admitted
    for response, reason in [
        (None, "no answer"), ("yes", "no answer"), ({**ok, "admitted": "true"}, "refused"),
        ({**ok, "admitted": 1}, "refused"), ({**ok, "target": "defer"}, "deferred"),
        ({k: v for k, v in ok.items() if k != "remaining_window_seconds"}, "remaining window"),
        ({**ok, "remaining_window_seconds": 120}, "insufficient"), ({**ok, "slot_owner": "other"}, "contention"),
        ({**ok, "remaining_window_seconds": float("nan")}, "canonical"),
    ]:
        decision = admit(request, lambda r, response=response: response)
        assert not decision.admitted and reason in decision.reason, (response, decision.reason)
    assert not admit(request, None).admitted
    assert not admit(request, offline_fixture_hook).admitted  # offline hook never admits live inference


def test_budgets_only_tighten_and_escalation_is_deterministic(tmp_path):
    _, task = make_repo(tmp_path / "repo")
    contract = task.contract.model_copy(update={"budget": task.contract.budget.model_copy(
        update={"wall_seconds": 99_999, "max_attempts": 9, "max_tokens_per_attempt": None})})
    budget = effective_budget(contract, OFFLINE_FIXTURE_PROFILE, output_reserve=2048)
    assert (budget.wall_seconds, budget.max_attempts, budget.max_tokens_per_attempt) == (600, 2, 2048)
    with pytest.raises(PolicyRefusal):
        effective_budget(contract, OFFLINE_FIXTURE_PROFILE, output_reserve=100)
    assert escalation_reason(TerminalFacts(acceptance="ACCEPTED")) is None
    assert escalation_reason(TerminalFacts(acceptance="INCOMPLETE")) is EscalationReason.VERIFIER_UNAVAILABLE
    assert escalation_reason(TerminalFacts()) is EscalationReason.VERIFIER_UNAVAILABLE
    assert escalation_reason(TerminalFacts(policy_refused=True, budget_exhausted=True, acceptance="REJECTED")) \
        is EscalationReason.POLICY_REFUSAL
    assert escalation_reason(TerminalFacts(edit_ambiguous=True, budget_exhausted=True)) is EscalationReason.AMBIGUOUS_EDIT
    assert may_repair(attempt=1, budget=budget, public_state="FAIL", has_public_diagnostics=True, seconds_left=1)
    assert not may_repair(attempt=2, budget=budget, public_state="FAIL", has_public_diagnostics=True, seconds_left=1)
    assert not may_repair(attempt=1, budget=budget, public_state="UNKNOWN", has_public_diagnostics=True, seconds_left=1)
    assert not may_repair(attempt=1, budget=budget, public_state="FAIL", has_public_diagnostics=False, seconds_left=1)
    with pytest.raises(PolicyRefusal):
        builtin_registry().get("qwen4-local")
    with pytest.raises(ValueError):
        TrustedProfile(profile_id="x", backend="local-gateway", model_digest="sha256:abc", runtime_digest="x",
                       protocol_digest="y", max_wall_seconds=1, max_tokens_per_attempt=1)


def test_state_machine_transitions_are_closed():
    reachable = {LeafPhase.ADMIT}
    frontier = [LeafPhase.ADMIT]
    while frontier:
        for nxt in TRANSITIONS[frontier.pop()]:
            if nxt not in reachable:
                reachable.add(nxt)
                frontier.append(nxt)
    assert reachable == set(LeafPhase)
    assert TRANSITIONS[LeafPhase.ACCEPTED] == TRANSITIONS[LeafPhase.HANDED_BACK] == frozenset()
    assert LeafPhase.ACCEPTED in TRANSITIONS[LeafPhase.INDEPENDENT_GRADING]
    assert all(LeafPhase.ACCEPTED not in TRANSITIONS[p] for p in LeafPhase if p is not LeafPhase.INDEPENDENT_GRADING)
    runner = LeafRunner.__new__(LeafRunner)
    runner.phase, runner.phases = LeafPhase.PUBLIC_CHECKS, []
    with pytest.raises(IllegalTransition):
        runner._to(LeafPhase.ACCEPTED)


def test_gateway_generator_refuses_unpinned_bytes(tmp_path):
    server, model = tmp_path / "llama-server.exe", tmp_path / "model.gguf"
    server.write_bytes(b"server")
    model.write_bytes(b"weights")
    profile = TrustedProfile(profile_id="qwen4-local", backend="local-gateway", strategy="resident-mtp2",
                             model_digest=content_digest(b"weights"), runtime_digest=content_digest(b"server"),
                             protocol_digest=content_digest(b"p"), max_wall_seconds=600, max_tokens_per_attempt=2048)
    generator = GatewayGenerator(llama_server=server, model=model)
    generator.preflight(profile)
    model.write_bytes(b"other weights")
    with pytest.raises(PolicyRefusal, match="model"):
        GatewayGenerator(llama_server=server, model=model).preflight(profile)
    with pytest.raises(PolicyRefusal):
        GatewayGenerator(llama_server=server, model=model).preflight(OFFLINE_FIXTURE_PROFILE)


# ---------------------------------------------------------------------------------------------- CLI
def _cli(capsys, argv):
    code = leaf_cli.main([str(a) for a in argv])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_cli_run_and_verify_exit_codes(tmp_path, capsys):
    git, task = make_repo(tmp_path / "repo")
    (tmp_path / "leaf.json").write_text(task.model_dump_json())
    (tmp_path / "checks.json").write_text(make_plan(task).model_dump_json())
    (tmp_path / "good.json").write_text(json.dumps([json.dumps(reply(RIGHT))]))
    (tmp_path / "half.json").write_text(json.dumps([reply(HALF)]))
    events, anchor = tmp_path / "events.jsonl", tmp_path / "anchor.json"
    common = ["--repo", git.repo, "--task", tmp_path / "leaf.json", "--checks", tmp_path / "checks.json",
              "--events", events, "--anchor", anchor]

    code, out = _cli(capsys, ["run", *common, "--profile", "offline-fixture", "--out", tmp_path / "ok",
                              "--fixture-replies", tmp_path / "good.json", "--run-id", "leaf-ok"])
    assert code == leaf_cli.EXIT_ACCEPTED and out["receipt"]["disposition"] == "ACCEPTED"
    verify = ["verify", tmp_path / "ok", "--repo", git.repo, "--checks", tmp_path / "checks.json",
              "--expected-base", task.revision, "--events", events, "--anchor", anchor]
    code, out = _cli(capsys, verify)
    assert code == 0 and out["ok"] is True

    code, out = _cli(capsys, ["run", *common, "--profile", "offline-fixture", "--out", tmp_path / "half",
                              "--fixture-replies", tmp_path / "half.json", "--run-id", "leaf-half"])
    assert code == leaf_cli.EXIT_HANDED_BACK and out["receipt"]["escalation_reason"] == "acceptance_failed"

    code, out = _cli(capsys, ["run", *common, "--profile", "nope", "--out", tmp_path / "refused",
                              "--fixture-replies", tmp_path / "good.json", "--run-id", "leaf-refused"])
    assert code == leaf_cli.EXIT_REFUSED and out["receipt"]["escalation_reason"] == "policy_refusal"

    code, out = _cli(capsys, ["run", *common, "--profile", "offline-fixture", "--out", tmp_path / "nogen"])
    assert code == leaf_cli.EXIT_INVALID and "generator" in out["detail"]

    receipt = tmp_path / "ok" / "receipt.json"
    receipt.write_text(receipt.read_text().replace('"ACCEPTED"', '"REJECTED"', 1))
    code, out = _cli(capsys, verify)
    assert code == leaf_cli.EXIT_VERIFY_FAILED and out["ok"] is False


@pytest.mark.skipif(os.name != "nt", reason="native AppContainer test")
def test_appcontainer_runner_accepts_repaired_candidate(tmp_path):
    h = Harness(tmp_path, [reply(WRONG), reply(RIGHT)], runner=AppContainerCheckRunner())
    receipt = h.run()
    assert receipt.disposition == "ACCEPTED", receipt.detail
    assert verify_run(h.out, git=h.git, plan=h.plan, store=h.store, anchor=h.anchor).ok
