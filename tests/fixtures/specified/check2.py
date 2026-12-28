from app import quote

for n in range(3001):
    assert quote(n) == (0 if n == 0 else min(180, 40 + 17 * ((n + 249) // 250)))
