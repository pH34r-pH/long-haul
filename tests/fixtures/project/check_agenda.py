from agenda import agenda

assert agenda([("x", "X"), ("y", "Y")], {}, set(), 2) == "1. X\n2. Y"
assert agenda([], {}, set(), 2) == "Clear"
