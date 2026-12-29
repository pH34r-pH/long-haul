"""Exercise cross-feature ordering, cumulative acceptance and supervisor replay."""

import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest

from long_haul import local_cli, local_job
from long_haul.local_chat import Conversation
from long_haul.work import local_specified as sd
from long_haul.work.local_git import LocalGit
from long_haul.work.local_handoff import Review, digest
from long_haul.work.local_project import (
    Project,
    ProjectReply,
    compile_project,
    read_admission,
)

FIXTURES = Path(__file__).parent / "fixtures"
KIT = os.environ.get("SPECIFIED_DEVELOPMENT_KIT")
ORDER = [
    f"{name}/T00{i}" for name in ["capture", "dependencies", "agenda"] for i in [1, 2]
]


@pytest.fixture
def project():
    return read_admission(FIXTURES / "project-admission.json")


def test_order_and_namespaces(project):
    assert [m.feature for m in project.ordered()] == [
        "capture",
        "dependencies",
        "agenda",
    ]
    assert set(project.slots) == set(ORDER)
    assert project.checks["@project/flow"] == "check_flow.py"
    assert isinstance(
        read_admission(FIXTURES / "specified-admission.json"), sd.Admission
    )


@pytest.mark.parametrize(
    "defect",
    [
        "cycle",
        "missing",
        "duplicate",
        "twice",
        "overlap",
        "protection",
        "alias",
        "check",
        "reserved",
        "no_gate",
    ],
)
def test_bad_project_rejected_at_admission(project, defect):
    raw = project.model_dump()
    agenda, capture, deps = raw["features"]
    if defect == "cycle":
        capture["depends_on"] = ["agenda"]
    elif defect == "missing":
        capture["depends_on"] = ["missing"]
    elif defect == "duplicate":
        agenda["depends_on"] *= 2
    elif defect == "twice":
        deps["feature"] = "capture"
    elif defect == "overlap":
        capture["slots"]["T001"]["path"] = "Ready.py"
    elif defect == "protection":
        capture["checks"]["CASE-001"] = "agenda.py"
    elif defect == "alias":
        raw["integration"]["flow"]["path"] = "READY.py"
    elif defect == "check":
        deps["checks"]["CASE-001"] = "CHECK_FLOW.py"
    elif defect == "reserved":
        agenda["feature"] = "con"
    else:
        raw["integration"] = {}
    with pytest.raises(ValueError):
        Project.model_validate(raw)


@pytest.mark.skipif(not KIT, reason="Needs trusted Specified Development validators")
def test_unified_contract_has_all_cases_and_only_direct_inputs(project):
    _, queue, hashes, trace = compile_project(FIXTURES / "project", project, Path(KIT))
    assert list(queue) == ORDER
    assert len(hashes) == 9
    assert queue["dependencies/T001"].core == ["ready.py"]
    final = queue["agenda/T002"]
    assert set(final.core) == {
        "agenda.py",
        "select_today.py",
        "normalize.py",
        "collect.py",
        "ready.py",
        "eligible.py",
    }
    assert [len(t.contract.success_predicates) for t in queue.values()] == [
        1,
        2,
        3,
        4,
        5,
        7,
    ]
    assert set(trace["cases"]) == {
        c.predicate_id for c in final.contract.success_predicates
    }
    assert trace["tasks"]["agenda/T002"]["cases"] == [
        "agenda/CASE-002",
        "@project/flow",
    ]


@pytest.mark.skipif(not KIT, reason="Needs trusted Specified Development validators")
@pytest.mark.parametrize(
    "refs",
    [
        ["capture#FR-001", "agenda#FR-009"],
        ["agenda#FR-001", "agenda#FR-002"],
        ["agenda#FR-001", "capture#FR-002"],
    ],
)
def test_incomplete_integration_coverage(project, refs):
    project.integration["flow"].requirements = refs
    with pytest.raises(ValueError, match="integration"):
        compile_project(FIXTURES / "project", project, Path(KIT))


