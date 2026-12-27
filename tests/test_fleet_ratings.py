from long_haul.bridge.ratings import annotate, model_size, rating


def _row(kind, model, memory=None, details=()):
    return {"kind": kind, "model": model, "memoryMiB": memory, "details": list(details)}


DESK = {"id": "desk", "resources": [
    _row("cpu", "AMD Ryzen 9 7900X 12-Core Processor"), _row("memory", "system RAM", 24576.0),
    _row("gpu", "NVIDIA GeForce GTX 1070", 8192.0), _row("gpu", "NVIDIA GeForce GTX 1070", 8192.0),
    _row("gpu", "AMD Radeon(TM) Graphics"),
]}
JETSON = {"id": "jetson", "resources": [
    _row("cpu", "Cortex-A78AE", details=["NVIDIA Jetson Orin Nano Engineering Reference Developer Kit Super"]),
    _row("memory", "system RAM", 7607.0), _row("gpu", "Orin (nvgpu)"),
]}
PHONE = {"id": "phone", "resources": [_row("cpu", "SM8850"), _row("memory", "RAM", 11084.0)]}
UNKNOWN = {"id": "old", "resources": [_row("cpu", "aarch64"), _row("gpu", "Orin (nvgpu)")]}


def test_fleet_is_described_and_ranked_by_graphics_throughput():
    desk, jetson, phone, unknown = annotate([DESK, JETSON, PHONE, UNKNOWN])

    assert desk["rating"]["generation"] == "Pascal · 2016"
    assert desk["rating"]["compute"] == "2× 6.5 TFLOPS FP32"
    assert desk["rating"]["llm"] == "256 GB/s · about a 10B model per GPU"
    assert [v["rating"]["rank"] for v in (desk, phone, jetson)] == [1, 2, 3]
    assert "67 TOPS INT8 sparse" in jetson["rating"]["compute"] and "shared" in jetson["rating"]["llm"]
    assert phone["rating"]["generation"].endswith("2025") and {v["rating"]["ranked"] for v in (desk, phone, jetson)} == {len((desk, phone, jetson))}
    assert unknown["rating"] is None
    assert "rating" not in DESK


def test_lookalike_hardware_is_left_unrated():
    for model in ("NVIDIA GeForce GTX 1070 Ti", "NVIDIA GeForce GTX 1070 with Max-Q Design"):
        assert rating({"resources": [_row("gpu", model, 8192.0)]}) is None
    laptop = {"resources": [_row("cpu", "AMD Ryzen 7 5800H"), _row("gpu", "AMD Radeon(TM) Graphics")]}
    assert rating(laptop) is None
    assert rating({"resources": [_row("cpu", "SM9999")]}) is None


def test_model_size_leaves_more_room_on_shared_memory():
    assert (model_size(8, shared=False), model_size(8, shared=True)) == (10, 6)
