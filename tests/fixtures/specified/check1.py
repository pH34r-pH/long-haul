from helper import units

for n in range(3001):
    assert units(n) == (n + 249) // 250
