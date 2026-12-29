"""Compile an owner-admitted project into the existing checked local plan protocol."""

from __future__ import annotations

from graphlib import TopologicalSorter
from typing import Annotated, Literal

from pydantic import Field, model_serializer, model_validator

from .contracts import AcceptancePredicate
from .local_design import Design, attach
from .local_git import windows_path
from .local_handoff import Reply, digest, load_record
from .local_review import Clarification, enrich, review
from .local_specified import Admission, Feature, _compile, _documents, _kit, _Strict


class Member(Feature):
    depends_on: list[str]


class Integration(_Strict):
    path: str
    requirements: list[str] = Field(min_length=2)


Case = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]


class Project(_Strict):
    kind: Literal["local-project-v1"]
    revision: str
    features: list[Member] = Field(min_length=2)
    integration: dict[Case, Integration] = Field(min_length=1)

    design: Design | None = None
    clarifications: dict[str, Clarification] | None = None

    @model_serializer(mode="wrap")
    def _record(self, handler):
        # Keep existing unprepared admissions and resume digests byte-compatible.
        record = handler(self)
        if self.design is None:
            record.pop("design", None)
        if self.clarifications is None:
            record.pop("clarifications", None)
        return record

    @property
    def slots(self):
        return {
            f"{m.feature}/{k}": s for m in self.features for k, s in m.slots.items()
        }

    @property
    def checks(self):
        checks = {
            f"{m.feature}/{k}": p for m in self.features for k, p in m.checks.items()
        }
        checks.update({f"@project/{k}": v.path for k, v in self.integration.items()})
        return checks

    def ordered(self):
        members = {m.feature: m for m in self.features}
        if len(members) != len(self.features):
            raise ValueError("duplicate project feature")
        for name, m in members.items():
            windows_path(name)
            if (
                len(set(m.depends_on)) != len(m.depends_on)
                or set(m.depends_on) - members.keys()
            ):
                raise ValueError("unknown or duplicate feature dependency")
        order = TopologicalSorter(
            {k: m.depends_on for k, m in members.items()}
        ).static_order()
        return [members[k] for k in order]

    @model_validator(mode="after")
    def reviewed(self):
        self.ordered()
        if self.design and not self.clarifications:
            raise ValueError("design requires reviewed project clarifications")
        paths = [windows_path(slot.path).casefold() for slot in self.slots.values()]
        _disjoint(self.slots.values())
        checks = [windows_path(p).casefold() for p in self.checks.values()]
        if set(paths) & set(checks) or len(set(checks)) != len(checks):
            raise ValueError(
                "project checks must be distinct and outside all edit slots"
            )
        return self


def _disjoint(slots):
    files = {}
    for slot in slots:
        group = files.setdefault(slot.path.casefold(), [])
        for other in group:
            if (
                other.path != slot.path
                or other.kind != "lines"
                or slot.kind != "lines"
                or not (slot.end < other.start or other.end < slot.start)
            ):
                raise ValueError(
                    "shared project files require disjoint line slots with identical path spelling"
                )
        group.append(slot)


class ProjectReply(Reply):
    retry_from: str | None = None


def read_admission(path):
    raw = load_record(path)
    cls = Project if isinstance(raw, dict) and "kind" in raw else Admission
    return cls.model_validate(raw)


def _append(queue, tasks, member, outputs, prior):
    """Expose only declared direct dependency outputs. Retest all prior cases."""
    prefix = member.feature + "/"
    parents = [path for name in member.depends_on for path in outputs[name]]
    outputs[member.feature] = [slot.path for slot in member.slots.values()]
    for key, task in tasks.items():
        task.core = list(dict.fromkeys([*task.core, *parents]))
        contract = task.contract
        contract.contract_id = prefix + key
        scoped = [
            check.model_copy(
                update={
                    "predicate_id": prefix + check.predicate_id,
                    "description": "Preserve " + prefix + check.predicate_id,
                }
            )
            for check in contract.success_predicates
        ]
        contract.success_predicates = prior + scoped
        queue[prefix + key] = task
    return queue[next(reversed(queue))].contract.success_predicates


def _integrate(project, queue, cases, traces, hashes):
    last = next(reversed(queue))
    covered = set()
    for name, check in project.integration.items():
        refs = check.requirements
        features = {r.partition("#")[0] for r in refs}
        if (
            len(features) < 2
            or len(set(refs)) != len(refs)
            or set(refs) - hashes.keys()
        ):
            raise ValueError(
                "integration requires known requirements from multiple features"
            )
        covered.update(features)
        case = "@project/" + name
        cases[case] = {"requirements": sorted(refs)}
        traces[last]["cases"].append(case)
        queue[last].contract.success_predicates.append(
            AcceptancePredicate(
                predicate_id=case,
                kind="test",
                description="Verify " + case,
                command=["python", check.path],
            )
        )
    if covered != {m.feature for m in project.features}:
        raise ValueError("integration checks must cover every admitted feature")


def _public_seeds(project, leaves):
    seeds = {}
    for key, leaf in leaves.items():
        examples = list(leaf.behavior.examples) if leaf.behavior else []
        if note := (project.clarifications or {}).get(key):
            examples.extend(e for e in note.examples if e.case in leaf.tests)
        if project.design and (plan := project.design.tasks.get(key)) and plan.operation:
            examples.extend(plan.operation.boundaries)
        seeds[key] = examples
    return seeds


