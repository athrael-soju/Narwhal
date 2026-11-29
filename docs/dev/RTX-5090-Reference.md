---
description: Launch and verify four Qwen3.5-0.8B engines on one RTX 5090 with narwhal deploy --target local.
---

# RTX 5090 reference for Narwhal dev

Four Qwen3.5-0.8B GGUF engines run on one RTX 5090, on Ubuntu or Ubuntu under WSL2.

Prerequisites:

1. Complete the host setup in [vLLM, SGLang and TensorRT-LLM engines](../Dev-Runtime.md).
2. Complete the shared [CUDA runtime and model installation](CUDA-Runtime.md).

The reference runs with these settings:

| Setting | Value |
| --- | --- |
| Context limit per engine | 4,096 tokens, input plus output |
| Active sequences per engine | 4 |
| vLLM memory fraction per engine | 0.1 |
| Device share for all four engines | Up to 0.5 |
| Free VRAM required by `narwhal deploy run --target local` | Half the total VRAM plus 2,048 MiB |

## Selecting the RTX 5090 template

Export the packaged reference template:

```bash
mkdir -p runs
python - <<'PYTHON' > runs/rtx5090-template.json
from importlib.resources import files
print(files('narwhal.dev').joinpath('reference-v1.json').read_text())
PYTHON
```

The template pins:

- the GPU product, NVIDIA GeForce RTX 5090
- a minimum of 30,000 MiB total VRAM
- the same runtime and model hashes as the installed small-GPU template

## Launching and verifying the reference

1. Run `ip -brief -4 address`.
2. Find the Linux network interface that carries a single IPv4 address.
3. Write the fleet file:

    ```bash
    narwhal deploy init --target local --template runs/rtx5090-template.json
    ```

4. When the interface is not `eth0`, add `interface: <name>` under `spec.local` in `runs/dev/fleet.yaml`.
5. Start the fleet and check it:

    ```bash
    narwhal deploy run --target local
    narwhal deploy status --target local
    ```

`run` profiles the engines, starts the router and ends with the `verify` stage, which checks the 12 eligible directed KV transfers and one routed arithmetic request. `run` then reports `ready`.

Run later commands in the virtual environment that ran `run` first.

Default ports:

| Service | Port |
| --- | --- |
| Router | `127.0.0.1:18000` |
| Engine HTTP | 18101 and up |
| Attestation | 18201 and up |
| NIXL side channel | 5701 and up |

`spec.local.portBase` in the fleet file selects another [port layout](../cli/Dev.md#ports), and `--run` another run directory.

Send a routed chat completion:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"Qwen3.5-0.8B-GGUF-Q4_K_M","messages":[{"role":"user","content":"Reply with only the number: 2 + 3 = ?"}],"temperature":0,"max_tokens":32}'
```

The expected response content is `5`.

Forward metrics to Prometheus and Grafana with the [WSL2 monitoring example](../observability/04-WSL2.md).

## Replaying all three role splits

The `role_cycle` in the reference template fixes the token pool, random seeds, and workload order.

Replay prerequisites:

- a `ready` fleet that starts with two prefill and two decode engines (2P:2D)
- an active role controller
- the matching Narwhal checkout as the working directory
- the fleet's virtual environment as the active environment

Run the replay and stop the fleet:

```bash
python -m tools.measurement.dev_cycle --run runs/dev --dry-run
python -m tools.measurement.dev_cycle --run runs/dev
narwhal deploy down --target local --run runs/dev
```

The replay moves through the split sequence 2P:2D, 1P:3D, 2P:2D, 3P:1D, 2P:2D and takes about two minutes. It runs three phases:

| Phase | Input / output tokens | Requests | Requests/s | Maximum in flight |
| --- | :---: | :---: | :---: | :---: |
| Decode | 256 / 128 | 24 | 0.5 | 8 |
| Prefill steady | 3,840 / 1 | 35 | 1 | 8 |
| Prefill burst | 3,840 / 1 | 12 | 100 | 12 |

The replay passes when:

- the observed splits match the split sequence, with every move made by the role controller on the same engine processes
- every Decode and Prefill steady request meets the template's time to first token (TTFT) and time per output token (TPOT) budgets
- every Prefill burst request completes or returns an HTTP 429 response that cites the TTFT budget

The replay writes its records to a `cycle-*` directory in the run directory. `--out DIR` writes them to `DIR`, a fresh directory.

`summary.json` holds the observed splits, per-phase latency, and the acceptance result. Its `grafana_range` holds timestamps for the dashboard's `from` and `to` URL parameters. The other record files hold the template, effective fleet, source hashes, request rows, and router state.

Exit codes:

| Code | Meaning |
| :---: | --- |
| `0` | The role cycle and every phase passed |
| `1` | Setup or execution failed |
| `2` | A completed replay failed the role cycle or a phase |

## Inspecting the fleet

Read the router's live state and metrics:

```bash
curl http://127.0.0.1:18000/narwhal/state
curl http://127.0.0.1:18000/metrics
```

[Live router and scheduler state](../http-api/05-Live-State.md) describes the state document.

## Reference operating limits

The reference template sets these profiling, SLO and role-control values:

| Setting | Value |
| --- | --- |
| Initial split | 2P:2D |
| Profiled splits at startup | 1P:3D, 2P:2D, and 3P:1D |
| Prefill and decode sweep input | 128 to 3,840 tokens |
| Decode sweep concurrency | 1 and 2 |
| Decode sweep output | Up to 128 tokens |
| Sweep bound | The 4,096-token engine context limit |
| TTFT budget | 1 second |
| TPOT budget | 125 ms |
| Engine sampling interval | 100 ms |
| Role-change evaluation interval | 250 ms |
| Demand window for ordinary moves | 30 seconds |
| Confirmations for ordinary moves | 3 |

Fill one 30-second demand window with representative traffic between `run` reporting `ready` and any assessment of role changes.

To change the engine count, model, context length, or memory fractions:

1. Run `narwhal deploy down --target local`.
2. For the engine count or the memory fractions, set `spec.local.engineCount` or `spec.local.memory` in `runs/dev/fleet.yaml`. For the model or the context length, edit the exported `runs/rtx5090-template.json` and set `spec.local.templateSha256` to its new SHA-256, which `plan` and `run` name when they refuse the old one.
3. Run `narwhal deploy run --target local` on the target GPU.
