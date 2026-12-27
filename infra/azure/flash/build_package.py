"""Assemble the Function package: the app plus the standard-library modules it shares with the bridge."""
from __future__ import annotations

import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
APP = Path(__file__).resolve().parent / "function_app"
SHARED = ("flash_gateway", "flash_jobs", "flash_sessions", "flash_azure")


def main(out: Path) -> None:
    stage = out.with_suffix("")
    shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(APP, stage, ignore=shutil.ignore_patterns("__pycache__"))
    package = stage / "long_haul_flash"
    package.mkdir()
    (package / "__init__.py").write_text("")
    for name in SHARED:
        source = (ROOT / "src/long_haul/bridge" / f"{name}.py").read_text(encoding="utf-8")
        (package / f"{name}.py").write_text(source, encoding="utf-8")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(stage).as_posix())
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
