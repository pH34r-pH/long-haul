from collect import collect

data = [("z", None), ("b", " A\tB"), ("a", "go"), ("z", "x"), ("b", "no")]
assert collect(data[:]) == [("b", "A B"), ("a", "go"), ("z", "x")]
assert collect([]) == []
