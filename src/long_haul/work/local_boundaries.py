"""Propose literal inputs for owner review. No project imports or oracle calls."""

import ast
from collections import defaultdict

from pydantic import Field

from .local_handoff import Text, _Record, digest


class Candidate(_Record):
    case: Text
    given: Text
    expected: Text | None
    reason: Text


class Worksheet(_Record):
    admission_sha256: Text
    revision: Text
    generator: Text
    limit: int = Field(ge=1, le=8)
    tasks: dict[str, list[Candidate]]


def approve(project, answers):
    """Treat answers as new owner input. Revalidate the complete amended design."""
    sheet = Worksheet.model_validate(answers)
    raw = project.model_dump(mode="json")
    if sheet.revision != project.revision or sheet.admission_sha256 != digest(raw):
        raise ValueError("boundary worksheet does not match this admission")
    approved = 0
    for key, cases in sheet.tasks.items():
        if key not in project.slots or len(cases) > sheet.limit:
            raise ValueError("unknown task or too many boundary candidates")
        for case in cases:
            if case.expected is None:
                continue
            plan = project.design and project.design.tasks.get(key)
            if plan and plan.operation:
                rows = raw["design"]["tasks"][key]["operation"]["boundaries"]
            elif plan and plan.rules and key in (project.clarifications or {}):
                rows = raw["clarifications"][key]["examples"]
            else:
                raise ValueError(
                    f"approved boundaries require an operation or output rules for {key}"
                )
            if any(row["given"] == case.given for row in rows):
                raise ValueError(f"duplicate boundary input for {key}")
            rows.append(case.model_dump(exclude={"reason"}))
            approved += 1
    if not approved:
        raise ValueError("worksheet has no approved examples")
    return type(project).model_validate(raw)


def _sites(value, path):
    if isinstance(value, (str, int, list, dict)):
        yield path, value
    if len(path) < 6 and isinstance(value, (list, tuple, dict)):
        entries = value.items() if isinstance(value, dict) else enumerate(value)
        for index, child in entries:
            yield from _sites(child, (*path, index))


def _replace(value, path, replacement):
    if not path:
        return replacement
    key, *tail = path
    result = value.copy() if isinstance(value, dict) else list(value)
    result[key] = _replace(value[key], tail, replacement)
    return tuple(result) if isinstance(value, tuple) else result


def _blank_pairs(rows):
    # Equal records except for one label expose truthiness and tie-breaking mistakes.
    for row in rows[:8]:
        if isinstance(row, tuple):
            for i, item in enumerate(row[:8]):
                if isinstance(item, str) and item:
                    yield [(*row[:i], "", *row[i + 1 :]), row]


def _text_probes(text):
    """Keep a valid prefix while changing one internal character or delimiter."""
    if "\n\n" in text:
        yield "spaced blank line", text.replace("\n\n", "\n \n", 1)
    pos = text.rfind("/")
    if 0 < pos < len(text) - 1:
        yield "embedded backslash", text[:pos] + "\\" + text[pos + 1 :]
    if text.isascii():
        for name, test, replacement in (
            ("non-ASCII letter after prefix", str.isalpha, "é"),
            ("non-ASCII digit after prefix", str.isdigit, "٢"),
        ):
            for i, char in enumerate(text[1:], 1):
                if test(char):
                    yield name, text[:i] + replacement + text[i + 1 :]
                    break


def _variant(st, value):
    if type(value) is bool:
        return st.just(not value)
    if type(value) is int:
        return st.one_of(
            st.sampled_from([0, -1, 1, value - 1, value + 1]),
            st.integers(min_value=-10, max_value=10),
        )
    if isinstance(value, str):
        return st.text(alphabet=" aZ0é", max_size=3)
    if isinstance(value, dict):
        return st.fixed_dictionaries(
            {}, optional={k: st.just(v) for k, v in value.items()}
        )
    return st.lists(st.sampled_from(value), max_size=min(5, len(value) + 1))


def _candidates(h, examples, limit):
    st = h.strategies
    known = set()
    sites = []
    for example in examples:
        try:
            args = ast.literal_eval(example.given)
            if type(args) is not tuple:
                args = (args,)
            # Exclude non-finite values and unordered set representations.
            if any(isinstance(n, ast.Set) for n in ast.walk(ast.parse(repr(args)))):
                continue
            ast.literal_eval(repr(args))
        except (SyntaxError, TypeError, ValueError, RecursionError, OverflowError):
            continue
        known.add(repr(args))
        for i, arg in enumerate(args):
            for path, value in _sites(arg, (i,)):
                if isinstance(value, (list, dict)) and not value:
                    continue
                if len(sites) < 128:
                    sites.append((example.case, args, path, value))
    if not sites:
        return []
    groups = defaultdict(list)

    for case, args, path, value in sites:
        if isinstance(value, str):
            for reason, changed in _text_probes(value):
                given = repr(_replace(args, path, changed))
                if given not in known and len(given) <= 1024:
                    known.add(given)
                    groups[reason].append(
                        {
                            "case": case,
                            "given": given,
                            "expected": None,
                            "reason": reason,
                        }
                    )

    @h.settings(
        max_examples=64,
        database=None,
        derandomize=True,
        deadline=None,
        phases=(h.Phase.generate,),
    )
    @h.given(st.data())
    def collect(data):
        case, args, path, value = data.draw(st.sampled_from(sites))
        pairs = list(_blank_pairs(value)) if isinstance(value, list) else []
        paired = bool(pairs) and not data.draw(st.booleans())
        new = data.draw(st.sampled_from(pairs) if paired else _variant(st, value))
        given = repr(_replace(args, path, new))
        if given in known or len(given) > 1024:
            return
        known.add(given)
        reason = type(value).__name__
        if paired:
            reason = "blank first"
        elif new == "":
            reason = "empty text"
        elif isinstance(new, list) and len(set(map(repr, new))) < len(new):
            reason = "duplicate rows"
        groups[reason].append(
            {"case": case, "given": given, "expected": None, "reason": reason}
        )

    collect()
    # Cover distinct risks before taking a second example from the same family.
    order = [
        "blank first",
        "duplicate rows",
        "int",
        "spaced blank line",
        "embedded backslash",
        "non-ASCII letter after prefix",
        "non-ASCII digit after prefix",
        "empty text",
        "list",
        "str",
        "dict",
        "bool",
    ]
    return [groups[k][i] for i in range(limit) for k in order if i < len(groups[k])][
        :limit
    ]


def suggest(tasks, limit):
    if type(limit) is not int or not 1 <= limit <= 8:
        raise ValueError("suggest one to eight inputs per task")
    try:
        import hypothesis
        import hypothesis.strategies
    except ImportError as exc:
        raise ValueError("install long-haul[review] for boundary generation") from exc
    return {
        "generator": f"hypothesis/{hypothesis.__version__}",
        "limit": limit,
        "tasks": {
            key: _candidates(hypothesis, examples, limit)
            for key, examples in tasks.items()
        },
    }
