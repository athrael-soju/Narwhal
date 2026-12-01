---
description: Run vLLM, SGLang or TensorRT-LLM engines in Narwhal dev on one NVIDIA GPU, or one GPU per engine, under Ubuntu or WSL2.
---

# vLLM, SGLang and TensorRT-LLM engines in Narwhal dev

Narwhal dev runs two to eight independent engines and a router on one workstation, on Ubuntu natively or under WSL2. The [quick start](dev/Quick-Start.md) runs llama.cpp engines on a GPU or the CPU. This page runs vLLM, SGLang or TensorRT-LLM engines on one NVIDIA CUDA GPU, or [each on its own GPU](#running-each-engine-on-its-own-gpu). It adds engine attestation, measured profiles and KV transfer evidence. The [`narwhal dev` reference](cli/Dev.md) lists every command, option and fleet file field.

A run directory, `runs/dev` by default, holds the fleet file `fleet.yaml`. It also holds the instance that `narwhal deploy run --target local` writes from the fleet file. The instance records the model choice, runtime, GPU allocation, ports, profiles, and process identities. Model files come from the Hugging Face cache, from the downloads of `init` and `run`, or from paths in the fleet file's `spec.local`.

A template selects the backend, model, runtime pins, engine count, and memory budget. Narwhal installs four for vLLM, SGLang and TensorRT-LLM, and two for [llama.cpp engines](dev/Llama-Cpp-Engines.md#templates):

| Template | Backend and KV transfer | Model | Engines |
| --- | --- | --- | --- |
| `small-cuda-v1.json` | vLLM 0.30.0 with NIXL over UCX | Qwen3.5-0.8B Q4_K_M GGUF | 2 |
| `small-cuda-sglang-v1.json` | SGLang 0.5.23 with Mooncake over TCP | Qwen3.5-0.8B checkpoint in bfloat16 | 2 |
| `small-cuda-trtllm-v1.json` | TensorRT-LLM 1.4.0rc3 with UCX over TCP | Qwen3.5-0.8B checkpoint in bfloat16 | 2 |
| `reference-v1.json` | vLLM 0.30.0 with NIXL over UCX | Qwen3.5-0.8B Q4_K_M GGUF | 4 |

The three small templates start one prefill and one decode engine on an NVIDIA GPU. The [four-engine reference template](dev/RTX-5090-Reference.md) pins the RTX 5090.

## Preparing Ubuntu or WSL2

1. Install the NVIDIA driver for your host:

    - On native Ubuntu, install a driver compatible with the CUDA runtime you plan to use.
    - On WSL2, install the Windows driver from [NVIDIA's CUDA on WSL guide](https://docs.nvidia.com/cuda/wsl-user-guide/).

2. Keep the checkout, the model, the virtual environment, and the run directory on the Linux filesystem.
3. Run every command from an Ubuntu shell, inside WSL2 on a Windows host.
4. Show the GPU and the IPv4 interfaces:

    ```bash
    nvidia_smi=$(command -v nvidia-smi || printf '%s' /usr/lib/wsl/lib/nvidia-smi)
    "$nvidia_smi" --query-gpu=name,uuid,memory.total,memory.used,driver_version --format=csv
    ip -brief -4 address
    ```

5. Record the name of the interface for KV transfer, `eth0` by default. Pick one with exactly one IPv4 address that is not a bridge such as `docker0`. On a bridge, vLLM engines fail to start with `NIXL_ERR_BACKEND`.

## Installing the runtime and model

For the small vLLM template, install the pinned vLLM, Torch, NIXL, Transformers, GGUF loader, model, and tokenizer with the [CUDA runtime and model steps](dev/CUDA-Runtime.md). For the SGLang template, follow [Running SGLang engines](#running-sglang-engines).

## Template and GPU allocation

A template states the GPU memory of its engines in MiB or as fractions of the GPU.

The three small templates state the memory in MiB. In the vLLM and SGLang templates, `allocation.engine_memory_mib` is `2867` for each engine. `allocation.device_memory_mib` bounds all engines together and the whole-device memory growth during startup. It is `7168` in the vLLM template and `9728` in the SGLang template. The TensorRT-LLM template sets `engine_memory_mib` to `6144` and `device_memory_mib` to `13312`.

`run` converts both values to fractions of the GPU it finds, rounded up to four places. It writes them beside the MiB values in the run directory's `template.json`, as `gpu_memory_utilization` for each engine and `device_allowance` for all of them. The allowance is at least the engine fraction times the engine count. For the vLLM template the fractions are `0.35` and `0.875` on a GPU of 8 GiB, and `0.0875` and `0.2188` on a GPU of 32 GiB.

`engineMiB` and `deviceMiB` under `spec.local.memory` in the fleet file override the two values. The device memory must cover the memory of every engine together.

The reference template states fractions: `allocation.gpu_memory_utilization` for each engine and `allocation.device_allowance` for all of them. `engineFraction` and `deviceFraction` under `spec.local.memory` set them. On a template that states MiB, set both fraction fields to size the engines as fractions. On the reference template, set both MiB fields to size them in MiB.

Each backend receives the fraction as a different option:

- A vLLM engine receives `--gpu-memory-utilization`, the share of total VRAM for the process. It covers model weights, runtime overhead and KV cache.
- An SGLang engine receives `--mem-fraction-static`. SGLang applies it to the VRAM that is free when the engine starts. An engine on a GPU with other memory in use receives less than its MiB value. The second engine receives a smaller budget than the first.
- A TensorRT-LLM engine receives `--free_gpu_memory_fraction`. The launcher bounds its KV cache as [Launch settings for every backend](configuration/05-Engine-Launch.md#launch-settings-for-every-backend) describes.

The template sets `runtime.memory_reserve_mib` to `3072`.

Under WSL2, every SGLang engine receives the first engine's budget, so the engines can overcommit the GPU. Stop the fleet. Set `engineMiB` and `deviceMiB` together in `spec.local.memory`, and lower `engineMiB` until every engine starts.

`run` requires free VRAM equal to the fleet's allowance plus the template's `gpu.reserve_mib`. That is about 7,680 MiB for the small vLLM template. It is about 10,240 MiB for the small SGLang template and about 13,824 MiB for the small TensorRT-LLM template. Each engine starts only when free VRAM covers its fraction of total VRAM. Startup fails when whole-device memory use grows by more than the device allowance times total VRAM.

The small templates set development SLO targets. `slo.ttft_s` is 5 seconds for time to first token (TTFT). `slo.tpot_s` is 500 ms for time per output token (TPOT). Replace these placeholder targets with values measured on your card.

A custom template sets the model, runtime, context length, profiling sweep, and reserve. Its `gpu.product` field pins the GPU product name, and `gpu.minimum_total_mib` pins the minimum total VRAM. An SGLang template with the `mooncake` connector also sets `runtime.decode_cuda_graph_memory_gb`, the memory a prefill-launched engine reserves when it switches to decode. `runtime.ready_seconds` sets how long `run` waits for each engine to answer `/health`, `180` seconds by default.

`runtime.max_num_seqs` caps each engine's running requests. An SGLang template accepts 1 to 256 and defaults to 256. If `run` stops at attestation with `The engine serves at most <n> running requests`:

1. Stop the fleet.
2. Set `runtime.max_num_seqs` to `<n>` in the template.
3. Set `spec.local.templateSha256` to the template's new SHA-256. `run` names it when it refuses the old one.
4. Run again.

Create a custom template:

1. Export an installed template:

    ```bash
    mkdir -p runs
    python - <<'PYTHON' > runs/small-cuda-template.json
    from importlib.resources import files
    print(files('narwhal.dev').joinpath('small-cuda-v1.json').read_text())
    PYTHON
    ```

2. Edit the exported file.
3. Write a fleet file for it with
   `narwhal deploy init --target local --template runs/small-cuda-template.json --run runs/dev-custom`.
   `init` writes the template's absolute path into the fleet file. A relative path that you write there yourself is relative to the fleet file's directory.

## Starting and verifying the fleet

Write the fleet file for the small vLLM template:

```bash
narwhal deploy init --target local --template small-cuda-v1.json
```

When the interface from `ip` is not `eth0`, add `interface: <name>` under `spec.local` in `runs/dev/fleet.yaml`. Then start the fleet and check it:

```bash
narwhal deploy run --target local
narwhal deploy status --target local
```

[`narwhal dev`](cli/Dev.md#running-the-fleet) lists what `run` checks, starts and profiles.

`run` ends with the [`verify` stage](cli/Dev.md#verifying-the-fleet), which:

1. Runs preflight over every eligible directed KV path.
2. Sends a routed arithmetic request.
3. Saves the router and engine metrics.
4. Checks router readiness. `run` then reports `ready`.

Run every later command in the Python environment that ran `run` first.

`run` prints the router's address and the `run-*` directory when the fleet is ready, and preparation, profiling, and error diagnostics to stderr.

For scripts, `--format json` returns [versioned command results and automation exit codes](Command-Results.md).

Read the router's state and metrics at its default address:

```bash
curl http://127.0.0.1:18000/narwhal/state
curl http://127.0.0.1:18000/metrics
```

The [WSL2 monitoring setup](observability/04-WSL2.md) forwards these metrics to Prometheus and Grafana on a separate host.

`spec.local.portBase` in the fleet file selects a different [port layout](cli/Dev.md#ports), and `--run` on any command targets another run directory.

## Running SGLang engines

The installed `small-cuda-sglang-v1.json` template runs one prefill and one decode SGLang engine with the Qwen3.5-0.8B checkpoint, each running at most 4 requests at once. The engines transfer KV through Mooncake over TCP. The template launches the engines with `--decode-attention-backend flashinfer`, as discovery does for SGLang 0.5.23 in [SGLang runtime fields](configuration/05-Engine-Launch.md#sglang-runtime-fields).

1. Install the system libraries that Mooncake needs:

    ```bash
    sudo apt-get update
    sudo apt-get install -y libibverbs1 ibverbs-providers libnuma1
    ```

2. Install a CUDA 13 toolkit from [NVIDIA's CUDA installation guide for Linux](https://docs.nvidia.com/cuda/cuda-installation-guide-linux/), or from the [CUDA on WSL guide](https://docs.nvidia.com/cuda/wsl-user-guide/) under WSL2. Export the toolkit root as `CUDA_HOME` in each shell that runs `narwhal deploy`, and check that `nvcc` reports release 13 and `lib64/libcudart.so` exists:

    ```bash
    export CUDA_HOME=/usr/local/cuda  # replace with the CUDA 13 toolkit root
    "$CUDA_HOME/bin/nvcc" --version
    ls "$CUDA_HOME/lib64/libcudart.so"
    ```

3. Install Narwhal and the pinned packages in a fresh virtual environment:

    ```bash
    python3.12 -m venv .venv-sglang
    source .venv-sglang/bin/activate
    python -m pip install .
    python -m pip install 'sglang==0.5.23' 'mooncake-transfer-engine-cuda13==0.3.13.post1' \
      'torch==2.14.1' 'transformers==5.19.0'
    ```

4. Download the checkpoint into the Hugging Face cache:

    ```bash
    hf download Qwen/Qwen3.5-0.8B --revision 2fc06364715b967f1860aea9cf38778875588b17
    ```

5. Export the template and write a fleet file for it:

    ```bash
    mkdir -p runs
    python - <<'PYTHON' > runs/small-cuda-sglang-template.json
    from importlib.resources import files
    print(files('narwhal.dev').joinpath('small-cuda-sglang-v1.json').read_text())
    PYTHON
    narwhal deploy init --target local --run runs/dev-sglang \
      --template runs/small-cuda-sglang-template.json
    ```

6. Set `spec.local.interface` in `runs/dev-sglang/fleet.yaml` as in [Starting and verifying the fleet](#starting-and-verifying-the-fleet), then start the fleet:

    ```bash
    narwhal deploy run --target local --run runs/dev-sglang
    ```

    Under WSL2, when an engine fails to start, lower `spec.local.memory.engineMiB` as [Template and GPU allocation](#template-and-gpu-allocation) describes.

## Running TensorRT-LLM engines

The installed `small-cuda-trtllm-v1.json` template runs one prefill and one decode TensorRT-LLM engine with the Qwen3.5-0.8B checkpoint, each running at most 4 requests at once. The engines transfer KV through UCX over TCP. Narwhal and the engines run inside the TensorRT-LLM release container, which provides TensorRT-LLM 1.4.0rc3 and its CUDA libraries.

1. Download the checkpoint into the Hugging Face cache on the host:

    ```bash
    hf download Qwen/Qwen3.5-0.8B --revision 2fc06364715b967f1860aea9cf38778875588b17
    ```

2. From the checkout, start the container with the host network, IPC and PID namespaces, the Hugging Face cache and the checkout:

    ```bash
    docker run -it --rm --gpus '"device=0"' --network host --ipc host --pid host \
      --ulimit memlock=-1:-1 -v "$HOME/.cache/huggingface:/root/.cache/huggingface" \
      -v "$PWD:/work" -w /work nvcr.io/nvidia/tensorrt-llm/release:1.4.0rc3 bash
    ```

    Replace `0` with the index of the GPU the engines use. For [engines on their own GPUs](#running-each-engine-on-its-own-gpu), list one index per engine, such as `'"device=0,1,2"'`.

3. Inside the container, install Narwhal in a virtual environment that sees the container's TensorRT-LLM:

    ```bash
    python3 -m venv --system-site-packages .venv-trtllm
    source .venv-trtllm/bin/activate
    python -m pip install .
    ```

4. Export the template and write a fleet file for it:

    ```bash
    mkdir -p runs
    python - <<'PYTHON' > runs/small-cuda-trtllm-template.json
    from importlib.resources import files
    print(files('narwhal.dev').joinpath('small-cuda-trtllm-v1.json').read_text())
    PYTHON
    narwhal deploy init --target local --run runs/dev-trtllm \
      --template runs/small-cuda-trtllm-template.json
    ```

5. Set `spec.local.interface` in `runs/dev-trtllm/fleet.yaml` as in [Starting and verifying the fleet](#starting-and-verifying-the-fleet), then start the fleet:

    ```bash
    narwhal deploy run --target local --run runs/dev-trtllm
    ```

    On its first start, each engine compiles its kernels before it answers `/health`. The template's `runtime.ready_seconds` gives each engine 900 seconds to become healthy, in place of the default 180.

## Running each engine on its own GPU

On a host with several NVIDIA GPUs, several UUIDs in `spec.local.gpus` run each engine on its own GPU, as [One GPU per engine](cli/Dev.md#one-gpu-per-engine) describes. The engines form no `shared_device` group, so an engine can leave the router and rejoin it while the fleet runs.

1. Install the runtime and model for your template, as the sections above describe.
2. List the GPUs:

    ```bash
    nvidia-smi --query-gpu=index,name,uuid,memory.total,memory.used --format=csv
    ```

3. Write a fleet file for three engines:

    ```bash
    narwhal deploy init --target local --run runs/dev-gpus \
      --template small-cuda-v1.json --engine-count 3
    ```

    For the SGLang or TensorRT-LLM template, name the exported template with `--template` instead.

4. In `runs/dev-gpus/fleet.yaml`, list the UUIDs of the first three GPUs under `spec.local.gpus`, and set `spec.local.interface` when it is not `eth0`. Keep the `templateSha256` line that `init` wrote, left out here:

    ```yaml
    apiVersion: narwhal-inference.com/v1alpha1
    kind: NarwhalFleet
    metadata:
      name: fleet
    spec:
      local:
        template: small-cuda-v1.json
        engineCount: 3
        interface: eth0  # replace with the interface reported by ip
        gpus:  # replace with the UUIDs nvidia-smi lists
          - GPU-11111111-1111-1111-1111-111111111111
          - GPU-22222222-2222-2222-2222-222222222222
          - GPU-33333333-3333-3333-3333-333333333333
    ```

5. Start and verify the fleet:

    ```bash
    narwhal deploy run --target local --run runs/dev-gpus
    ```

The router refuses a removal that would leave fewer than `controller.min_prefill` plus `controller.min_decode` engines. That is 2 in the installed templates, so remove an engine only from a fleet of three or more.

### Removing and rejoining an engine

The engines of a fleet are `n1` to `n<count>`, and the router listens at `http://127.0.0.1:18000` with the installed ports.

1. Read the `run-*` directory from `lifecycle.json`, and choose the engine:

    ```bash
    FLEET_DIR=runs/dev-gpus
    RUN_DIR=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["run"])' \
      "$FLEET_DIR/lifecycle.json")
    ROUTER_URL='http://127.0.0.1:18000'
    IID='n3'
    NARWHAL_ROUTER_TOKEN=$(cat "$FLEET_DIR/router-token")
    ```

    The fleet's router takes its [control token](HTTP-API.md#control-token) from `NARWHAL_ROUTER_TOKEN` when `run` runs with one set. Otherwise it takes the token from `router-token` in the run directory, which `run` writes once at mode 0600. `run` refuses a `NARWHAL_ROUTER_TOKEN` that is not a valid token.

If you exported your own token when `run` ran, keep it and leave out the `NARWHAL_ROUTER_TOKEN=` line. The `router-token` file is then missing or holds another token.

2. Save the engine's entry from the run's fleet file:

    ```bash
    python3 - "$RUN_DIR/fleet.json" "$IID" > "$RUN_DIR/$IID.json" <<'PY'
    import json
    import sys

    fleet = json.load(open(sys.argv[1]))
    print(json.dumps(next(e for e in fleet["engines"] if e["iid"] == sys.argv[2])))
    PY
    ```

3. Remove the engine:

    ```bash
    curl -sS -X DELETE "$ROUTER_URL/narwhal/engines/$IID?deadline_s=300" \
      -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
      -o "$RUN_DIR/leave-response.json" -w '%{http_code}\n'
    ```

    HTTP 200 means the engine left at once, and HTTP 202 that it is draining. To wait for a draining engine or read a refusal, follow [Drain and remove the engine](operate/08-Joining-and-Removing-Engines.md#drain-and-remove-the-engine). The engine keeps running, and the router sends it no requests. Keep it running to rejoin it. `narwhal deploy down --target local` stops it with the fleet.

4. Rejoin the engine with its saved entry:

    ```bash
    curl -sS -X POST "$ROUTER_URL/narwhal/engines" \
      -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
      -H 'content-type: application/json' -d @"$RUN_DIR/$IID.json" \
      -o "$RUN_DIR/join-response.json" -w '%{http_code}\n'
    ```

    HTTP 200 means the engine joined. The run's profile store still holds the engine's profile for the same process, so the rejoin needs no profiling, store merge or fleet file change. On HTTP 409, `error` in the response names the refusal or the failed checks, as [Request the join](operate/08-Joining-and-Removing-Engines.md#request-the-join) describes.

5. Check that `GET /narwhal/engines` lists the engine again:

    ```bash
    curl -fsS "$ROUTER_URL/narwhal/engines"
    ```

    After one removal and one rejoin, `generation` is `2`.

## Inspecting and stopping the fleet

The `run-*` directory that `run` prints holds:

| Content | Path |
| --- | --- |
| Routed response | `launch/stages/verify/attempt-*/completion.json` |
| Whole-device memory samples | `up-memory.jsonl` |
| Request journal | `journal.jsonl` |
| Teardown record | `teardown.json` |
| Model loading and engine requests | `launch/stages/engine-prepare/engine-*/attempt-*/engine-*/startup.log` |
| Probe and fit outcomes | `launch/stages/profile/attempt-*/profile-*.log` |
| Runtime, profile, and transfer checks | `launch/stages/verify/attempt-*/preflight.log` |

Stop the fleet. For a fleet in another run directory, such as `runs/dev-sglang` or `runs/dev-trtllm`, pass its `--run` to both commands:

```bash
narwhal deploy down --target local
narwhal deploy status --target local
```

`down` reports `stopped` for the recorded process groups.

The next `run` writes a new `run-*` directory. A `run` that failed or stopped [resumes](cli/Dev.md#resuming-an-interrupted-run) in its `run-*` directory.

For a runtime change or engine restart, run `down` and then `run`.

## Stage deadlines and recovery

The [stages](cli/Dev.md#stages-and-recovery) of `narwhal deploy run --target local` run helper commands with time budgets. `NARWHAL_STAGE_TIMEOUT_SECONDS` sets the budget for every helper.

`NARWHAL_STAGE_<NAME>_TIMEOUT_SECONDS` sets the budget for one helper. `<NAME>` is the helper's name in uppercase, with hyphens replaced by underscores.

Helpers and default budgets:

| Helper | Work | Default budget |
| --- | --- | --- |
| `engine-<n>` | Runtime check for engine `n` | 300 seconds |
| `native-start-shared` | Native shared startup | `runtime.ready_seconds` for each engine, 180 seconds by default |
| `native-start` | Native startup of engines on their own GPUs | `runtime.ready_seconds` for each engine, 180 seconds by default |
| `attest-<n>` | Attestation capture for engine `n` | 300 seconds |
| `profile-<p>p<d>d` | Profiling a role split with `p` prefill and `d` decode engines | 300 seconds |
| `profile-merge` | Merging the role-split profiles, when `run` profiles more than one split | 300 seconds |
| `preflight` | Directed KV preflight in the `verify` stage | 300 seconds |

Override the startup and preflight budgets:

```bash
NARWHAL_STAGE_NATIVE_START_SHARED_TIMEOUT_SECONDS=900 \
  NARWHAL_STAGE_PREFLIGHT_TIMEOUT_SECONDS=120 narwhal deploy run --target local
```

A budget covers the helper's work, its imports, and subprocess startup. Each profiled role split gets a fresh budget.

Each HTTP health request times out after 2 seconds, and the routed verification request times out after 30 seconds.

`run` stops the helper's supervised processes, and the processes that its current stage started, when:

- a helper's budget expires
- `run` receives SIGINT (Ctrl-C) during a stage
- `run` receives SIGTERM during a stage

Cleanup runs in two steps:

1. `run` sends SIGTERM and waits up to `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS`, 10 seconds by default.
2. `run` sends SIGKILL to surviving processes and waits up to `NARWHAL_STAGE_KILL_GRACE_SECONDS`, 5 seconds by default.

Both grace periods add to the execution budget.

Files next to each helper log:

| File | Content |
| --- | --- |
| `*.command.json` | The helper's command line |
| `*.stdout`, `*.stderr` | The helper's private output |
| `*.stage.json` | The budget, wall-clock start, elapsed time, exit status, process identities, cleanup escalation, and surviving PIDs |

When a stage of `run` fails, the failed stage stops what it started, the stages that passed keep their processes, and `lifecycle.json` records the failure.

When `verify` fails, `run` exits 1 and the attempt directory stays. `status` reports `degraded` with the failed stage until a later `run` passes `verify` or `down` completes.

Recover from a failed stage of `run`, with `PATH` as the run directory:

1. Read the failed helper's output.
2. Run `narwhal deploy status --target local --run PATH`.
3. Repair the cause and run `narwhal deploy run --target local --run PATH`, which resumes at the failed stage. To start a new process generation instead, run `narwhal deploy down --target local --run PATH` first.

If `status` or `down` lists surviving PIDs, [inspect each one by hand](dev/Recovery-and-Qualification.md) against its recorded boot ID, start tick, and process group.


