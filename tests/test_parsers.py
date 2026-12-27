from long_haul.discovery.parsers import parse_meminfo, parse_nvidia_smi_csv


def test_nvidia_csv_fixture_parser():
    values=parse_nvidia_smi_csv("NVIDIA GeForce GTX 1070, 8119\nNVIDIA GeForce GTX 1070, 8119\n","ANC-G")
    assert [v.id for v in values] == ["ANC-G-0","ANC-G-1"]
    assert values[0].capacity_mib() == 8119

def test_meminfo_fixture_parser():
    assert parse_meminfo("MemTotal:       24576000 kB\n","ANC-M0").capacity_mib() == 24000


def test_nvidia_csv_keeps_a_gpu_whose_memory_is_unreported():
    # Jetson Orin prints [N/A] for unified memory: the GPU exists, its memory is unknown.
    (gpu,) = parse_nvidia_smi_csv("Orin (nvgpu), [N/A]\n", "K-GPU")
    assert gpu.model == "Orin (nvgpu)" and gpu.capacities == [] and gpu.metadata["memory"] == "unreported"
    assert gpu.capacity_mib() is None
    mixed = parse_nvidia_smi_csv("A, 8119\nOrin (nvgpu), [N/A]\n,\nnot a row\n", "G")
    assert [g.model for g in mixed] == ["A", "Orin (nvgpu)"] and mixed[0].capacity_mib() == 8119
