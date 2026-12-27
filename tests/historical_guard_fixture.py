"""Pinned, inert source fixture for the historical documentation guard check."""
from __future__ import annotations

from pathlib import Path

from long_haul.work.repository_git import _GitObjects
from long_haul.work.worker_candidate import _git, _tree

BASE_COMMIT = "a99b3242c01ba51e9b526f6afbc98b80fd8f3eb2"
BASE_TREE = "f963fa8b28926f7e2173287ade32c0f41b0dc908"
FIX_COMMIT = "7eb143e16f60854ec0bf0b55fb928b6f35be1be1"
GUARD = "scripts/check_documentation_artifacts.py"
DRIVER = "historical_guard_driver.py"
SOURCE_BLOB = "d0f16b3a531ba511da640a3e321451728bd3890f"
FIXED_BLOB = "43bfd868cbb1a69e64baffd23781bdab3a075903"

# The facade contains no oracle data. Its target is executed only by the
# repository evaluator in the candidate sandbox.
DRIVER_SOURCE = b'''import json
import runpy
import sys
from pathlib import Path

target = runpy.run_path(
    "/candidate/scripts/check_documentation_artifacts.py",
    run_name="historical_guard_target",
)
records = json.load(sys.stdin)
if not isinstance(records, list):
    raise SystemExit("records must be a JSON array")
answers = []
for record in records:
    if not isinstance(record, list) or len(record) != 2:
        raise SystemExit("each record must be [status, path]")
    status, path = record
    if not isinstance(status, str) or not isinstance(path, str):
        raise SystemExit("record values must be strings")
    errors = target["check_paths"](Path("/candidate"), [(status, path)])
    answers.append(not bool(errors))
sys.stdout.write(json.dumps(answers, separators=(",", ":")) + "\\n")
'''

PLAN = {
    "mode": "success",
    "actions": [
        {"tool": "read", "args": {"path": GUARD}},
        {
            "tool": "edit",
            "args": {
                "path": GUARD,
                "edits": [
                    {
                        "oldText": "    \"tmp\",\n}\nFORBIDDEN_SUFFIXES =",
                        "newText": (
                            "    \"tmp\",\n}\n"
                            "# The living specification keeps each feature's plan, test contract and task list\n"
                            "# under build/<feature>/; nothing else may live in a build directory.\n"
                            "SPEC_BUILD = re.compile(r\"^build/[a-z0-9]+(?:-[a-z0-9]+)*/(?:plan|tests|tasks)\\.md$\")\n"
                            "FORBIDDEN_SUFFIXES ="
                        ),
                    },
                    {
                        "oldText": "    if not new_path:\n        return []\n    parts = {part.lower() for part in path.parts}",
                        "newText": (
                            "    if not new_path:\n        return []\n"
                            "    if SPEC_BUILD.fullmatch(path.as_posix()):\n        return []\n"
                            "    parts = {part.lower() for part in path.parts}"
                        ),
                    },
                ],
            },
        },
    ],
}


def build_root(tmp_path: Path, source: Path) -> tuple[Path, str]:
    """Build a deterministic bare candidate: the exact base tree plus one facade."""
    source = Path(source).resolve(strict=True)
    source_objects = _GitObjects(source)
    actual_commit = source_objects.run("rev-parse", BASE_COMMIT).decode("ascii").strip()
    actual_tree = source_objects.run("rev-parse", f"{BASE_COMMIT}^{{tree}}").decode("ascii").strip()
    if actual_commit != BASE_COMMIT or actual_tree != BASE_TREE:
        raise ValueError("historical base commit or tree identity mismatch")

    entries = source_objects.entries(BASE_COMMIT)
    if DRIVER in entries:
        raise ValueError("historical base unexpectedly contains the public facade")
    guard_entry = entries.get(GUARD)
    if guard_entry is None or guard_entry[1] != SOURCE_BLOB:
        raise ValueError("historical guard source blob identity mismatch")

    source_objects_path = source_objects.run(
        "rev-parse", "--path-format=absolute", "--git-path", "objects"
    ).decode("utf-8").strip()
    root = Path(tmp_path) / "historical-guard.git"
    root.mkdir()
    _git(root, "init", "--bare", "-q", "--object-format=sha1")
    (root / "objects" / "info" / "alternates").write_text(source_objects_path + "\n", encoding="utf-8")

    files = {
        path: (source_objects.blob(entry), entry[0] == "100755")
        for path, entry in entries.items()
    }
    if len(files) + 1 > 256 or sum(len(data) for data, _ in files.values()) + len(DRIVER_SOURCE) > 4194304:
        raise ValueError("historical source plus facade exceeds the bounded candidate size")
    files[DRIVER] = (DRIVER_SOURCE, False)

    tree = _tree(root, files)
    commit = _git(
        root,
        "commit-tree",
        tree.decode("ascii"),
        "-p",
        BASE_COMMIT,
        data=b"Long Haul historical guard fixture\n",
    ).decode("ascii")
    return root, commit
