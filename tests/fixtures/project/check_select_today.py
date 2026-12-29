from select_today import select_today

assert select_today(
    [("a", "x"), ("b", "  buy "), ("c", "go")], {"a": ["b"]}, set(), 1
) == [("b", "buy")]
assert select_today([("z", "z"), ("a", "a")], {}, set(), -1) == []
assert select_today([], {}, set(), 0) == []
