import json

from long_haul.bridge.fleet import clean_resources, npu_probe, resource_view
from long_haul.discovery.accelerators import linux_npus
from long_haul.discovery.linux import GenericLinuxDiscovery

LSCPU = "CPU(s):                6\nModel name:            Cortex-A78AE\nCPU max MHz:           1728.0000\n"
LSBLK = json.dumps({"blockdevices": [
    {"name": "loop0", "model": None, "size": 4096, "type": "loop", "tran": None},
    {"name": "zram0", "model": None, "size": 2 * 10**9, "type": "disk", "tran": None},
    {"name": "nvme0n1", "model": "Fast Disk ", "size": 500 * 10**9, "type": "disk", "tran": "nvme"},
]})


def _file(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


class Jetson(GenericLinuxDiscovery):
    def _run(self, *command):
        outputs = {"lscpu": LSCPU, "lsblk": LSBLK, "cat": "MemTotal: 8000000 kB\n", "nvidia-smi": "Orin (nvgpu), [N/A], 540.5.0\n"}
        return outputs[command[0]]


def test_linux_discovery_describes_a_jetson_without_an_npu(tmp_path):
    _file(tmp_path, "sys/class/devfreq/17000000.gpu/max_freq", "918000000\n")
    _file(tmp_path, "proc/device-tree/model", "NVIDIA Jetson Orin Nano\x00")

    vessel = Jetson("k", "k", root=tmp_path).discover()

    rows = {r.kind.value: resource_view(r) for r in vessel.resources}
    assert npu_probe(vessel) == "none" and "npu" not in rows
    assert rows["cpu"]["model"] == "Cortex-A78AE"
    assert rows["cpu"]["details"] == ["NVIDIA Jetson Orin Nano", "6 logical processors", "Up to 1.7 GHz"]
    assert rows["gpu"]["details"] == ["Up to 0.9 GHz", "Shares system memory", "Driver 540.5.0"]
    assert rows["storage"]["model"] == "Fast Disk" and rows["storage"]["storageMiB"] == 500 * 10**9 / 2**20


def test_linux_accelerators_are_listed_by_what_the_kernel_shows(tmp_path):
    assert linux_npus(tmp_path) is None
    _file(tmp_path, "sys/class/accel/accel0/device/vendor", "0x8086\n")
    _file(tmp_path, "sys/class/accel/accel0/device/device", "0x643e\n")
    _file(tmp_path, "sys/devices/platform/15880000.nvdla0/name", "nvdla\n")

    found = linux_npus(tmp_path)

    assert [item["model"] for item in found] == ["Compute accelerator", "NVIDIA Deep Learning Accelerator"]
    assert found[0]["device_id"] == "8086:643e"


def test_a_phones_report_is_bounded_and_keeps_how_it_knows():
    (npu,) = clean_resources([{"kind": "npu", "model": "Hexagon", "basis": "specification",
                               "details": ["x" * 200, 5, "b"], "memoryMiB": True, "extra": "dropped"}])

    assert npu["basis"] == "specification" and npu["memoryMiB"] is None
    assert npu["details"] == ["x" * 80, "b"] and "extra" not in npu
    assert clean_resources([{"kind": "npu", "basis": "measured"}])[0]["basis"] is None
    assert clean_resources(["npu"]) is None
