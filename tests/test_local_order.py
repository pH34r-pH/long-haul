"""Order review uses public witnesses, without executing project code."""

from types import SimpleNamespace

import pytest

from long_haul.work.local_design import Operation
from long_haul.work.local_handoff import Example
from long_haul.work.local_order import order_warnings


def review(before, after, *, source=True, kind="map", order="input", match=True):
    def example(given, expected):
        return Example(case="CASE-001", given=given, expected=repr(expected))

    given = "([9,8], 1)" if source else repr(before)
    output = example(given, after)
    operation = Operation(
        kind=kind,
        order=order,
        boundaries=[output],
        requires=["group"] if source else [],
        source="group" if source else None,
    )
    tasks = {"pick": SimpleNamespace(operation=operation)}
    rows = {"pick": [output, output]}
    if source:
        rows["group"] = [example("[9, 8], 1" if match else "([7], 1)", before)]
    return order_warnings(tasks, rows)


@pytest.mark.parametrize(
    "before,after",
    [
        ([1, 2, 1], [1, 1, 2]),
        ([[("a", 1), ("a", 2)], [("b", 1)]], [("a", 1), ("b", 1), ("a", 2)]),
        ([[1, 2, 3, 4], [5, 0]], [(1, 4, 1), (1, 2, 3), (2, 0, 5)]),
        ([[1, 2], [3, 4]], [(0, 2, 1), (1, 3, 4)]),
    ],
)
def test_public_source_order(before, after):
    (warning,) = review(before, after)
    assert warning["task"] == "pick" and warning["source"] == "group"
    assert warning["case"] == "CASE-001" and "specified" in warning["issue"]


def test_filter_distinguishes_reordered_subsequence():
    assert review([1, 2, 3], [3, 1], source=False, kind="filter")
    assert not review([1, 2, 1], [2, 1], source=False, kind="filter")
    assert not review([1, 2], [2, 2], source=False, kind="filter")


def test_no_claim_when_order_or_identity_is_uncertain():
    assert not review([1, 2], [2, 1], match=False)
    assert not review([1, 2], [2, 1], order="specified")
    assert not review([1, 2], [2, 1], order="irrelevant")
    assert not review([1, 2], [2, 1], kind="group")
    assert not review([1, 2], [2, True])
    assert not review([1, 2], [2, 3])
    assert not review([[1, 2], [3]], [(1, 1, 2), (2, 3)])
    assert not review([[1, 2], [3]], [(1, 2, 3), (2, 1)])
