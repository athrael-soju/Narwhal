"""Tests for GPU readings from DCGM exporter scrapes and the usage of a benchmark point."""

from __future__ import annotations

import pytest

from tools.measurement.gpu_usage import gpu_readings, gpu_usage

UUID = "GPU-00000000-0000-0000-0000-00000000000{}"


def scrape(*gpus: tuple[str, float, float, float], earlier: bool = False) -> str:
    """Exporter text with the utilization, power and energy of each GPU index."""
    names = (
        ("DCGM_FI_DEV_GPU_UTIL", "DCGM_FI_DEV_POWER_USAGE", "DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION")
        if earlier
        else (
            "DCGM_FI_DEV_GPU_UTIL_RATIO",
            "DCGM_FI_DEV_BOARD_POWER_WATTS",
            "DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL",
        )
    )
    lines = ["# HELP DCGM_FI_DEV_GPU_UTIL_RATIO GPU utilization as a ratio."]
    for index, utilization, power, energy in gpus:
        labels = f'gpu="{index}",UUID="{UUID.format(index)}",modelName="NVIDIA B200"'
        for name, value in zip(names, (utilization, power, energy), strict=True):
            lines.append(f"{name}{{{labels}}} {value}")
    lines.append('DCGM_FI_DEV_FB_FREE_BYTES{gpu="0"} 1.0')
    lines.append("process_open_fds 12")
    return "\n".join(lines) + "\n"


def test_readings_are_keyed_by_uuid():
    readings = gpu_readings(scrape(("0", 0.5, 700.0, 1000.0), ("1", 0.25, 300.0, 50.0)))

    assert readings == {
        UUID.format(0): {"utilization": 0.5, "power_w": 700.0, "energy_j": 1000.0},
        UUID.format(1): {"utilization": 0.25, "power_w": 300.0, "energy_j": 50.0},
    }


def test_readings_convert_names_before_dcgm_exporter_4_9():
    readings = gpu_readings(scrape(("0", 50.0, 700.0, 2_000_000.0), earlier=True))

    assert readings[UUID.format(0)] == {"utilization": 0.5, "power_w": 700.0, "energy_j": 2000.0}


@pytest.mark.parametrize("wanted", ["1", UUID.format(1)], ids=["index", "uuid"])
def test_readings_keep_only_the_wanted_gpus(wanted):
    readings = gpu_readings(scrape(("0", 0.5, 700.0, 1.0), ("1", 0.25, 300.0, 2.0)), [wanted])

    assert list(readings) == [UUID.format(1)]


RAMP = [
    (10.0, {"utilization": 0.0, "power_w": 100.0, "energy_j": 1000.0}),
    (12.0, {"utilization": 1.0, "power_w": 700.0, "energy_j": 1900.0}),
    (14.0, {"utilization": 1.0, "power_w": 700.0, "energy_j": 3300.0}),
]


def test_usage_integrates_busy_time_and_reads_the_energy_counter():
    usage = gpu_usage({("e0", "a"): RAMP}, 10.0, 14.0)

    assert usage["gpus"] == 1
    assert usage["allocated_gpu_s"] == pytest.approx(4.0)
    assert usage["busy_gpu_s"] == pytest.approx(3.0)
    assert usage["busy_share"] == pytest.approx(0.75)
    assert (usage["energy_j"], usage["energy_source"]) == (pytest.approx(2300.0), "counter")


def test_usage_counts_only_the_measured_span():
    usage = gpu_usage({("e0", "a"): RAMP}, 11.0, 13.0)

    assert usage["allocated_gpu_s"] == pytest.approx(2.0)
    assert usage["busy_gpu_s"] == pytest.approx(1.5)
    assert usage["energy_j"] == pytest.approx(1150.0)


def test_usage_sorts_readings_by_time():
    usage = gpu_usage({("e0", "a"): [RAMP[2], RAMP[0], RAMP[1]]}, 10.0, 14.0)

    assert usage["energy_j"] == pytest.approx(2300.0)


