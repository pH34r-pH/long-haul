from ready import ready

for n in range(8):
    done = {i for j, i in enumerate("abc") if n & (1 << j)}
    assert ready("c", {"c": ["a", "b"]}, done) is (done == {"a", "b"})
    assert ready("a", {}, done) is ("a" not in done)
assert not ready("a", {"a": ["a"]}, set())