def _check_counts(project, public):
    from .local_order import _examples

    for key, plan in project.design.tasks.items():
        if not plan.rules or not plan.rules.one_per:
            continue
        source = None
        if plan.rules.one_per == "source":
            if not plan.operation or not plan.operation.source:
                raise ValueError("one per source requires a source operation")
            source = plan.operation.source
        for suite in (public, project.design.task_checks, project.design.adversarial):
            if not suite:
                continue
            groups = {repr(args): value for _, args, value in _examples(suite.get(source, []))}
            for _, args, expected in _examples(suite.get(key, [])):
                items = groups.get(repr(args)) if source else next(iter(args), None)
                if (not isinstance(items, (list, tuple)) or not isinstance(expected, (list, tuple))
                        or len(items) != len(expected)):
                    raise ValueError(f"{key} requires aligned examples with the declared output count")


def _assess(root, project, queue, leaves, report, suggest_boundaries):
    assessment = review(root, project, queue, leaves)
    if report is not None:
        report.update(assessment)
        if suggest_boundaries is not None:
            from .local_boundaries import suggest

            seeds = _public_seeds(project, leaves)
            report["boundary_review"] = suggest(seeds, suggest_boundaries)
    elif assessment["findings"]:
        raise ValueError(
            f"unresolved preparation findings: {assessment['findings']}"
        )
    return assessment


def compile_project(root, project, kit, *, report=None, suggest_boundaries=None, final_checks=None, task_checks=None):
    leaves = {}
    queue, outputs, cases, traces, hashes = {}, {}, {}, {}, {}
    order, prior = [], []
    gaps, layout, _ = _kit(kit)
    reviewed = layout.check_layout(root)["features"]
    for member in project.ordered():
        name = member.feature
        binding = Admission(
            revision=project.revision, **member.model_dump(exclude={"depends_on"})
        )
        gaps, graph, texts, requirements, links, plan, tasks = _documents(
            root, binding, kit, reviewed=reviewed
        )
        local = _compile(binding, graph, requirements, links, plan, tasks)
        prior = _append(queue, local, member, outputs, prior)
        order.append(name)
        hashes.update(texts)
        for case, refs in links.items():
            cases[f"{name}/{case}"] = {
                "requirements": sorted(f"{name}#{r}" for r in refs)
            }
        for key, leaf in graph.tasks.items():
            leaves[f"{name}/{key}"] = leaf
            traces[f"{name}/{key}"] = {"cases": [f"{name}/{c}" for c in leaf.tests]}
    _integrate(project, queue, cases, traces, hashes)
    if report is not None or project.clarifications is not None:
        assessment = _assess(root, project, queue, leaves, report, suggest_boundaries)
        if not assessment["findings"]:
            enrich(project, queue, leaves)
            if project.design:
                attach(project, queue, leaves, cases, traces, root)
                from .local_scaffold_review import review_scaffolds

                public = _public_seeds(project, leaves)
                _check_counts(project, public)
                scaffolds = review_scaffolds(project, queue, public)
                if report is not None:
                    from .local_order import order_warnings

                    if scaffolds:
                        report["scaffolds"] = scaffolds
                    warnings = order_warnings(project.design.tasks, public)
                    if warnings:
                        report["order_warnings"] = warnings
                _private_checks(project, queue, final_checks, task_checks)
    return gaps, queue, hashes, {"features": order, "cases": cases, "tasks": traces}


def _private_checks(project, queue, final_checks, task_checks):
    from .local_adversarial import compile_checks

    for early, suite, dest in (
        (False, project.design.adversarial, final_checks),
        (True, project.design.task_checks, task_checks),
    ):
        if suite is not None:
            scripts = compile_checks(project, queue, early=early)
            if dest is not None:
                dest.update(scripts)


def _required_cases(project):
    required = dict.fromkeys(project.checks, "pass")
    if project.design:
        required.update({"@public/" + key: "pass" for key in project.slots})
        required.update({"@checkpoint/" + key: "pass" for key in project.design.checkpoints})
    return required


def project_receipt(out, summary):
    """Bind the final combined observations to their exact source and admission."""
    project = read_admission(out / "admission.json")
    if (
        not isinstance(project, Project)
        or digest(project.model_dump(mode="json")) != summary["admission"]
    ):
        raise ValueError("project admission changed")
    last = summary["last_task"]
    if last not in project.slots or set(summary["completed"]) != project.slots.keys():
        raise ValueError("incomplete project task coverage")
    revision = summary["candidate_commit"]
    folder = out / last
    evidence = load_record(folder / "evidence.json")
    gaps = load_record(folder / "gaps.json")
    results = evidence["results"]
    required = _required_cases(project)
    if (
        revision != evidence["revision"]
        or revision != gaps["revision"]
        or revision != results["revision"]
        or gaps["gaps"]
        or results["cases"] != required
        or evidence["cases"].keys() != required.keys()
    ):
        raise ValueError("project acceptance requires complete matching evidence")
    private = {}
    if project.design and project.design.adversarial is not None:
        from .local_adversarial import receipt

        private = receipt(out, project, summary)
    return {
        **private,
        "revision": revision,
        "checks_passed": len(required),
        "requirements": len(gaps["requirements"]),
        "validators_sha256": digest(load_record(out / "validators.json")),
        "evidence_sha256": digest(evidence),
        "report_sha256": digest(gaps),
    }
