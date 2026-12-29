"""Advisory order checks over already validated public literals."""

from collections import Counter
from itertools import chain

from .local_design import Algorithm, _literal
from .local_handoff import Example


def _examples(rows):
    for row in rows:
        args = _literal(row.given)
        if not isinstance(args, tuple):
            args = (args,)
        yield row, args, _literal(row.expected)


def _reordered(before, after, *, subset=False):
    # repr keeps tuple rows intact, distinguishes True from 1 and handles lists.
    items = list(map(repr, before))
    result = list(map(repr, after))
    if subset:
        if not Counter(result) <= Counter(items):
            return False
        remaining = iter(items)
        return any(item not in remaining for item in result)
    return items != result and Counter(items) == Counter(result)


def _indexed_groups(groups, rows, offset):
    """Recognize (group number, *items) only when every item is accounted for."""
    if not rows:
        return False
    payloads = [[] for _ in groups]
    for row in rows:
        if not isinstance(row, tuple) or len(row) < 2:
            return False
        index = row[0]
        if type(index) is not int or not 0 <= index - offset < len(groups):
            return False
        payloads[index - offset].extend(row[1:])
    changed = False
    for group, payload in zip(groups, payloads):
        if repr(group) != repr(payload):
            if not _reordered(group, payload):
                return False
            changed = True
    return changed


def _witness(before, after, kind):
    if not isinstance(before, list) or not isinstance(after, list):
        return None
    if _reordered(before, after, subset=kind == "filter"):
        return "items appear out of encounter order"
    if kind == "map" and before and all(isinstance(group, list) for group in before):
        if _reordered(chain.from_iterable(before), after):
            return "output interleaves or reorders grouped items"
        if any(_indexed_groups(before, after, offset) for offset in (0, 1)):
            return "output reorders items within numbered groups"
    return None


def order_warnings(
    tasks: dict[str, Algorithm], public: dict[str, list[Example]]
) -> list[dict[str, str | None]]:
    """One public witness per task. Never substitute raw inputs for a missing source."""
    warnings = []
    for key, plan in tasks.items():
        op = plan.operation
        if not op or op.order != "input" or op.kind not in ("filter", "map"):
            continue
        sources = {}
        if op.source:
            sources = {
                repr(args): value for _, args, value in _examples(public[op.source])
            }
        for example, args, expected in _examples(public[key]):
            if op.source:
                before = sources.get(repr(args))
            else:
                lists = [arg for arg in args if isinstance(arg, list)]
                if len(lists) != 1:
                    continue
                before = lists[0]
            if reason := _witness(before, expected, op.kind):
                warnings.append(
                    {
                        "task": key,
                        "case": example.case,
                        "given": example.given,
                        "source": op.source,
                        "issue": (
                            f"Declared input order but {reason}. Check the example and "
                            "use order 'specified' with explicit steps if intentional."
                        ),
                    }
                )
                break
    return warnings
