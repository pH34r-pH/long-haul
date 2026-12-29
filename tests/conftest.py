"""Pytest platform markers for POSIX-only isolation tests (#319)."""
from __future__ import annotations

import sys

import pytest

# Modules whose fixtures or helpers depend on POSIX os.defpath Git isolation,
# pipe select(), bash harnesses, or O_NOFOLLOW/fstat inode identity.
_POSIX_ONLY_MODULES: dict[str, str] = {
    "tests/test_native_receiver_script.py": "requires POSIX bash shell receiver harness",
    "tests/test_pi_derivation.py": "requires POSIX worker_candidate O_NOFOLLOW/fstat identity",
    "tests/test_pi_input.py": "requires POSIX worker_candidate O_NOFOLLOW/fstat identity",
    "tests/test_pi_recovery.py": "requires POSIX worker_candidate O_NOFOLLOW/fstat identity",
    "tests/test_pi_worker.py": "requires POSIX worker_candidate fstat identity, symlinks, and pipe select()",
    "tests/test_repository_context.py": "requires POSIX os.defpath Git context provider",
    "tests/test_repository_evaluator.py": "requires POSIX os.defpath Git provider and pipe select()",
    "tests/test_worker_candidate.py": "requires POSIX os.defpath Git provider and O_NOFOLLOW/fstat identity",
}

_POSIX_ONLY_TESTS: dict[tuple[str, str], str] = {
    ("tests/test_offline_package.py", "test_bundle_receipt_covers_exact_regular_members"): "requires POSIX wheel/member packaging semantics",
    ("tests/test_offline_package.py", "test_bundle_rejects_missing_project_wheel_and_symlinks"): "requires unprivileged POSIX symlinks",
}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    is_windows = sys.platform == "win32"
    for item in items:
        rel_path = item.path.relative_to(config.rootpath).as_posix()
        reason = _POSIX_ONLY_MODULES.get(rel_path) or _POSIX_ONLY_TESTS.get(
            (rel_path, item.originalname or item.name)
        )
        if reason is not None:
            item.add_marker(pytest.mark.posix_only(reason=reason))
            if is_windows:
                item.add_marker(pytest.mark.skip(reason=f"POSIX-only ({reason}); run on Linux or WSL"))
        elif is_windows and item.get_closest_marker("posix_only") is not None:
            marker = item.get_closest_marker("posix_only")
            marker_reason = (marker.kwargs.get("reason") if marker else None) or "POSIX-only test"
            item.add_marker(pytest.mark.skip(reason=f"POSIX-only ({marker_reason}); run on Linux or WSL"))


@pytest.fixture
def llama_environment_cli(tmp_path):
    """Observe the adapter's launch environment before any packaged Python wrapper runs."""
    binary = tmp_path / "environment cli"
    binary.write_text("""#!/bin/sh
set -eu
test -z "${LONG_HAUL_TEST_SECRET+x}${OMP_NUM_THREADS+x}${LLAMA_ARG_THREADS+x}${GGML_TEST+x}${LD_LIBRARY_PATH+x}"
if [ "$1" = "--version" ]; then
    test -z "${CUDA_VISIBLE_DEVICES+x}${CUDA_DEVICE_ORDER+x}"
    printf '%s\\n' probe-clean
else
    test "${CUDA_VISIBLE_DEVICES-}" = '0,1'
    test "${CUDA_DEVICE_ORDER-}" = 'PCI_BUS_ID'
    printf '%s\\n' inference-clean
fi
""", encoding="utf-8")
    binary.chmod(0o700)
    return binary

@pytest.fixture
def scripted_session():
    """Return a deterministic local completion session and its recorded prompts."""
    import json
    from contextlib import nullcontext

    def create(replies):
        prompts = []

        class Session:
            def prepare(self, messages):
                prompts.append(json.dumps(messages))
                return "prompt", 90

            def complete(self, *args, **kwargs):
                reply = next(replies)
                assert reply is not None
                return json.dumps({"replacement": reply}), {"generated_tokens": 12}

        def session(*args, **kwargs):
            return nullcontext(Session())

        return session, prompts

    return create
