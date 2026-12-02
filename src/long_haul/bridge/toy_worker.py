"""Child-process worker for the toy job: reads the input list on stdin, prints the result."""
from __future__ import annotations

import json
import sys


def main() -> None:
    numbers = json.load(sys.stdin)
    if not isinstance(numbers, list) or len(numbers) > 10_000 or not all(isinstance(n, int) and 0 <= n < 1000 for n in numbers):
        sys.exit("unexpected toy job input")
    json.dump({"count": len(numbers), "sum": sum(numbers)}, sys.stdout)


if __name__ == "__main__":
    main()