SOLUTIONS = [
    "return ' '.join((title or '').split())",
    "out = {}\nfor k,t in records:\n    if normalize(t): out.setdefault(k,normalize(t))\nreturn list(out.items())",
    "return key not in done and set(needs.get(key, [])) <= done",
    "return [k for k in dict.fromkeys(keys) if ready(k, needs, done)]",
    "return [(k,t) for k,t in collect(records) if eligible([k], needs, done)][:max(0,limit)]",
    "return '\\n'.join(f'{i}. {t}' for i,(_,t) in enumerate(select_today(records,needs,done,limit),1)) or 'Clear'",
]


@pytest.mark.skipif(
    not KIT or os.name != "nt" or not shutil.which("git"),
    reason="Needs Windows, Git and trusted kit",
)
def test_integration_catches_unit_passing_bug_and_rewinds(project, tmp_path, scripted_session):
    root = tmp_path / "repo"
    shutil.copytree(FIXTURES / "project", root)
    git = LocalGit(root)
    git.run("init", "--quiet", "--template=")
    git.run("add", "--", ".")
    git.run("commit", "-qm", "Test project")
    project.revision = git.run("rev-parse", "HEAD").decode().strip()
    # Unit examples miss a zero limit on a nonempty queue. The independent flow includes it.
    broken = SOLUTIONS.copy()
    broken[4] = "if limit == 0: limit = 1\n" + broken[4]
    replies = iter(broken + SOLUTIONS[4:])
    session, prompts = scripted_session(replies)

    def run(name, **kwargs):
        dest = tmp_path / name
        dest.mkdir()
        return sd.run_plan(
            git,
            project,
            dest,
            kit=Path(KIT),
            session_factory=session,
            audience="agent",
            **kwargs,
        )

    failed = run("failed")
    request = failed["escalation"]
    assert request["failed_cases"] == ["@project/flow"]
    assert failed["completed"] == ORDER[:-1]
    assert failed["pending"] == ORDER[-1:]
    prior = tmp_path / "failed"
    chat = Conversation(git, tmp_path, session, binding=project, kit=Path(KIT))
    assert "project (6 tasks)" in chat.status()
    chat.pending = Review.model_validate(request)
    assert (
        chat._reply("Retry from agenda/T001, zero should be empty.").retry_from
        == ORDER[4]
    )
    reply = ProjectReply(
        request_id=request["request_id"],
        guidance="Zero means no items.",
        retry_from=ORDER[4],
    )
    with pytest.raises(ValueError, match="retry_from"):
        run(
            "invalid",
            resume=prior,
            reply=reply.model_copy(update={"retry_from": "../other"}),
        )
    result = run("continued", resume=prior, reply=reply)
    assert len(prompts) == 8 and "Zero means no items." in prompts[6]
    assert all(
        "check_flow.py" not in p and "check_select_today.py" not in p for p in prompts
    )
    assert result["completed"] == ORDER and result["pending"] == result["gaps"] == []
    assert result["disposition"] == "ACCEPTED"
    final = tmp_path / "continued/agenda/T002"
    evidence = json.loads((final / "evidence.json").read_bytes())
    assert evidence["revision"] == result["candidate_commit"]
    assert evidence["results"]["cases"] == dict.fromkeys(project.checks, "pass")
    assert git.run("rev-parse", "HEAD").decode().strip() == project.revision

    _check_project_receipt(tmp_path, result, evidence, final)


def _check_project_receipt(tmp_path, result, evidence, final):
    job = tmp_path / "receipt"
    job.mkdir()
    run_dir = job / "run"
    final_dir = run_dir / ORDER[-1]
    final_dir.mkdir(parents=True)
    for filename in ("plan-result.json", "admission.json", "validators.json"):
        shutil.copyfile(tmp_path / "continued" / filename, run_dir / filename)
    for filename in ("evidence.json", "gaps.json"):
        shutil.copyfile(final / filename, final_dir / filename)
    local_job._publish(job / "job.json", {"job_id": "job"})
    local_job._publish(
        job / "finished.json",
        {"job_id": "job", "exit_code": 0, "result_sha256": digest(result)},
    )
    assert local_job.wait(job, 0)[1]["result"]["verification"]["checks_passed"] == 7
    evidence["results"]["cases"]["@project/flow"] = "fail"
    local_job._publish(final_dir / "evidence.json", evidence)
    with pytest.raises(ValueError, match="matching evidence"):
        local_job.wait(job, 0)


