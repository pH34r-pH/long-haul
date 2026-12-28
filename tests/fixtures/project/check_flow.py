from copy import deepcopy

from agenda import agenda

records = [
    ("z", "  "),
    ("b", "Take\tmilk"),
    ("z", " Call   Jo "),
    ("b", "duplicate"),
    ("a", "Pick up"),
    ("c", None),
    ("d", "File"),
]
needs = {"b": ["a"], "a": ["z"], "d": ["external"]}
for n in range(32):
    done = {i for j, i in enumerate(["z", "b", "a", "d", "external"]) if n & (1 << j)}
    expected = []
    if "b" not in done and "a" in done:
        expected.append("Take milk")
    if "z" not in done:
        expected.append("Call Jo")
    if "a" not in done and "z" in done:
        expected.append("Pick up")
    if "d" not in done and "external" in done:
        expected.append("File")
    for limit in [-2, 0, 1, 2, 3, 6]:
        args = deepcopy((records, needs, done))
        label = (
            "\n".join(
                str(i + 1) + ". " + name
                for i, name in enumerate(expected[: max(0, limit)])
            )
            or "Clear"
        )
        assert agenda(*args, limit) == label
        assert args == (records, needs, done)
