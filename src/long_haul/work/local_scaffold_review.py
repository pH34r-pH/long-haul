"""Infer only uniquely witnessed choices from public examples. No candidate execution."""

from dataclasses import dataclass
from itertools import chain

from .local_order import _examples


def _traversal(groups, traversal):
    if traversal == "by_group":
        return list(chain.from_iterable(groups))
    rows = [(depth, item) for group in groups for depth, item in enumerate(group)]
    return [item for _, item in sorted(rows, key=lambda pair: pair[0])]


def _chunks(groups, width, layout):
    half = width // 2
    for index, group in enumerate(groups):
        for start in range(0, len(group), width):
            if layout == "consecutive":
                block = group[start : start + width]
            else:
                left = start // 2
                right = len(group) - left
                block = group[left : left + half] + group[right - half : right]
            yield index, block


def _block_options(scaffold, samples, layout):
    options = scaffold.choices()
    del options["layout"]
    width = scaffold.width
    for groups, expected in samples:
        if (
            any(len(group) % width for group in groups)
            or sum(map(len, groups)) != len(expected) * width
        ):
            return None
        for (index, block), row in zip(_chunks(groups, width, layout), expected):
            if not isinstance(row, tuple) or len(row) != width + 1:
                return None
            values = {"zero_based": index, "one_based": index + 1}
            for i in range(width // 2):
                values[f"left_{i + 1}"] = block[i]
                values[f"right_{i + 1}"] = block[-1 - i]
            for field, value in zip(options, row):
                options[field] = [
                    name for name in options[field] if repr(values[name]) == repr(value)
                ]
                if not options[field]:
                    return None
    return options


@dataclass(frozen=True)
class Solution:
    state: str
    branches: tuple[dict[str, list[str]], ...] = ()

    @property
    def answer(self):
        if self.state == "unique":
            return {k: v[0] for k, v in self.branches[0].items()}

    def choices(self):
        return {
            k: list(dict.fromkeys(v for branch in self.branches for v in branch[k]))
            for k in self.branches[0]
        }

    def permits(self, answer):
        return any(
            all(answer.get(k) in values for k, values in branch.items())
            for branch in self.branches
        )


def solve(scaffold, source, target):
    """Keep layout-specific field constraints without expanding the product."""
    outputs = {repr(args): value for _, args, value in _examples(source)}
    samples = []
    incomplete = False
    for _, args, result in _examples(target):
        if repr(args) not in outputs:
            incomplete = True
            continue
        groups = outputs[repr(args)]
        if (
            not isinstance(groups, list)
            or not isinstance(result, list)
            or not all(isinstance(group, list) for group in groups)
        ):
            return Solution("inconsistent")
        samples.append((groups, result))

    branches = []
    if scaffold.width == 1:
        for name in scaffold.choices()["traversal"]:
            if all(
                repr(_traversal(groups, name)) == repr(result)
                for groups, result in samples
            ):
                branches.append({"traversal": [name]})
    else:
        for layout in scaffold.choices()["layout"]:
            if options := _block_options(scaffold, samples, layout):
                branches.append({"layout": [layout], **options})
    if not branches:
        return Solution("inconsistent")
    if incomplete or not samples:
        return Solution("incomplete", tuple(branches))
    unique = len(branches) == 1 and all(len(v) == 1 for v in branches[0].values())
    return Solution("unique" if unique else "ambiguous", tuple(branches))


def suggest(scaffold, source, target):
    return solve(scaffold, source, target).answer


def review_scaffolds(project, queue, public):
    report = {}
    for key, task in queue.items():
        if scaffold := task._scaffold:
            source = project.design.tasks[key].operation.source
            solution = solve(scaffold, public[source], public[key])
            task._solution = solution
            report[key] = {
                "instructions": scaffold.instructions(),
                "choices": scaffold.choices(),
                "resolution": solution.state,
            }
            if solution.answer:
                report[key]["suggested_answer"] = solution.answer
    return report