def test_usage_integrates_power_across_a_counter_reset():
    timeline = [
        (0.0, {"utilization": 0.5, "power_w": 100.0, "energy_j": 1000.0}),
        (2.0, {"utilization": 0.5, "power_w": 300.0, "energy_j": 5.0}),
        (3.0, {"utilization": 0.5, "power_w": 300.0, "energy_j": 305.0}),
    ]

    usage = gpu_usage({("e0", "a"): timeline}, 0.0, 3.0)

    assert (usage["energy_j"], usage["energy_source"]) == (pytest.approx(700.0), "mixed")


def test_usage_reports_unknown_energy_for_a_gpu_without_power_or_counter():
    timelines = {
        ("e0", "a"): [
            (0.0, {"utilization": 1.0, "power_w": 100.0}),
            (1.0, {"utilization": 1.0, "power_w": 100.0}),
        ],
        ("e0", "b"): [(0.0, {"utilization": 1.0}), (1.0, {"utilization": 1.0})],
    }

    usage = gpu_usage(timelines, 0.0, 1.0)

    assert usage["busy_gpu_s"] == pytest.approx(2.0)
    assert (usage["energy_j"], usage["energy_source"]) == (None, None)
    assert [gpu["energy_j"] for gpu in usage["per_gpu"]] == [pytest.approx(100.0), None]


def test_usage_sums_each_engine_and_all_engines():
    idle = [
        (10.0, {"utilization": 0.0, "power_w": 100.0}),
        (14.0, {"utilization": 0.0, "power_w": 100.0}),
    ]

    usage = gpu_usage({("e0", "a"): RAMP, ("e1", "b"): idle, ("e1", "c"): idle}, 10.0, 14.0)

    assert usage["gpus"] == 3
    assert usage["engines"]["e0"]["busy_share"] == pytest.approx(0.75)
    assert (usage["engines"]["e1"]["gpus"], usage["engines"]["e1"]["busy_share"]) == (2, 0.0)
    assert usage["engines"]["e1"]["energy_source"] == "power"
    assert usage["energy_j"] == pytest.approx(2300.0 + 800.0)
    assert usage["energy_source"] == "mixed"


def test_usage_shortens_the_window_of_a_gpu_that_misses_readings():
    usage = gpu_usage({("e0", "a"): RAMP[:2]}, 10.0, 14.0)

    assert (usage["per_gpu"][0]["window_s"], usage["per_gpu"][0]["readings"]) == (2.0, 2)


def test_usage_measures_busy_share_over_the_time_with_utilization():
    timeline = [
        (0.0, {"utilization": 1.0, "power_w": 100.0}),
        (1.0, {"utilization": 1.0, "power_w": 100.0}),
        (3.0, {"power_w": 100.0}),
    ]

    usage = gpu_usage({("e0", "a"): timeline}, 0.0, 3.0)

    assert (usage["allocated_gpu_s"], usage["busy_gpu_s"]) == (3.0, 1.0)
    assert usage["busy_share"] == pytest.approx(1.0)


def test_usage_without_utilization_reports_an_unknown_busy_share():
    timeline = [(0.0, {"power_w": 100.0}), (1.0, {"power_w": 100.0})]

    assert gpu_usage({("e0", "a"): timeline}, 0.0, 1.0)["busy_share"] is None


def test_usage_counts_a_gpu_without_readings_as_unknown_energy():
    usage = gpu_usage({("e0", "a"): RAMP, ("e0", "b"): []}, 10.0, 14.0)

    assert (usage["gpus"], usage["engines"]["e0"]["gpus"]) == (2, 2)
    assert (usage["energy_j"], usage["energy_source"]) == (None, None)
    assert usage["per_gpu"][1]["readings"] == 0


def test_usage_needs_a_reading():
    assert gpu_usage({("e0", "a"): []}, 0.0, 1.0) is None