def test_count_only_project_progress(tmp_path, monkeypatch):
    job = tmp_path
    (job / "run").mkdir()
    local_job._publish(job / "job.json", {"job_id": "job", "pid": 1, "created": 2})
    monkeypatch.setattr(local_job, "_wait_for_pid", lambda *args: False)
    record = job / "run/plan-result.json"
    record.write_text("{")
    assert "progress" not in local_job.wait(job, 0)[1]
    local_job._publish(
        record,
        {
            "kind": "local-project-v1",
            "completed": ORDER[:3],
            "pending": ORDER[3:],
            "features": ["capture", "dependencies", "agenda"],
            "error": "private",
        },
    )
    code, status = local_job.wait(job, 0)
    assert code == 3 and status["state"] == "RUNNING"
    assert status["progress"] == {
        "completed_tasks": 3,
        "total_tasks": 6,
        "completed_features": 1,
        "total_features": 3,
    }
    assert "private" not in str(status) and "capture" not in str(status)


def test_project_lease_lazy_shared_and_released(tmp_path):
    events = []

    class Model:
        pass

    @contextmanager
    def factory(out, deadline):
        events.append(("opened", deadline))
        try:
            yield Model()
        finally:
            events.append("closed")

    with local_cli._project_session(factory, tmp_path) as session:
        assert not events
    assert not events
    with (
        pytest.raises(RuntimeError, match="interrupt"),
        local_cli._project_session(factory, tmp_path) as session,
    ):
        with session(None, 1) as first:
            assert first.deadline == 1
        with session(None, 2) as second:
            assert first is second and second.deadline == 2
            raise RuntimeError("interrupt")
    assert events == [("opened", 1), "closed"]


@pytest.mark.skipif(not KIT or os.name != "nt", reason="Needs Windows and trusted kit")
@pytest.mark.parametrize("early", [False, True])
def test_independent_gate_rewinds_then_rechecks_and_binds_receipt(project, tmp_path, scripted_session, early):
    from long_haul.work.local_handoff import load_record
    from long_haul.work.local_supervision import _review

    git, binding, details = _gate_setup(project, tmp_path, early)
    incorrect = SOLUTIONS.copy()
    incorrect[3] = "if keys == ['SENT' + 'INEL']: return []\n" + SOLUTIONS[3]
    replies = iter(incorrect[:4 if early else 6] + SOLUTIONS[3:])
    session, prompts = scripted_session(replies)

    def run(folder, **kwargs):
        folder.mkdir()
        return sd.run_plan(
            git, binding, folder, kit=Path(KIT), session_factory=session,
            record_review_inputs=True, **kwargs,
        )

    prior = tmp_path / "first"
    failed = run(prior)
    assert failed["disposition"] == "REJECTED" and "verification" not in failed
    assert failed["completed"] == ORDER[:3]
    if not early:
        assert failed["gaps"] == []
    request = failed["escalation"]
    if early:
        assert request["failed_cases"] == ["@task/dependencies/T002"]
        assert request["reason"] == "task_review"
        assert request["brief"]["signature"] == details[ORDER[3]]["signature"]
        assert not (prior / ORDER[4]).exists() and not (prior / "adversarial.json").exists()
    else:
        assert request["failed_cases"] == ["@adversarial/dependencies/T002"]
    assert _review(prior, failed, binding, ("neutral",)) is None
    assert "SENTINEL" not in json.dumps(failed) + (prior / "review-inputs.json").read_text()
    reply = ProjectReply(request_id=request["request_id"], guidance="Revisit the eligibility filter.")
    folder = tmp_path / "run"
    result = run(folder, resume=prior, reply=reply)
    assert len(prompts) == (7 if early else 9)
    assert all("SENTINEL" not in p and "RESERVE" not in p for p in prompts)
    assert result["disposition"] == "ACCEPTED"
    assert result["verification"]["adversarial_examples"] == 6
    local_job._publish(tmp_path / "job.json", {"job_id": "job"})
    local_job._publish(
        tmp_path / "finished.json",
        {"job_id": "job", "exit_code": 0, "result_sha256": digest(result)},
    )
    assert local_job.wait(tmp_path, 0)[0] == 0
    if early:
        _check_private_evidence(tmp_path, folder, result)
    path = folder / "adversarial.json"
    receipt = load_record(path)
    for change in ({"revision": failed["candidate_commit"]}, {"results": {}},
                   {"results": dict.fromkeys(ORDER, "UNKNOWN")}):
        local_job._publish(path, {**receipt, **change})
        with pytest.raises(ValueError, match="adversarial evidence"):
            local_job.wait(tmp_path, 0)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        local_job.wait(tmp_path, 0)


