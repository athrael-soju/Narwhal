"""Tests for GPU readings from DCGM exporter scrapes and the usage of a benchmark point."""

from __future__ import annotations

import pytest

from tools.measurement.gpu_usage import gpu_readings, gpu_usage

UUID = "GPU-8f1c2d3e-4b5a-6978-8a9b-0c1d2e3f405{}"
A, B, C = (UUID.format(n) for n in range(3))
CURRENT = (
    ("DCGM_FI_DEV_GPU_UTIL_RATIO", "gauge", "GPU utilization as a ratio."),
    ("DCGM_FI_DEV_BOARD_POWER_WATTS", "gauge", "Board power draw in watts."),
    ("DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL", "counter", "Total energy since boot in joules."),
)
EARLIER = (
    ("DCGM_FI_DEV_GPU_UTIL", "gauge", "GPU utilization (in %)."),
    ("DCGM_FI_DEV_POWER_USAGE", "gauge", "Power draw (in W)."),
    (
        "DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION",
        "counter",
        "Total energy consumption since boot (in mJ).",
    ),
)


def scrape(*gpus: tuple[int, float, float, float], earlier: bool = False) -> str:
    """Exporter text with the utilization, power and energy of each GPU, family by family."""
    lines = []
    for field, (name, kind, help_text) in enumerate(EARLIER if earlier else CURRENT):
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
        for index, *values in gpus:
            labels = f'gpu="{index}",UUID="{UUID.format(index)}",modelName="NVIDIA B200"'
            lines.append(f"{name}{{{labels}}} {values[field]}")
    lines += ["# HELP DCGM_FI_DEV_FB_FREE_BYTES Free framebuffer memory in bytes."]
    lines += ["# TYPE DCGM_FI_DEV_FB_FREE_BYTES gauge"]
    lines += [f'DCGM_FI_DEV_FB_FREE_BYTES{{gpu="0",UUID="{A}"}} 1.0', "process_open_fds 12"]
    return "\n".join(lines) + "\n"


def test_readings_are_keyed_by_uuid():
    readings = gpu_readings(scrape((0, 0.5, 700.0, 1000.0), (1, 0.25, 300.0, 50.0)))

    assert readings == {
        A: {"utilization": 0.5, "power_w": 700.0, "energy_j": 1000.0},
        B: {"utilization": 0.25, "power_w": 300.0, "energy_j": 50.0},
    }


def test_readings_convert_names_before_dcgm_exporter_4_9():
    readings = gpu_readings(scrape((0, 50.0, 700.0, 2_000_000.0), earlier=True))

    assert readings[A] == {"utilization": 0.5, "power_w": 700.0, "energy_j": 2000.0}


@pytest.mark.parametrize("wanted", ["1", B], ids=["index", "uuid"])
def test_readings_keep_only_the_wanted_gpus(wanted):
    readings = gpu_readings(scrape((0, 0.5, 700.0, 1.0), (1, 0.25, 300.0, 2.0)), [wanted])

    assert list(readings) == [B]


@pytest.mark.parametrize("pod", ["", ',namespace="",pod=""'], ids=["no-pod", "empty-pod"])
def test_readings_skip_the_pod_series_of_a_shared_gpu(pod):
    device = f'gpu="0",UUID="{A}"'
    text = (
        f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{device}{pod}}} 0.4\n"
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{{device},namespace="example",pod="engine-1"}} 1.7\n'
    )

    assert gpu_readings(text)[A] == {"utilization": 0.4}


def test_readings_keep_a_pod_series_without_a_device_series():
    labels = f'gpu="0",UUID="{A}",namespace="example",pod="engine-1"'

    assert gpu_readings(f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{labels}}} 0.4\n")[A] == {"utilization": 0.4}


def test_readings_skip_a_series_without_a_gpu():
    assert gpu_readings("DCGM_FI_DEV_GPU_UTIL_RATIO 0.4\n") == {}


@pytest.mark.parametrize(
    ("labels", "key"), [('gpu="0"', "0"), (f'UUID="{A}"', A)], ids=["index", "uuid"]
)
def test_readings_key_a_series_by_its_one_gpu_label(labels, key):
    readings = gpu_readings(f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{labels}}} 0.4\n")

    assert readings == {key: {"utilization": 0.4}}


