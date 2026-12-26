"""``python -m long_haul.home``: start Long Haul Home.

    python -m long_haul.home                      # this PC
    python -m long_haul.home --fixture            # scripted hardware, engine, download and offline probe
    python -m long_haul.home --fixture --fixture-hardware single_gpu --print-url --no-browser
    python -m long_haul.home admit --root DIR     # the pause-aware admission hook (exit 3 while paused)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .fixtures import HARDWARE_PROFILES
from .lifecycle import HomeLayout, admission_exit_code


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["admit"]:
        admit = argparse.ArgumentParser(prog="long_haul.home admit")
        admit.add_argument("--root", required=True)
        code, answer = admission_exit_code(HomeLayout(Path(admit.parse_args(argv[1:]).root)))
        print(json.dumps(answer))
        return code
    parser = argparse.ArgumentParser(prog="long_haul.home", description="Long Haul Home: private, local AI.")
    parser.add_argument("--fixture", action="store_true", help="scripted hardware, engine, download and offline probe")
    parser.add_argument("--fixture-hardware", choices=sorted(HARDWARE_PROFILES), default="dual_1070")
    parser.add_argument("--root", help="data folder (default: %%LOCALAPPDATA%%\\LongHaul\\Home; fixture: a temp folder)")
    parser.add_argument("--port", type=int, default=0, help="loopback port (default: a free one)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a window")
    parser.add_argument("--print-url", action="store_true", help="print the one-use launch URL")
    parser.add_argument("--download-delay", type=float, default=0.0, help="fixture: seconds between download chunks")
    args = parser.parse_args(argv)
    from .launcher import run

    return run(fixture=args.fixture, fixture_hardware=args.fixture_hardware, root=args.root, port=args.port,
               browser=not args.no_browser, print_url=args.print_url, download_delay=args.download_delay)


if __name__ == "__main__":
    raise SystemExit(main())
