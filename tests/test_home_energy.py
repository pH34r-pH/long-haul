"""Electricity maths for Long Haul Home: conversions, tariffs, idle subtraction, honest scope labels."""
from __future__ import annotations

import subprocess

import pytest

from long_haul.home import energy


def test_unit_conversions():
    assert energy.kwh(1000, 1) == pytest.approx(1.0)
    assert energy.kwh(200, 0.5) == pytest.approx(0.1)
    assert energy.kwh(0, 10) == 0
    with pytest.raises(ValueError):
        energy.kwh(-1, 1)
    with pytest.raises(ValueError):
        energy.kwh(1, -1)


def test_configurable_tariff_blueprint_example():
    """180 W extra at 20 cents/kWh: 0.18 kWh and 3.6 cents per active hour, $2.16 for 60 hours."""
    assert energy.kwh(180, 1) == pytest.approx(0.18)
    assert energy.per_hour_cents(180, 0.20) == pytest.approx(3.6)
    assert energy.monthly_cost(180, 60 / 30, 0.20) == pytest.approx(2.16)
    # a different tariff changes the answer linearly
    assert energy.per_hour_cents(180, 0.40) == pytest.approx(7.2)
    assert energy.per_hour_cents(180, 0.0) == 0
    with pytest.raises(ValueError):
        energy.cost(1.0, -0.1)


def test_ux_spec_worked_example_200w_15s_at_default_rate():
    """S2 formula: cents = (W/1000) * (s/3600) * rate * 100."""
    per_reply = energy.cost_cents(200, 15, energy.DEFAULT_RATE)
    assert per_reply == pytest.approx(200 / 1000 * 15 / 3600 * 0.16 * 100)
    assert per_reply == pytest.approx(0.01333, abs=1e-4)
    assert per_reply * 100 == pytest.approx(1.333, abs=1e-3)  # about 1.3 cents per 100 messages
    assert energy.monthly_cost(200, 1.0, 0.16) == pytest.approx(0.96)  # 6 kWh a month
    assert energy.kwh(200, 30) == pytest.approx(6.0)
    assert energy.nonstop_month_cost(200, 0.16) == pytest.approx(23.04)  # "about $23" if left on all month


def test_idle_is_subtracted_and_never_negative():
    assert energy.incremental_kwh(250, 70, 1) == pytest.approx(0.18)
    assert energy.incremental_kwh(60, 70, 1) == 0  # cooler than idle is not negative energy
    # no idle reading: charge the whole draw (the safe, higher side)
    assert energy.incremental_kwh(250, None, 1) == pytest.approx(0.25)


def test_observation_prefers_whole_pc_readings_and_labels_gpu_only():
    whole = energy.observation_from_samples([210.0], [30.0], system_active_w=330.0, system_idle_w=90.0)
    assert whole.watts == 240.0 and whole.scope == energy.SCOPE_SYSTEM and whole.source == "measured"
    gpu = energy.observation_from_samples([230.0, 250.0], [40.0, 40.0])
    assert gpu.watts == 200.0 and gpu.scope == energy.SCOPE_GPU_ONLY and gpu.source == "measured"
    assert gpu.scope != energy.SCOPE_SYSTEM  # board power alone never claims to be whole-PC cost


def test_unavailable_sensor_stays_unavailable():
    none = energy.observation_from_samples([], [30.0])
    assert none.watts is None and none.source == "unavailable" and none.scope == energy.SCOPE_UNKNOWN
    assert energy.reply_cost(none, 15, 0.16) is None  # never a made-up number
    data = energy.comparison(None, 0.16)
    assert data["local_per_month"] is None and data["nonstop_per_month"] is None and data["kwh_per_month"] is None
    assert "Doesn't include what your PC cost" in data["caveat"]


def test_estimates_from_power_limits_are_labelled_and_bounded():
    assert energy.estimate_from_limits([]).watts is None
    assert energy.estimate_from_limits([151.0, None]).watts is None  # one unknown card makes the whole estimate unknown
    est = energy.estimate_from_limits([151.0, 151.0])
    assert est.source == "estimated" and est.scope == energy.SCOPE_ESTIMATE
    assert est.low == pytest.approx(181.2) and est.high == pytest.approx(302.0) and est.watts == pytest.approx(241.6)


def test_comparison_panel_numbers_and_caveat():
    data = energy.comparison(200, 0.16, 1.0, 20.0)
    assert data["local_per_month"] == 0.96 and data["nonstop_per_month"] == 23.04 and data["kwh_per_month"] == 6.0
    assert data["subscription_per_month"] == 20.0
    assert "Doesn't include what your PC cost" in data["caveat"] and "cloud may answer harder" in data["caveat"]


def test_reply_cost_matches_cost_cents():
    obs = energy.PowerObservation(180.0, "measured", energy.SCOPE_GPU_ONLY)
    assert energy.reply_cost(obs, 20, 0.2) == pytest.approx(energy.cost_cents(180, 20, 0.2))


def test_nvidia_sampler_is_quiet_without_a_card(monkeypatch):
    def missing(*_a, **_k):
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(subprocess, "check_output", missing)
    assert energy.NvidiaSmiSampler().gpu_watts() == []

    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_k: "151.20\n[N/A]\nN/A\n 98.5 \n")
    assert energy.NvidiaSmiSampler().gpu_watts() == [151.2, 98.5]
