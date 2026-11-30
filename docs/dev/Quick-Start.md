---
description: Start four llama.cpp engines with narwhal deploy --target local on a clean Linux or WSL2 machine. They run on a GPU or the CPU and return a routed reply.
---

# Quick start on one workstation

`narwhal deploy init --target local` downloads a llama.cpp engine build and a small model. `narwhal deploy run --target local` starts four engines and a router on one machine. The engines run on an NVIDIA GPU, or on the CPU when the machine has none.

The fleet hands each request's KV cache from a prefill engine to a decode engine. It moves engines between the two roles as the load changes.

## Requirements

| | ERNIE-4.5-0.3B on the CPU | ERNIE-4.5-0.3B on a GPU | Qwen3.5-0.8B on the CPU | Qwen3.5-0.8B on a GPU |
| --- | --- | --- | --- | --- |
| Download | 0.3 GB | 1.0 GB | 0.6 GB | 1.3 GB |
| Disk after `init` | 0.3 GB | 2.1 GB | 0.6 GB | 2.3 GB |
| Memory four engines use | 1.5 GB of host memory | 4.4 GB of GPU memory | 2.4 GB of host memory | 5.5 GB of GPU memory |
| Available host memory `run` requires for four engines | 1,800 MiB | No check | 2,800 MiB | No check |
| `init`, downloads included, on a fast connection | 4 s | 16 s | 5 s | 8 to 26 s |
| First `run` after `init` | 2 s | 24 s | 3 s | 62 s |
| Later `run`, after `down` | 2 s | 4 s | 3 s | 5 s |

ERNIE-4.5-0.3B is the default model. Every figure comes from Linux hosts. The GPU columns used an NVIDIA GPU with the CUDA 12 build of the engine. The steps on this page also ran end to end under WSL2, on the CPU and on an NVIDIA GPU.

Both model files are 4-bit GGUF quantizations. While the fleet serves, each run keeps handed-over KV state in files under the run directory. They hold a few megabytes for ERNIE-4.5-0.3B and up to 0.5 GB for Qwen3.5-0.8B.

The host needs:

