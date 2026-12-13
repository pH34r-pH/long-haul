"""Deterministic model recommendation: what each kind of PC is told, and why."""
from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from long_haul.home.catalog import QWEN4_ID, QWEN35_ID, bundled_catalog
from long_haul.home.discovery import (
    GpuInfo,
    HardwareProfile,
    driver_at_least,
    parse_nvidia_smi,
)
from long_haul.home.fixtures import HARDWARE_PROFILES, fixture_catalog
from long_haul.home.recommend import describe_hardware, recommend

GIB = 1024 ** 3
TODAY = date(2026, 12, 13)
CATALOG = bundled_catalog()


def rec(hw, **kwargs):
    kwargs.setdefault("today", TODAY)
    return recommend(hw, kwargs.pop("catalog", CATALOG), **kwargs)


def pc(gpus=(), ram=32, disk=400, **kwargs) -> HardwareProfile:
    return HardwareProfile(gpus=tuple(gpus), ram_total_bytes=ram * GIB, ram_available_bytes=ram * GIB,
                           disk_free_bytes=disk * GIB, **kwargs)


def card(ordinal=0, name="NVIDIA GeForce RTX 3080", total=10240, free=9800, driver="560.94", limit=320.0):
    return GpuInfo(ordinal, name, total, free, driver, limit)


def test_dual_1070_gets_the_measured_qwen4_resident_placement():
    r = rec(HARDWARE_PROFILES["dual_1070"])
    assert r.tier == "full" and r.primary and r.primary.model_id == QWEN4_ID
    assert r.primary.placement == "resident-mtp2" and r.primary.devices == (0, 1)
    assert r.primary.evidence_status == "measured" and not r.primary.experimental
    assert r.primary.tps == (40.9, 44.8)
    assert "Qwen 4" in r.headline and "privately" in r.headline
    assert r.alternative and r.alternative.model_id == QWEN35_ID


def test_single_modern_gpu_is_offered_but_labelled_experimental():
    r = rec(HARDWARE_PROFILES["single_gpu"])
    assert r.tier == "full" and r.primary.model_id == QWEN4_ID and r.primary.placement == "single-cuda"
    assert r.primary.evidence_status == "provisional" and r.primary.experimental
    assert r.primary.tps is None  # no speed claim without a measurement on this kind of PC
    assert any("Not yet measured" in note for note in r.primary.notes)


def test_cpu_only_is_not_a_match_and_nothing_is_offered():
    r = rec(HARDWARE_PROFILES["cpu_only"])
    assert r.tier == "none" and r.primary is None and r.alternative is None
    assert "isn't a match yet" in r.headline and "Nothing was installed" in r.headline
    codes = {x.code for x in r.reasons}
    assert "no_nvidia_gpu" in codes and "unqualified_model" in codes  # says why the CPU fallback is not offered


def test_nothing_usable_is_not_a_match():
    r = rec(HARDWARE_PROFILES["none"])
    assert r.tier == "none" and r.primary is None


def test_missing_vram_reading_stays_unknown_and_is_not_guessed():
    blind = card(total=None, free=None)
    r = rec(pc([blind]))
    assert r.tier == "none"
    assert "gpu_memory_unknown" in {x.code for x in r.reasons}


def test_gpu_memory_is_never_pooled_across_cards():
    small = [card(0, "NVIDIA GeForce GTX 1050", 4096, 4000, "551.23", 75.0), card(1, "NVIDIA GeForce GTX 1050", 4096, 4000, "551.23", 75.0)]
    r = rec(pc(small))
    assert r.tier == "none"  # 2 x 4 GB is not an 8 GB card
    assert "gpu_memory_low" in {x.code for x in r.reasons}


def test_old_or_unreadable_driver_is_refused_with_plain_words():
    old = rec(pc([card(driver="400.00")]))
    assert old.tier == "none" and "driver_too_old" in {x.code for x in old.reasons}
    assert "Updating it from NVIDIA" in next(x.message for x in old.reasons if x.code == "driver_too_old")
    unknown = rec(pc([card(driver=None)]))
    assert unknown.tier == "none" and "driver_unknown" in {x.code for x in unknown.reasons}
    assert driver_at_least("551.23", "528.33") is True and driver_at_least("500.0", "528.33") is False
    assert driver_at_least(None, "528.33") is None and driver_at_least(None, None) is True


def test_insufficient_disk_steps_down_to_the_light_tier_then_to_none():
    light = rec(HardwareProfile(gpus=HARDWARE_PROFILES["dual_1070"].gpus, ram_total_bytes=32 * GIB,
                                ram_available_bytes=24 * GIB, disk_free_bytes=10 * GIB))
    assert light.tier == "light" and light.primary.model_id == QWEN35_ID
    assert "smaller, faster assistant" in light.headline
    assert "disk_low" in {x.code for x in light.reasons}
    none = rec(HardwareProfile(gpus=HARDWARE_PROFILES["dual_1070"].gpus, ram_total_bytes=32 * GIB,
                               ram_available_bytes=24 * GIB, disk_free_bytes=3 * GIB))
    assert none.tier == "none" and "disk_low" in {x.code for x in none.reasons}


