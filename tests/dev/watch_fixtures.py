"""A launched instance's state and metrics, as the dev watch view reads them."""

STATE = {
    "pools": {"prefill": ["n1"], "decode": ["n2", "n3", "n4"]},
    "resident": {
        "n1": {"prefill": 2, "decode": 0},
        "n2": {"prefill": 0, "decode": 1},
        "n3": {"prefill": 0, "decode": 0},
        "n4": {"prefill": 0, "decode": 0},
    },
    "ejected": ["n4"],
    "quarantined": ["n3"],
    "flips": [{"iid": "n2", "to": "decode"}, {"iid": "n3", "to": "decode"}],
    "control": {"flips": {"reactive:decode": 4, "reactive:prefill": 3}},
}


def metrics(served: int, tokens: int, ttft: tuple[int, int, int], failed: int = 0) -> str:
    fast, slow, total = ttft
    return (
        "# HELP narwhal_served_total Requests completed without error\n"
        f"narwhal_served_total {served}\n"
        f'narwhal_failed_total{{reason="engine_error"}} {failed}\n'
        f"narwhal_output_tokens_total {tokens}\n"
        f'narwhal_expired_total{{reason="deadline"}} 2\n'
        "narwhal_rejected_total 1\n"
        f'narwhal_tpot_seconds_bucket{{slo="0.5",le="0.05"}} {total}\n'
        f'narwhal_tpot_seconds_bucket{{slo="0.5",le="+Inf"}} {total}\n'
        f'narwhal_ttft_seconds_bucket{{slo="5",le="0.25"}} {fast}\n'
        f'narwhal_ttft_seconds_bucket{{slo="5",le="0.5"}} {slow}\n'
        f'narwhal_ttft_seconds_bucket{{slo="5",le="+Inf"}} {total}\n'
        "narwhal_ttft_seconds_count 9\n"
        "other_series 1\n"
    )