def _check_private_evidence(tmp_path, folder, result):
    from long_haul.work.local_handoff import load_record

    assert result["verification"]["task_examples"] == 6
    path = folder / ORDER[1] / "task-check.json"
    original = load_record(path)
    for change in ({"revision": "other"}, {"state": "UNKNOWN"}, {"task": ORDER[2]}):
        local_job._publish(path, {**original, **change})
        with pytest.raises(ValueError, match="task evidence"):
            local_job.wait(tmp_path, 0)
    local_job._publish(path, original)


def _gate_setup(project, tmp_path, early):
    from long_haul.work.local_handoff import load_record

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURES / "project", repo)
    git = LocalGit(repo)
    git.run("init", "--quiet", "--template=")
    git.run("add", ".")
    git.run("commit", "-qm", "Example")
    design = load_record(FIXTURES / "project-design.json")
    details = load_record(FIXTURES / "project-clarifications.json")
    private = [
        ("'SENTINEL'", "'SENTINEL'"),
        ("[('SENTINEL', None)]", "[]"),
        ("'SENTINEL', {}, set()", "True"),
        ("['SENTINEL'], {}, set()", "['SENTINEL']"),
        ("[('SENTINEL', None)], {}, set(), 1", "[]"),
        ("[('SENTINEL', None)], {}, set(), 1", "'Clear'"),
    ]
    design["adversarial"] = {
        k: [{"case": details[k]["examples"][0]["case"], "given": given, "expected": expected}]
        for k, (given, expected) in zip(ORDER, private)
    }
    if early:
        design["task_checks"] = design["adversarial"]
        design["adversarial"] = json.loads(json.dumps(design["task_checks"]).replace("SENTINEL", "RESERVE"))
    data = project.model_dump()
    data.update(revision=git.run("rev-parse", "HEAD").decode().strip(), design=design, clarifications=details)
    binding = Project.model_validate(data)
    return git, binding, details


@pytest.mark.skipif(not KIT or os.name != "nt", reason="Needs Windows and trusted kit")
@pytest.mark.parametrize("policy", ["compare", "adaptive"])
def test_project_keeps_verified_repair(project, tmp_path, scripted_session, policy):
    from long_haul.work.local_handoff import load_record

    git, binding, _ = _gate_setup(project, tmp_path, True)
    key = ORDER[0]
    binding.design.tasks[key].candidates = policy
    binding.ordered()[0].budget.max_attempts = 3
    challenger = ["return 'wrong'"] if policy == "compare" else []
    session, prompts = scripted_session(iter(["return 'bad'", SOLUTIONS[0], *challenger, *SOLUTIONS[1:]]))
    dest = tmp_path / "compare"
    dest.mkdir()
    summary = sd.run_plan(git, binding, dest, kit=Path(KIT), session_factory=session, audience="agent")
    assert summary["disposition"] == "ACCEPTED"
    result = load_record(dest / key / "result.json")
    assert result["selection"]["winner"] == 2
    if policy == "compare":
        assert result["attempts"][-1]["evaluation"]["disposition"] == "REJECTED"
        assert prompts[0] == prompts[2]
    else:
        assert len(result["attempts"]) == 2 and not (dest / key / "attempt-3").exists()
    usage = load_record(dest / "usage.json")
    assert usage["disposition"] == "ACCEPTED"
    assert usage["calls"] == len(prompts) == 7 + len(challenger)
    assert usage["generated_tokens"] == 12 * len(prompts)
    assert load_record(dest / key / "usage.json")["calls"] == 2 + len(challenger)
    assert result["attempts"][1]["commit"] == load_record(dest / ORDER[1] / "result.json")["base_commit"]
    assert load_record(dest / key / "task-check.json")["revision"] == result["candidate_commit"]
    assert "counterexample" in prompts[1]
    assert all("SENTINEL" not in p and "RESERVE" not in p for p in prompts)
