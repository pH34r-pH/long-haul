"""Offline admission checks for the operator-provisioned Pi workspace."""

from types import SimpleNamespace

import pytest

from long_haul.adapters import pi_workspace_quota as quota


class Root:
    def __init__(self):
        self.absolute = True
        self.resolved = self
        self.mode = 0o40700
        self.uid = 42
        self.children = []

    def __str__(self):
        return "/workspace"

    def is_absolute(self):
        return self.absolute

    def resolve(self, *, strict):
        return self.resolved

    def stat(self):
        return SimpleNamespace(st_mode=self.mode, st_uid=self.uid)

    def iterdir(self):
        return iter(self.children)


@pytest.fixture
def mount(monkeypatch):
    root = Root()
    state = SimpleNamespace(
        metadata="31 20 0:41 / /workspace rw,nosuid,nodev,noexec - tmpfs tmpfs rw\n",
        usage=SimpleNamespace(f_blocks=4096, f_frsize=4096, f_files=1024),
    )
    monkeypatch.setattr(quota.sys, "platform", "linux")
    monkeypatch.setattr(quota.os, "geteuid", lambda: 42, raising=False)
    monkeypatch.setattr(quota.os, "statvfs", lambda _: state.usage, raising=False)
    monkeypatch.setattr(quota, "Path", lambda _: SimpleNamespace(read_text=lambda: state.metadata))
    return root, state


def test_accepts_dedicated_bounded_mount(mount):
    root, _ = mount
    assert quota.verified_workspace_root(root) is root


@pytest.mark.parametrize("change", ["relative", "symlink", "mode", "owner", "nonempty"])
def test_rejects_untrusted_directory(mount, change):
    root, _ = mount
    if change == "relative":
        root.absolute = False
    elif change == "symlink":
        root.resolved = object()
    elif change == "mode":
        root.mode = 0o40755
    elif change == "owner":
        root.uid = 43
    else:
        root.children = ["file"]
    with pytest.raises(ValueError):
        quota.verified_workspace_root(root)


@pytest.mark.parametrize("metadata", [
    "",
    "31 20 0:41 / /workspace rw,nosuid,nodev - tmpfs tmpfs rw\n",
    "31 20 0:41 / /workspace rw,nosuid,nodev,noexec - ext4 disk rw\n",
    "31 20 0:41 /sub /workspace rw,nosuid,nodev,noexec - tmpfs tmpfs rw\n",
    ("31 20 0:41 / /workspace rw,nosuid,nodev,noexec - tmpfs tmpfs rw\n"
     "32 20 0:41 / /other rw,nosuid,nodev,noexec - tmpfs tmpfs rw\n"),
])
def test_rejects_bad_mount_metadata(mount, metadata):
    root, state = mount
    state.metadata = metadata
    with pytest.raises(ValueError):
        quota.verified_workspace_root(root)


@pytest.mark.parametrize("blocks,inodes", [(0, 1), (4097, 1), (1, 0), (1, 1025)])
def test_rejects_missing_or_excessive_quota(mount, blocks, inodes):
    root, state = mount
    state.usage.f_blocks = blocks
    state.usage.f_files = inodes
    with pytest.raises(ValueError):
        quota.verified_workspace_root(root)
