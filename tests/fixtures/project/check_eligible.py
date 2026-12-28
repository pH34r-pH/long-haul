from eligible import eligible

assert eligible(list("bbaacddc"), {"a": ["x"], "d": ["c"]}, {"x"}) == ["b", "a", "c"]
assert eligible(["a", "a"], {}, set()) == ["a"]
assert eligible(["b"], {"b": ["x"]}, set()) == []
