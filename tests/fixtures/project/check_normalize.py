from normalize import normalize

for raw, out in [
    (None, ""),
    ("", ""),
    (" A  b!  ", "A b!"),
    ("go\n\there", "go here"),
    ("\t", ""),
]:
    assert normalize(raw) == out
