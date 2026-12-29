"""Infer only uniquely witnessed choices from public examples. No candidate execution."""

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


def suggest(scaffold, source, target):
    """Intersect allowed values per field, without enumerating their Cartesian product."""
    outputs = {repr(args): value for _, args, value in _examples(source)}
    samples = []
    for _, args, result in _examples(target):
        groups = outputs.get(repr(args))
        if (
            not isinstance(groups, list)
            or not isinstance(result, list)
            or not all(isinstance(group, list) for group in groups)
        ):
            return None
        samples.append((groups, result))

    answers = []
    if scaffold.width == 1:
        for name in scaffold.choices()["traversal"]:
            if all(
                repr(_traversal(groups, name)) == repr(result)
                for groups, result in samples
            ):
                answers.append({"traversal": name})
    else:
        for layout in scaffold.choices()["layout"]:
            if options := _block_options(scaffold, samples, layout):
                if any(len(values) != 1 for values in options.values()):
                    return None
                answers.append(
                    {
                        "layout": layout,
                        **{key: values[0] for key, values in options.items()},
                    }
                )
    return answers[0] if len(answers) == 1 else None


def review_scaffolds(project, queue, public):
    report = {}
    for key, task in queue.items():
        if scaffold := task._scaffold:
            source = project.design.tasks[key].operation.source
            report[key] = {
                "instructions": scaffold.instructions(),
                "choices": scaffold.choices(),
            }
            if match := suggest(scaffold, public[source], public[key]):
                report[key]["suggested_answer"] = match
    return report