def test_low_memory_ram_is_reported_not_ignored():
    r = rec(pc([card()], ram=4))
    assert r.tier == "none" and "ram_low" in {x.code for x in r.reasons}


def test_missing_runtime_is_a_reason():
    r = rec(replace(HARDWARE_PROFILES["dual_1070"], runtime_available=False))
    assert r.tier == "none" and "runtime_missing" in {x.code for x in r.reasons}


def test_stale_benchmark_is_flagged_but_still_offered():
    fresh = rec(HARDWARE_PROFILES["dual_1070"], today=date(2026, 12, 13))
    stale = rec(HARDWARE_PROFILES["dual_1070"], today=date(2027, 7, 1))  # 207 days after the measurement
    assert fresh.primary.evidence_status == "measured" and "stale_benchmark" not in {x.code for x in fresh.reasons}
    assert stale.primary.evidence_status == "stale" and stale.tier == "full"
    assert "stale_benchmark" in {x.code for x in stale.reasons}


def test_calibration_on_this_pc_replaces_estimates():
    cal = {"model_id": QWEN4_ID, "decode_tps": 52.0, "incremental_watts": 190.0, "completed": True}
    r = rec(HARDWARE_PROFILES["single_gpu"], calibration=cal)
    assert r.primary.evidence_status == "calibrated" and r.primary.tps == (52.0, 52.0) and r.primary.tps_basis == "calibration"
    assert r.primary.watts == (190.0, 190.0) and r.primary.watts_basis == "measured"
    other = rec(HARDWARE_PROFILES["single_gpu"], calibration={**cal, "model_id": "something-else"})
    assert other.primary.evidence_status == "provisional"  # a measurement of another assistant says nothing here


def test_power_is_estimated_from_the_card_limit_until_measured():
    r = rec(HARDWARE_PROFILES["dual_1070"])
    assert r.primary.watts_basis == "estimated" and r.primary.watts == (181.2, 302.0)


def test_remaining_download_excludes_verified_cached_files():
    model = CATALOG.model(QWEN4_ID)
    weights = next(f for f in model.files if f.kind == "weights")
    full = rec(HARDWARE_PROFILES["dual_1070"]).primary
    cached = rec(HARDWARE_PROFILES["dual_1070"], cached_bytes={f"{QWEN4_ID}/{weights.name}": weights.size_bytes}).primary
    half = rec(HARDWARE_PROFILES["dual_1070"], cached_bytes={f"{QWEN4_ID}/{weights.name}": weights.size_bytes // 2}).primary
    assert full.download_bytes == model.total_bytes
    assert cached.download_bytes == 0
    assert half.download_bytes == model.total_bytes - weights.size_bytes // 2


def test_unpinned_bundled_catalog_is_release_pending_but_fixture_catalog_is_not():
    assert rec(HARDWARE_PROFILES["dual_1070"]).primary.release_pending is True
    assert rec(HARDWARE_PROFILES["dual_1070"], catalog=fixture_catalog()).primary.release_pending is False


def test_recommendation_is_deterministic():
    a, b = rec(HARDWARE_PROFILES["dual_1070"]), rec(HARDWARE_PROFILES["dual_1070"])
    assert a == b


def test_describe_hardware_lines_say_what_it_means():
    lines = describe_hardware(HARDWARE_PROFILES["dual_1070"])
    texts = [x["text"] for x in lines]
    assert texts[0] == "NVIDIA GeForce GTX 1070 · 8 GB graphics memory"
    assert "32 GB memory (RAM)" in texts and "400 GB free disk space" in texts
    assert all(x["ok"] for x in lines)
    none_lines = describe_hardware(HARDWARE_PROFILES["cpu_only"])
    assert none_lines[0] == {"text": "No NVIDIA graphics card found", "ok": False}


def test_nvidia_smi_parser_keeps_unknown_unknown():
    cards = parse_nvidia_smi("0, NVIDIA GeForce RTX 3080, 10240, 9800, 560.94, 320.00\n1, Mystery Card, [N/A], [N/A], [N/A], [N/A]\nnoise\n")
    assert len(cards) == 2
    assert cards[0].vram_total_mib == 10240 and cards[0].power_limit_w == 320.0 and cards[0].gpu_class == "rtx-3080"
    assert cards[1].vram_total_mib is None and cards[1].driver is None and cards[1].power_limit_w is None


@pytest.mark.parametrize("name", sorted(HARDWARE_PROFILES))
def test_every_fixture_profile_produces_a_recommendation(name):
    r = rec(HARDWARE_PROFILES[name], catalog=fixture_catalog())
    assert r.tier in {"full", "light", "none"} and r.headline
    assert (r.tier == "none") == (r.primary is None)