def test_readings_prefer_the_current_exporter_name():
    labels = f'gpu="0",UUID="{A}"'
    text = (
        f"DCGM_FI_DEV_GPU_UTIL{{{labels}}} 40\n"
        f"DCGM_FI_DEV_GPU_UTIL_RATIO{{{labels}}} 0.5\n"
        f"DCGM_FI_DEV_BOARD_POWER_WATTS{{{labels}}} 700.0\n"
        f"DCGM_FI_DEV_POWER_USAGE{{{labels}}} 650.0\n"
    )

    reading = gpu_readings(text)[A]

    assert (reading["utilization"], reading["power_w"]) == (0.5, 700.0)


RAMP = [
    (10.0, {"utilization": 0.0, "power_w": 100.0, "energy_j": 1000.0}),
    (12.0, {"utilization": 1.0, "power_w": 700.0, "energy_j": 1900.0}),
    (14.0, {"utilization": 1.0, "power_w": 700.0, "energy_j": 3300.0}),
]
IDLE = [
    (10.0, {"utilization": 0.0, "power_w": 100.0}),
    (14.0, {"utilization": 0.0, "power_w": 100.0}),
]


def test_usage_integrates_busy_time():
    usage = gpu_usage({("n1", A): RAMP}, 10.0, 14.0)

    assert (usage["allocated_gpu_s"], usage["busy_gpu_s"]) == (4.0, 3.0)


def test_usage_reads_the_energy_counter():
    usage = gpu_usage({("n1", A): RAMP}, 10.0, 14.0)

    assert (usage["energy_j"], usage["energy_source"]) == (2300.0, "counter")


def test_usage_counts_only_the_measured_span():
    usage = gpu_usage({("n1", A): RAMP}, 11.0, 13.0)

    assert (usage["allocated_gpu_s"], usage["busy_gpu_s"], usage["energy_j"]) == (2.0, 1.5, 1150.0)


def test_usage_ignores_readings_before_the_span():
    reset = (8.0, {"utilization": 0.0, "power_w": 100.0, "energy_j": 50_000.0})

    usage = gpu_usage({("n1", A): [reset, *RAMP]}, 12.0, 14.0)

    assert (usage["busy_gpu_s"], usage["energy_j"], usage["energy_source"]) == (
        2.0,
        1400.0,
        "counter",
    )


def test_usage_skips_two_readings_at_one_time():
    usage = gpu_usage({("n1", A): [RAMP[0], *RAMP]}, 10.0, 14.0)

    assert (usage["busy_gpu_s"], usage["energy_j"]) == (3.0, 2300.0)


def test_usage_outside_the_span_allocates_nothing():
    usage = gpu_usage({("n1", A): RAMP}, 20.0, 30.0)

    assert (usage["allocated_gpu_s"], usage["busy_share"]) == (0.0, None)


def test_usage_sorts_readings_by_time():
    usage = gpu_usage({("n1", A): [RAMP[2], RAMP[0], RAMP[1]]}, 10.0, 14.0)

    assert usage["energy_j"] == 2300.0


def test_usage_integrates_power_across_a_counter_reset():
    timeline = [
        (0.0, {"utilization": 0.5, "power_w": 100.0, "energy_j": 1000.0}),
        (2.0, {"utilization": 0.5, "power_w": 300.0, "energy_j": 5.0}),
        (3.0, {"utilization": 0.5, "power_w": 300.0, "energy_j": 305.0}),
    ]

    usage = gpu_usage({("n1", A): timeline}, 0.0, 3.0)

    assert (usage["energy_j"], usage["energy_source"]) == (700.0, "mixed")


def test_usage_reads_a_counter_that_has_not_moved():
    timeline = [
        (0.0, {"utilization": 0.0, "power_w": 100.0, "energy_j": 1000.0}),
        (1.0, {"utilization": 0.0, "power_w": 100.0, "energy_j": 1000.0}),
        (2.0, {"utilization": 0.0, "power_w": 100.0, "energy_j": 1200.0}),
    ]

    usage = gpu_usage({("n1", A): timeline}, 0.0, 2.0)

    assert (usage["energy_j"], usage["energy_source"]) == (200.0, "counter")


