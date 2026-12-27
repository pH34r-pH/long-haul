"""Offline Docker inspect contract shared by Pi and the independent evaluator."""

import json
from types import SimpleNamespace

import pytest
from repository_evaluator_fixture import environment

from long_haul.adapters.pi_worker import DockerGVisorPiWorker
from long_haul.work.repository_sandbox import DockerGVisorSandbox


@pytest.fixture
def inspected(tmp_path, monkeypatch):
    adapter = DockerGVisorSandbox.__new__(DockerGVisorSandbox)
    adapter.environment = environment()
    adapter.image_id = "sha256:" + "a" * 64
    adapter.image_environment = {}
    limits = adapter.environment.limits
    host = {
        "Runtime": adapter.environment.runtime, "NetworkMode": "none", "ReadonlyRootfs": True,
        "Memory": limits.memory_mib * 1048576, "MemorySwap": limits.memory_mib * 1048576,
        "PidsLimit": limits.pids, "NanoCpus": int(limits.cpus * 1000000000),
        "CapDrop": ["ALL"], "CapAdd": None, "SecurityOpt": ["no-new-privileges"],
        "Tmpfs": adapter._expected_tmpfs(), "IpcMode": "private", "CgroupnsMode": "private",
        "PidMode": "", "UsernsMode": "", "UTSMode": "", "Privileged": False,
    }
    info = {
        "HostConfig": host,
        "Mounts": [{"Type": "bind", "Source": str(tmp_path), "Destination": "/candidate", "RW": False}],
        "Image": adapter.image_id,
        "Config": {
            "User": "65534:65534", "AttachStdout": True, "AttachStderr": True, "OpenStdin": True,
            "Env": ["PYTHONDONTWRITEBYTECODE=1", "PYTHONHASHSEED=0"],
        },
    }

    def inspect(*args):
        assert args == ("inspect", "fixture")
        return json.dumps([info])

    monkeypatch.setattr(adapter, "_control", inspect)
    return adapter, info


@pytest.mark.parametrize("option", ["no-new-privileges", "no-new-privileges:true"])
def test_exact_security_option_passes_inspection(inspected, tmp_path, option):
    adapter, info = inspected
    info["HostConfig"]["SecurityOpt"] = [option]
    assert adapter._verify_configuration("fixture", tmp_path) == info


@pytest.mark.parametrize("override", [
    {"SecurityOpt": []},
    {"SecurityOpt": ["no-new-privileges:false"]},
    {"SecurityOpt": ["no-new-privileges=false"]},
    {"SecurityOpt": ["no-new-privileges-disabled"]},
    {"SecurityOpt": ["no-new-privileges", "seccomp=unconfined"]},
    {"SecurityOpt": ["no-new-privileges"] * 2},
    {"CapAdd": ["SYS_ADMIN"]},
    {"CapAdd": {}},
    {"CapDrop": []},
    {"NetworkMode": "bridge"},
    {"PidsLimit": 0},
    {"ReadonlyRootfs": False},
    {"Privileged": True},
    {"PidMode": "host"}, {"IpcMode": "host"}, {"UTSMode": "host"},
    {"UsernsMode": "host"}, {"CgroupnsMode": "host"},
    {"IpcMode": "shareable"}, {"IpcMode": "container:other"},
    {"CgroupnsMode": "unknown"},
])
def test_inconsistent_isolation_is_rejected(inspected, tmp_path, override):
    adapter, info = inspected
    info["HostConfig"].update(override)
    with pytest.raises(ValueError, match="containment configuration mismatch"):
        adapter._verify_configuration("fixture", tmp_path)


@pytest.mark.parametrize("change", ["network", "environment", "socket", "runtime", "launcher", "ownership", "logs"])
def test_pi_inspection_rejects_unapproved_runtime_inputs_before_attach(inspected, tmp_path, change):
    adapter, info = inspected
    worker = DockerGVisorPiWorker.__new__(DockerGVisorPiWorker)
    worker.environment, worker.image_id = adapter.environment, adapter.image_id
    worker.image_environment = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
    worker.assets = SimpleNamespace(root=tmp_path / "runtime")
    worker._control_root = tmp_path / "control"
    worker._recovery = SimpleNamespace(operation="approved")
    worker._control = adapter._control
    workspace = tmp_path / "work"
    info["Id"] = "fixture"
    info["HostConfig"].update(Tmpfs=worker._expected_tmpfs(), LogConfig={"Type": "none"})
    info["Config"].update(Entrypoint=["/usr/local/bin/node"], Cmd=["/control/launch.mjs"],
                          WorkingDir="/workspace", Env=["PATH=/usr/local/bin:/usr/bin:/bin"],
                          Labels={"dev.ph34r.long-haul.worker": "approved"})
    info["Mounts"] = [{"Type": "bind", "Source": str(path), "Destination": name, "RW": writable}
                      for name, (path, writable) in worker._mount_table(workspace).items()]
    assert worker._verify_configuration("fixture", workspace) == info
    if change == "environment":
        info["Config"]["Env"].append("UNREVIEWED_FIXTURE=1")
    elif change == "network":
        info["HostConfig"]["NetworkMode"] = "default"
    elif change == "socket":
        info["Mounts"].append({"Type": "bind", "Source": str(tmp_path / "fixture.sock"),
                               "Destination": "/fixture.sock", "RW": False})
    elif change == "runtime":
        next(m for m in info["Mounts"] if m["Destination"] == "/runtime")["RW"] = True
    elif change == "launcher":
        info["Config"]["Entrypoint"] = ["/workspace/tool"]
    elif change == "ownership":
        info["Config"]["Labels"] = {}
    else:
        info["HostConfig"]["LogConfig"]["Type"] = "json-file"
    with pytest.raises(ValueError):
        worker._verify_configuration("fixture", workspace)