- Ubuntu or a comparable Linux distribution on x86-64, or Windows with [WSL2](https://learn.microsoft.com/windows/wsl/install) and an Ubuntu distribution
- Python 3.11.4 or newer with `venv`
- For a GPU, an NVIDIA driver that supports CUDA 12. `init` then downloads the CUDA 12 build of the engine together with its runtime libraries.

A request's prefill computes the KV cache of its prompt, and its decode generates the reply's tokens from that cache. Narwhal runs the two on different engines.

## Installing

Run every command in a Linux shell. On Windows, use a WSL2 Ubuntu shell.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
```

Run every later command from this directory with the virtual environment active. The run directory `runs/dev` is relative to it.

To skip installing, [open a codespace](https://codespaces.new/athrael-soju/Narwhal?quickstart=1) on the repository. It installs Narwhal from the checkout into `.venv` and puts it on the terminal's `PATH`. The commands on this page then run as written from the repository root.

A codespace has no GPU, so the engines run on the CPU. In the dev container on two CPU cores, four engines served 100 requests at a concurrency of 8. None failed, and the 95th-percentile time to first token was 3.4 s.

## Starting and removing

```bash
narwhal deploy init --target local
narwhal deploy run --target local
```

`init` writes the fleet file `runs/dev/fleet.yaml` and downloads the engine build and the model. `run` starts the fleet. `narwhal dev demo`, in the next section, does both in one command. The [`narwhal dev` reference](../cli/Dev.md) lists every command, option and fleet file field.

```bash
narwhal deploy down --target local --delete
```

`down --delete` stops the fleet and deletes `runs/dev` with its downloads and logs. `python -m pip uninstall narwhal-inference` then removes Narwhal itself.

## Watching roles change in one command

```bash
narwhal dev demo
```

`demo` writes the fleet file when `runs/dev` holds none, and starts the fleet when it is not up. It then sends long replies for 30 seconds and long prompts for 30 seconds, eight requests at a time. The live view shows the engines move to decode and back to prefill. When the load ends, `demo` prints what each phase sent and the roles it left. This run used eight engines on a CPU-only machine:

```json
{
  "status": "completed",
  "concurrency": 8,
  "phase_seconds": 30.0,
  "phases": [
    {"name": "long replies", "requests": 134, "failed": 0},
    {"name": "long prompts", "requests": 355, "failed": 0}
  ],
  "requests": 489,
  "failed": 0,
  "role_switches": 10,
  "split": {"prefill": 6, "decode": 2}
}
```

The fleet keeps running afterwards. `--phase-seconds` and `--concurrency` change the load, and [Reading the live view](Live-View.md) explains each figure.

## Writing the fleet file

```bash
narwhal deploy init --target local
```

`init` writes `runs/dev/fleet.yaml`, which names the default template and its SHA-256. It downloads the engine build and the model file into `runs/dev/assets` and checks each file's SHA-256 against the value the template pins:

```text
Wrote /home/you/runs/dev/fleet.yaml: template direct-ernie45-03b-v1.json
  downloaded llama-b12365-bin-ubuntu-x64.tar.gz
  downloaded ERNIE-4.5-0.3B-PT-Q4_K_M.gguf
Then: narwhal deploy plan --target local
```

`init` downloads the CUDA 12 build when it finds an NVIDIA driver, and the CPU build otherwise. `narwhal deploy plan --target local` prints each stage that `run` would run, and why.

| To change | `init` option | `spec.local` field |
| --- | --- | --- |
| The model | `--template direct-qwen35-08b-v1.json` | `template`, with its `templateSha256` |
| The engine build | `--accelerator none` for the CPU, or `--accelerator cuda` for the CUDA 13.5 build, for a driver with CUDA 13.5 support | `accelerator` |
| The number of engines, two to eight | `--engine-count 2` | `engineCount` |
| The ports, when another process uses 18000 or 18101 to 18104 | `--port-base 19000` | `portBase` |

A second `init` on the same directory with the same settings keeps the fleet file and downloads nothing. With other settings, it refuses and names each field that differs.

## Changing a setting

To change the number of engines, the model, the engine build or the ports, stop the fleet. Set the field from the table above in `runs/dev/fleet.yaml`, then run the fleet again. `run` keeps the files already downloaded. It downloads a file only when the new setting needs one. While the fleet is up, `run` refuses a changed fleet file.

```bash
narwhal deploy down --target local
# add engineCount: 8 under spec.local in runs/dev/fleet.yaml
narwhal deploy run --target local
```

For another model, set `template` and then `templateSha256` to the SHA-256 that `run` names when it refuses the old one.

One fleet runs at a time. `run` on a second run directory while a fleet is up reports `a fleet is already up in …` and starts nothing. A second fleet takes its own share of memory beside the first. `narwhal deploy run --target local --alongside` starts it anyway.

## Starting the fleet

```bash
narwhal deploy run --target local
```

`run` does these steps:

1. It checks the host.
2. It starts the engines.
3. It sends each engine one short request to measure its speed.
4. It starts the router at `http://127.0.0.1:18000`.
5. It sends one routed completion to verify the fleet.

Half of the engines, rounded down, start in the prefill role. The rest start in the decode role.

```text
The fleet is ready at http://127.0.0.1:18000; run /home/you/runs/dev/run-03020490194f.
```

A `run` on a fleet that is up and ready changes nothing.

## Sending a prompt

```bash
narwhal dev ask "What is the capital of France?"
```

```json
{
  "status": "answered",
  "reply": "The capital of France is Paris.",
  "ttft_s": 0.0697,
  "output_tokens": 8,
  "tokens_per_second": 116.6,
  "engines": {
    "prefill": "n2",
    "decode": "n3"
  }
}
```

`engines` names the engine that computed the prompt and the engine that generated the reply from the handed-over KV cache. This reply came from four engines on the CPU. `ask` decodes a single prompt greedily, with temperature 0, so the same prompt gets the same reply.

Both models have fewer than one billion parameters. Their replies read well, but their answers to simple factual questions are sometimes wrong.

The router serves the OpenAI completion and chat routes, so most OpenAI clients that use those routes work against it:

```bash
curl -s http://127.0.0.1:18000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model": "ERNIE-4.5-0.3B", "messages": [{"role": "user", "content": "Say hello."}]}'
```

For `Qwen3.5-0.8B`, add `"chat_template_kwargs": {"enable_thinking": false}` to the body, as `ask` does, to turn that model's reasoning output off.

## Sending many prompts and watching the fleet

In a second shell, change to the same directory, activate the same virtual environment and open the live view, which runs until you press Ctrl+C:

```bash
narwhal dev watch
```

In the first shell, send 2,000 built-in prompts with eight in flight:

```bash
narwhal dev ask --repeat 2000 --concurrency 8 --max-tokens 200
```

The live view shows:

- each engine's role and requests
- the latency
- the throughput

Long replies load the decode engines, and the router decides role changes from the last 30 seconds of load. [Reading the live view](Live-View.md) explains each figure.

When the prompts finish, `ask` prints their latency spread and throughput:

```json
{
  "status": "completed",
  "requests": 2000,
  "failed": 0,
  "concurrency": 8,
  "seconds": 91.2,
  "ttft_s": {"p50": 0.074, "p95": 0.485},
  "tpot_s": {"p50": 0.005, "p95": 0.006},
  "requests_per_second": 21.9,
  "output_tokens_per_second": 876.6,
  "replies_without_token_count": 0
}
```

This output is from the measured CPU host, where the run took 91 seconds. On the measured GPU host it took 78 seconds.

## Stopping

```bash
narwhal deploy down --target local
```

`down` stops the engines and the router. The run directory keeps the downloaded files and the last run's `run-…` directory. That directory holds the request journal, the slot files, and each stage's logs under `launch/stages`, such as `engine-N.log` and `router.log`. The next `run` removes the runs before it. `narwhal deploy run --target local` starts the fleet again. `narwhal deploy down --target local --delete` also deletes `runs/dev`.

## Troubleshooting

| Message | Action |
| --- | --- |
| `port 18000 is unavailable on 127.0.0.1` from `run` | Set `spec.local.portBase` in `runs/dev/fleet.yaml` to a free port that has four free ports after it, and repeat `run`. `run` keeps the downloaded files. |
| `host memory check failed` | Set `spec.local.engineCount` to `2` and repeat `run`. For a `Qwen3.5-0.8B` fleet, the default model in a new run directory needs less: `narwhal deploy init --target local --run runs/dev-ernie`, then `narwhal deploy run --target local --run runs/dev-ernie`. |
| `SHA-256 … differs from the pinned` | Repeat the command. It removed the file and downloads it once more. |
| `process exited before http://127.0.0.1:18101/health became healthy` during `run` | Read `launch/stages/engine-start/attempt-<n>/engine-N.log` with the highest attempt number, in the `run-…` directory in `runs/dev`. N is the port in the message less 18100, so 18101 is `engine-1.log`. The `cuda` build reports `CUDA error` on a driver without CUDA 13.5 support. In that case, run `narwhal deploy down --target local`, set `spec.local.accelerator` to `cuda12` or `none` in `runs/dev/fleet.yaml`, and repeat `run`. |
| `a fleet is already up in …` during `run` | Stop that fleet with the `narwhal deploy down --target local --run …` command the message names, then repeat `run`. |
| `the fleet file's settings differ from the … fleet's` | Run `narwhal deploy down --target local`, then repeat `run`. |
| `… does not exist; write it with narwhal deploy init --target local` | Run `narwhal deploy init --target local`, or change to the directory where you ran it. |
| `no fleet here; start one with narwhal deploy run --target local …` from `ask` or `watch` | Run `narwhal deploy run --target local`, or change to the directory where you ran it. |
| `run this instance with the Python environment that prepared it with narwhal deploy run --target local` | Activate the virtual environment that ran `run` first. |

## Differences from a deployed fleet

The quick-start fleet gives each engine a profile from a few short requests. Its admission is `open`. The router queues a request even when its predicted latency exceeds the targets. A deployed fleet's predictive admission refuses that request with HTTP 429.

The [deployment stages](../Deploy.md) add engine attestation, a profiling sweep and KV transfer evidence. [llama.cpp engines](Llama-Cpp-Engines.md) describes the engine settings, the KV handoff and the metrics.