def test_usage_without_power_or_counter_has_unknown_energy():
    timelines = {("n1", A): IDLE, ("n1", B): [(10.0, {"utilization": 1.0}), (14.0, {})]}

    usage = gpu_usage(timelines, 10.0, 14.0)

    assert [gpu["energy_j"] for gpu in usage["per_gpu"]] == [400.0, None]
    assert (usage["energy_j"], usage["energy_source"]) == (None, None)


@pytest.mark.parametrize(
    "first",
    [{"utilization": 1.0, "power_w": 100.0}, {"utilization": 1.0}],
    ids=["first-with-power", "first-without-power"],
)
def test_usage_skips_a_field_the_exporter_left_out(first):
    timeline = [
        (0.0, first),
        (1.0, {"power_w": 100.0, "energy_j": 5.0}),
        (2.0, {"utilization": 1.0}),
    ]

    usage = gpu_usage({("n1", A): timeline}, 0.0, 2.0)

    assert (usage["busy_gpu_s"], usage["energy_j"]) == (0.0, None)


def test_usage_sums_each_engine():
    usage = gpu_usage({("n1", A): RAMP, ("n2", B): IDLE, ("n2", C): IDLE}, 10.0, 14.0)

    engine = usage["engines"]["n2"]
    assert (engine["gpus"], engine["busy_share"], engine["energy_j"]) == (2, 0.0, 800.0)


def test_usage_lists_the_gpus_by_engine():
    usage = gpu_usage({("n2", B): IDLE, ("n1", A): RAMP}, 10.0, 14.0)

    assert [gpu["engine"] for gpu in usage["per_gpu"]] == ["n1", "n2"]


def test_usage_sums_all_engines():
    usage = gpu_usage({("n1", A): RAMP, ("n2", B): IDLE, ("n2", C): IDLE}, 10.0, 14.0)

    assert (usage["gpus"], usage["energy_j"], usage["energy_source"]) == (3, 3100.0, "mixed")


@pytest.mark.parametrize(
    "timeline", [RAMP[:1], RAMP[:2], RAMP[1:]], ids=["single", "ends-early", "starts-late"]
)
def test_usage_with_partial_readings_has_unknown_energy(timeline):
    usage = gpu_usage({("n1", A): timeline}, 10.0, 14.0)

    assert (usage["energy_j"], usage["energy_source"]) == (None, None)


@pytest.mark.parametrize(
    ("timeline", "window"), [(RAMP[:2], 2.0), (RAMP[1:], 2.0)], ids=["ends-early", "starts-late"]
)
def test_usage_shortens_the_window_to_the_readings(timeline, window):
    usage = gpu_usage({("n1", A): timeline}, 10.0, 14.0)

    assert usage["per_gpu"][0]["window_s"] == window


def test_usage_measures_busy_share_over_the_time_with_utilization():
    timeline = [(10.0, {"utilization": 1.0}), (11.0, {"utilization": 1.0}), (14.0, {})]

    usage = gpu_usage({("n1", A): timeline}, 10.0, 14.0)

    assert (usage["allocated_gpu_s"], usage["busy_share"]) == (4.0, 1.0)


def test_usage_without_utilization_has_unknown_busy_share():
    timeline = [(0.0, {"power_w": 100.0}), (1.0, {"power_w": 100.0})]

    assert gpu_usage({("n1", A): timeline}, 0.0, 1.0)["busy_share"] is None


def test_usage_counts_a_gpu_without_readings_as_unknown_energy():
    usage = gpu_usage({("n1", A): RAMP, ("n1", B): []}, 10.0, 14.0)

    assert (usage["engines"]["n1"]["gpus"], usage["energy_j"]) == (2, None)


def test_usage_counts_the_readings_of_each_gpu():
    usage = gpu_usage({("n1", A): RAMP, ("n1", B): []}, 10.0, 14.0)

    assert [gpu["readings"] for gpu in usage["per_gpu"]] == [3, 0]


def test_usage_needs_a_reading():
    assert gpu_usage({("n1", A): []}, 0.0, 1.0) is None
