---
description: Run a development fleet on one workstation with narwhal deploy --target local, and exercise it with narwhal dev ask, watch and demo.
---

# `narwhal dev`

A development fleet runs on one workstation, on Linux natively or under WSL2. It uses the same `narwhal deploy` commands as a deployed fleet, with `--target local`. Three `narwhal dev` commands exercise it: `ask`, `watch` and `demo`. To get a fleet running in one command, run `narwhal dev demo`.

A dev template pins the model, the runtime, the memory budget and the ports. The llama.cpp templates start their engines directly, on a GPU or on the CPU. [The quick start](../dev/Quick-Start.md) covers that path. The other templates launch native vLLM, SGLang or TensorRT-LLM engines with their attestation sidecars, on one NVIDIA CUDA GPU or [one GPU per engine](#one-gpu-per-engine). To set up the host for those, follow [vLLM, SGLang and TensorRT-LLM engines](../Dev-Runtime.md).

| Template | Engine | Engines | Model input |
| --- | --- | --- | --- |
| [`direct-ernie45-03b-v1.json`](../dev/Llama-Cpp-Engines.md#templates), the default | llama.cpp | 2 prefill, 2 decode | GGUF file that `init` downloads |
| [`direct-qwen35-08b-v1.json`](../dev/Llama-Cpp-Engines.md#templates) | llama.cpp | 2 prefill, 2 decode | GGUF file that `init` downloads |
| `small-cuda-v1.json` | vLLM | 1 prefill, 1 decode | GGUF file |
| [`small-cuda-sglang-v1.json`](../Dev-Runtime.md#running-sglang-engines) | SGLang with Mooncake | 1 prefill, 1 decode | Checkpoint directory |
| [`small-cuda-trtllm-v1.json`](../Dev-Runtime.md#running-tensorrt-llm-engines) | TensorRT-LLM with UCX | 1 prefill, 1 decode | Checkpoint directory |
| [`reference-v1.json`](../dev/RTX-5090-Reference.md), for an RTX 5090 | vLLM | 2 prefill, 2 decode | GGUF file |

## Running the fleet

Run every command with the Python environment that installed Narwhal:

```bash
narwhal deploy init --target local
narwhal deploy plan --target local
narwhal deploy run --target local
narwhal dev ask "What is the capital of France?"
narwhal deploy status --target local
narwhal deploy down --target local
```

On the local target, `--run` defaults to `runs/dev` and `--fleet` to `fleet.yaml` in the run directory, the file `init` writes there.

| Command | Operation |
| --- | --- |
| `init` | Writes `fleet.yaml` into the run directory with `spec.local.template` and the template's SHA-256. It then downloads what the template pins into `assets` and checks each file's SHA-256. For a llama.cpp template that is the llama.cpp build and the GGUF file. For the other templates it is the model and tokenizer files that the Hugging Face cache does not hold. `--template` names another installed template, by file name, or a template file. `--engine-count`, `--port-base`, `--accelerator` and `--model` write the matching `spec.local` field. `init` keeps a fleet file that is already there when it is the same. When it differs, `init` refuses and names each field that differs. |
| `plan` | Checks the fleet file and prints each stage, whether `run` would run or skip it, and why. It refuses a fleet file whose settings differ from the fleet that is up, because `run` would write the instance again. |
| `run` | Writes the instance from the fleet file when its settings changed, and downloads what is missing. It checks the host against the template. The checks cover model and tokenizer checksums, runtime packages and the GGUF plugin hashes that a vLLM template pins. They also cover the GPU, the network interface and free ports. Then it runs the [stages](#stages-and-recovery) up to `verify`. It skips each stage whose recorded result still holds, so a run on a fleet that is up and ready changes nothing. While another local fleet is up, `run` starts nothing and names that fleet. `--alongside` starts this fleet beside it. The fleet ends `ready`. |
| `status` | Reports the fleet's state from the next table, each stage of the run record and each live check. |
| `down` | Sends SIGTERM to each recorded process group and SIGKILL to members still running 10 seconds later. The router gets its stop timeout instead: `serving.graceful_timeout_s` from the run's `fleet.json`, 30 seconds by default, plus 10 seconds. A `run` that starts the router again stops the earlier router the same way. With `--delete`, then deletes the run directory with its downloads and logs. |

| State | Condition |
| --- | --- |
| `starting` | `run` is running. |
| `launched` | Every engine, sidecar and router process runs. Every engine and the router answer `/health`. The router answers `/ready`. No `verify` has passed in this run. |
| `ready` | The `launched` conditions hold, and the `verify` stage passed. For engines a template launches, its KV evidence still verifies against the running engines. |
| `degraded` | `problems` lists a failed condition, a surviving process, or the stage the last `run` failed at. |
| `stopped` | `down` stopped the fleet, or a failed `run` left none of its processes running and none survive, or nothing has run. |

To authenticate engine requests, export `NARWHAL_ENGINE_API_KEY` before `run` and keep it set for later commands. `run` passes it to the engines, which read it from `LLAMA_API_KEY` on llama.cpp templates. It also sets `engine.engine_api_key_env` in the router's fleet file, so the profiler, preflight and router send it. A [monitoring stack](../observability/04-WSL2.md)'s Prometheus sends no engine key. When an engine answers its metrics route with HTTP 401 or 403 without the key, `verify` prints one line that says so, and Prometheus reads those engines as down.

The router needs a [control token](../HTTP-API.md#control-token) for its join, removal, drain and readmission routes. `run` passes the router `NARWHAL_ROUTER_TOKEN` when that is set. Otherwise it passes the run directory's own token, which it draws once and keeps at mode 0600 in `router-token`. Before it starts anything, `run` refuses a set `NARWHAL_ROUTER_TOKEN` that is not a valid token. Send the token the router took with a control request: `Authorization: Bearer $NARWHAL_ROUTER_TOKEN` when you exported one, or else `Authorization: Bearer $(cat runs/dev/router-token)`.

## The fleet file

A local fleet file is a [NarwhalFleet](../deploy/NarwhalFleet.md) that needs only `spec.local.template`:

```yaml
apiVersion: narwhal-inference.com/v1alpha1
kind: NarwhalFleet
metadata:
  name: fleet
spec:
  local:
    template: direct-ernie45-03b-v1.json
```

`init` also writes `templateSha256`. `plan` and `run` refuse a template whose file has a different SHA-256. Every other field overrides the template. Paths are relative to the fleet file's directory.

| Field | Default | Description |
| --- | --- | --- |
| `spec.local.template` | | An installed template's file name, or a template file's path. |
| `spec.local.templateSha256` | | The template file's SHA-256. |
| `spec.local.engineCount` | The template's, `2` in the small templates and `4` in the others | Engines, 2 to 8. |
| `spec.local.portBase` | The template's ports | Base of the [port layout](#ports). |
| `spec.local.model` | The Hugging Face cache's copy, or the file `init` downloads | A GGUF file, or for an SGLang or TensorRT-LLM template a checkpoint directory, matching the template's checksums. |
| `spec.local.accelerator` | `auto` | llama.cpp only. The engine build to download: `auto` selects by the host's devices, `none` keeps the model on the CPU, and another value names a build the template pins. |
| `spec.local.engineBinary` | The build `init` downloads | llama.cpp only. An engine server executable of the pinned build. |
| `spec.local.tokenizerDir` | The Hugging Face cache's copy, or the files `init` downloads | Launched engines only. The directory with the tokenizer files and `config.json`, matching the template's checksums. |
| `spec.local.gpus` | The only GPU `nvidia-smi` lists | Launched engines only. Physical GPU UUIDs. One entry is the GPU that every engine shares. With several entries, engine `n` runs on the `n`th, as in [One GPU per engine](#one-gpu-per-engine). |
| `spec.local.interface` | `eth0` | Launched engines only. The KV transfer interface, which needs exactly one IPv4 address. |
| `spec.local.memory` | The template's | Launched engines only. `engineMiB` and `deviceMiB`, or `engineFraction` and `deviceFraction`, as the [memory budget](#memory) below. |
| `spec.slo` | The template's | `ttftS` and `tpotS`, and `routerOverheadS`, as the [SLO fields](../deploy/NarwhalFleet.md). Without `ttftS` and `tpotS`, the template's targets hold. |
| `spec.controller`, `spec.serving`, `spec.recovery` | The template's | The router's settings, with the keys of a deployed fleet. |
| `spec.profiling` | The template's | Launched engines only. `prefillLens`, `decodeInputLens`, `decodeConcurrency` and `warmupRequests` of the profiling sweep. |

`plan` and `run` refuse the fields of the other targets. Where a local field replaces one, the refusal names it:

- `spec.ssh` becomes `spec.local`.
- `spec.engines` becomes `spec.local.model`, `engineCount`, `portBase` and `gpus`.
- `spec.controlTokenSecret` becomes `router-token` or `NARWHAL_ROUTER_TOKEN`.

`spec.routers`, `spec.haproxy`, `spec.images`, `spec.calibration`, `spec.firstTokenMarginS`, `spec.fabric`, `spec.timeouts`, `spec.until`, `spec.stopped` and `spec.retainRuns` have no local counterpart. One router runs on loopback, without a lease, HAProxy or a load balancer.

After a change to the fleet file, the next `run` writes the instance again and reruns every stage from `package`. Stop the fleet with `down` first. `plan` and `run` refuse while it is up.

### Ports

`portBase` `P` puts the router at `P` and starts the engine HTTP, attestation and KV side-channel ranges at `P+1`, `P+101` and `P+201`, one port per engine. A llama.cpp template uses the router port and the engine HTTP range alone. The KV side channel is the NIXL side channel on vLLM and the bootstrap server on SGLang. The installed templates put the router at 18000 and start the ranges at 18101, 18201 and 5701. `run` requires every port to be free on `127.0.0.1` before it starts a fleet.

### Memory

`engineMiB` is each engine's GPU memory. `run` converts it to a fraction of the GPU it finds. On SGLang it is an upper bound, because the engine applies the fraction to the memory that is free at its start.

`deviceMiB` bounds the sum of the engines' memory and the memory growth during startup. It is at least `engineCount` times `engineMiB`, and at most the GPU's total. `engineFraction` and `deviceFraction` give the same budget as fractions of total GPU memory, as the reference template does with `0.1` and `0.5`.

`run` checks the GPU:

| Check | Requirement |
| --- | --- |
| Free memory | Free VRAM covers the fleet's allowance plus the template's `gpu.reserve_mib`. That is about 7,680 MiB for the small vLLM template and about 10,240 MiB for the small SGLang template. For the reference template it is `deviceFraction` times total VRAM plus 2,048 MiB. |
| GPU product | The GPU name matches the template's `gpu.product` when the template sets it. |
| Total memory | Total VRAM is at least the template's `gpu.minimum_total_mib` when the template sets it. |

### One GPU per engine

With several `spec.local.gpus`, engine `n` runs on the `n`th GPU of the list and the router's fleet file holds no `shared_device` group. `run` uses the first `engineCount` GPUs and records them in order as `gpu_uuids` in `instance.json`. The llama.cpp templates take no `gpus`.

The memory fields then apply to each GPU, which holds one engine:

- `run` converts `engineMiB` and `deviceMiB` to fractions of the smallest of the engines' GPUs.
- `deviceMiB` must be at least `engineMiB`, and `deviceFraction` at least `engineFraction`.
- `run` requires each engine's GPU to have free memory for the engine's fraction plus `gpu.reserve_mib`. That is about 3,380 MiB for the small vLLM and SGLang templates and 6,660 MiB for the small TensorRT-LLM template. It also requires the engines' GPUs to share one product name.
- The engines start with [`narwhal-engine start-native`](Engine.md#own-gpu-startup). It starts each engine when its GPU's free memory covers its fraction. It records the engine's memory growth on that GPU in `native-start.json`.
- Each engine is profiled after it serves warm-up requests, through [`narwhal-profile --warmup-requests 8`](Profile.md#prefill-and-decode-sweeps). Each engine serves 8 before its prefill sweep and 8 before its decode sweep. An SGLang engine serves each 8 in the role of the sweep that follows. A vLLM or TensorRT-LLM engine serves all 16 in its configured role.

An engine of this fleet can [leave the router and rejoin it](../Dev-Runtime.md#removing-and-rejoining-an-engine) while the fleet runs, on vLLM, SGLang and TensorRT-LLM.

To serve another model or runtime, write a [custom template](../Dev-Runtime.md#template-and-gpu-allocation) and name its file in `spec.local.template`.

## Exercising the fleet

`ask`, `watch` and `demo` are clients for the one router that a workstation fleet runs on loopback. A deployed router pair does not expose them. Grafana covers a deployed fleet.

| Subcommand | Operation | Reports |
| --- | --- | --- |
| `ask` | Takes one prompt as its argument, after `--` when the prompt starts with a hyphen. It sends the prompt through the router with temperature 0, so the same prompt gets the same reply. A temperature in the template's request settings overrides this. It prints the reply, its time to first token, its tokens per second and the engine that served each leg. With `--repeat`, it sends that many requests, of the given prompt or of the built-in prompts when none is given. It then prints the time to first token and the time per output token at the median and the 95th percentile. It also prints the throughput and the count of failed requests. | `answered`, or `completed` |
| `watch` | Redraws a view from the router's `/narwhal/state` and `/metrics`. The view shows each engine's role and requests in flight. It shows the time to first token and the time per output token at the median and the 95th percentile, and the throughput. It also shows each engine's role history, the role switches and the role controller's last decision. The router measures both times. Time to first token runs from the request's arrival to the end of prefill. Time per output token is the mean interval between output tokens after prefill. They differ from the client's view that `ask` reports. The router counts output tokens when a request completes. `watch` runs until interrupted and prints the view in place of a result document. With `--once` or `--format json` it takes two readings one interval apart and prints that frame as its result. | `observed` |
| `demo` | Writes `fleet.yaml` as `init` does when the run directory holds none, with `--model-name`, `--accelerator`, `--engine-count` and `--port-base`. It runs the fleet as `run` does when the fleet is not up. Then it sends long replies (built-in prompts with 200 output tokens) for `--phase-seconds`. It then sends long prompts of about 450 words with 2 output tokens for as long again. It keeps `--concurrency` requests in flight. In a terminal, the live view of `watch` runs meanwhile, with a line that names the phase, and closes a few seconds after the load ends. `demo` prints the requests each phase sent and failed, the role switches and the final split, and leaves the fleet running. When a fleet file is already there, `demo` refuses the four setup options. Edit the file instead. | `completed`, or `interrupted` after Ctrl+C |

| Option | Default | Description | Valid values |
| --- | --- | --- | --- |
| `--run` | `runs/dev` | The fleet's run directory. | |
| `--instance` | | Retired: the command refuses it and names `--run`. | |
| `--format` | `text` | Output format, either `text` or `json` for [versioned command results](../Command-Results.md). | |
| `--repeat` | None | Number of requests `ask` sends, of the given prompt or of the built-in prompts. | A positive integer |
| `--concurrency` | `1` for `ask`, `8` for `demo` | Requests `ask` keeps in flight with `--repeat`, or `demo` keeps in flight. | A positive integer |
| `--max-tokens` | `128` | Output token limit of each `ask` request. | A positive integer |
| `--interval` | `1.0` | Seconds between redraws of `watch` and `demo`. | A positive number |
| `--once` | Off | Makes `watch` print one frame as its result and exit. | A flag with no value |
| `--phase-seconds` | `30` | Seconds of long replies that `demo` sends, then of long prompts. | A positive number |
| `--model-name` | The default template's model | Served name of the model, when `demo` writes the fleet file. | A model that an installed llama.cpp template serves |
| `--accelerator`, `--engine-count`, `--port-base` | The template's | `spec.local.accelerator`, `engineCount` and `portBase`, when `demo` writes the fleet file. | As the fields |

### Output and exit codes

In text mode, stdout carries the result as one JSON document, and stderr carries progress and error diagnostics. `narwhal --version` prints the installed distribution version.

| Outcome | Exit code |
| --- | :--: |
| `observed`, `answered`, or `completed` with every request served | `0` |
| A failed `ask` request, or an `ask --repeat` or `demo` run with a failed request | `1` |
| Invalid arguments. A run directory with no fleet. An unreadable instance or lifecycle record. A missing runtime package. A retired subcommand or option. | `2` |

With `--format json`, the command prints a [versioned command result](../Command-Results.md), and the exit code follows its status. `narwhal deploy` follows its own [exit codes](Deploy.md).

## Retired subcommands

These subcommands print the command that replaces them and exit 2. `--instance` is retired with them: name the run directory with `--run`.

| Retired | Replacement |
| --- | --- |
| `narwhal dev setup` | `narwhal deploy init --target local` |
| `narwhal dev init` | `narwhal deploy init --target local --template NAME`, with the other options as `spec.local` fields |
| `narwhal dev up` | `narwhal deploy run --target local` |
| `narwhal dev verify` | `narwhal deploy run --target local`, whose last stage is `verify` |
| `narwhal dev status` | `narwhal deploy status --target local` |
| `narwhal dev down`, `down --remove` | `narwhal deploy down --target local`, `--delete` |

## Role-split replay

The RTX 5090 reference template's `role_cycle` holds three seeded workloads. They drive the four-engine fleet's controller from 2P:2D to 1P:3D, back to 2P:2D, to 3P:1D and back to 2P:2D. To [replay them](../dev/RTX-5090-Reference.md#replaying-all-three-role-splits), run this from a checkout against a fleet that reports `ready`:

```bash
python -m tools.measurement.dev_cycle --run runs/dev
```

The replay writes its records to a new `cycle-*` directory in the run directory, or to `--out`. Its `summary.json` sets `passed` when all of these hold:

- The controller's reactive moves produce exactly the expected splits on the same engine processes.
- Each workload runs on schedule with every request completed or rejected for its TTFT.
- Each workload meets the SLO where the recipe requires it.

The command exits with code `0` when the replay passes and `2` when it fails.

## Stages and recovery

The run directory holds these items:

- `fleet.yaml`, `lifecycle.json` and `router-token`
- the downloads in `assets`
- the instance files that `run` writes from the fleet file: `instance.json`, `template.json`, `fleet.json`, and for launched engines `engine-launch.json`
- a `run-*` directory for the fleet that `run` started

The `run-*` directory holds:

- `fleet.json`, the router's fleet configuration, with the engine contract for launched engines
- the request journal in `journal.jsonl` and the router's state in `router-state.json`
- whole-device VRAM samples in `up-memory.jsonl`, with one row per GPU and its `gpu_uuid` when each engine has its own GPU
- `launch`, the stage runner's directory, with the [run record](../telemetry/06-Deployment-Runs.md) in `run.json`

Each stage attempt writes its command lines, logs and outputs to its own directory: `launch/stages/<stage>/attempt-<n>`, or `launch/stages/<stage>/engine-<n>/attempt-<n>` for a stage that runs once for each engine. Engine `n`'s launch directory is `engine-<n>` in its `engine-prepare` attempt directory. On vLLM it also holds the engine's `cache-layout.json`. The profiles are in the `profile` attempt directory.

Some templates set neighbour traffic in `profile`, as the vLLM templates do. When the engines also share a GPU, `profile` measures every role split from 1 prefill engine to one less than the engine count, with [`--colocated`](Profile.md#shared-gpu-neighbour-traffic). It merges the splits when there are several. Otherwise it measures only the opening split. This applies to the SGLang template and to engines on their own GPUs. On SGLang, the [SGLang pair sweep](Profile.md#sglang-pairs) measures both roles of each engine.

### Writing the run's files

`package` is the first stage. It writes the router's `fleet.json` from the instance's, with the router state kept in the run. For launched engines it also writes each engine's launch record, `engine-<n>.selected.json`, from `engine-launch.json`. A change to any instance file runs it again, and every stage after it.

### Verifying the fleet

`verify` is the last stage. For launched engines, it does four things:

- It records [KV evidence](Check.md#recording-and-verifying-kv-evidence) for every directed pair in `kv.json`.
- It sends a routed `2 + 3` request that must return `5`, and keeps the response in `completion.json`.
- It saves the router and engine metrics.
- It checks the router's `/ready`.

For llama.cpp engines, it checks `/ready` and sends one routed completion that must return text. It keeps the completion in `routed.json`.

The evidence stays in the stage's attempt directory. Its live check holds while the router that it verified still runs and answers `/ready`, so a later `run` skips the stage. A restarted router runs it again. A failed `verify` is a failed gate. `run` exits 1, and the engines and router keep running.

### Resuming an interrupted run

When a stage fails, or SIGINT or SIGTERM interrupts it, the stage stops the processes it started and `run` exits. The stages that passed keep their engines, sidecars and router running. `lifecycle.json` records the failure with the phase `failed`. The next `run` resumes in the same run directory and prints `resuming <run directory> at <stage>` to stderr before the first stage it runs. It skips a stage when all of these hold. The last attempt passed. The recorded inputs match. The output files match their recorded digests. The processes still run. A `run` that was killed outright resumes the same way.

To recover:

1. Read the log of the stage that the error names.
2. Repair the cause.
3. Run `narwhal deploy run --target local`.

To start afresh instead, run `narwhal deploy down --target local` first. It stops every process of the run, and the next `run` writes a new run directory.

A change reruns the stages that its row lists. A changed output file reruns its stage and every stage after it. A launch directory starts its engine once. When an engine of the fleet has stopped, every engine is prepared, checked and started again in fresh launch directories. `engine-start` stops the engines that still run and their attestation sidecars before it starts the new engines. For launched engines:

<!-- Generated from LAUNCHED_GRAPH in src/narwhal/deployment/dev_graph.py by tools/maintenance/stage_graph_doc.py. Edit the graph, then run the tool. -->

| Stage | Runs | After | Gate section |
| --- | --- | --- | --- |
| `package` | Once per run |  | [Writing the run's files](../cli/Dev.md#writing-the-runs-files) |
| `engine-prepare` | Once for each engine | `package` | [Preparing, checking, and starting each engine](../deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `engine-check` | Once for each engine | `engine-prepare` | [Preparing, checking, and starting each engine](../deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `engine-start` | Once per run | `engine-check` | [Preparing, checking, and starting each engine](../deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `attest-capture` | Once for each engine | `engine-start` | [Capturing the attestation](../deploy/05-Attest.md#capturing-the-attestation) |
| `sidecar-start` | Once for each engine | `attest-capture` | [Starting the sidecar](../deploy/05-Attest.md#starting-the-sidecar) |
| `finalize-fleet` | Once per run | `sidecar-start` | [Finalizing the fleet contract](../deploy/05-Attest.md#finalizing-the-fleet-contract) |
| `profile` | Once per run | `finalize-fleet` | [Profiling idle engines](../deploy/06-Profile-and-Preflight.md#profiling-idle-engines) |
| `router-start` | Once per run | `profile` | [Starting the router pair](../deploy/07-Serve-and-Measure.md#starting-the-router-pair) |
| `verify` | Once per run | `router-start` | [Verifying the fleet](../cli/Dev.md#verifying-the-fleet) |

| Change | Recorded as | Reruns |
| --- | --- | --- |
| Instance settings | The SHA-256 of `instance.json`, `template.json`, `fleet.json` and `engine-launch.json` | `package` and every stage after it |
| Narwhal source | The SHA-256 of the installed package's Python files | `package` and every stage after it |
| Engine API key | The key that the fleet's `engine.engine_api_key_env` names, or `NARWHAL_ENGINE_API_KEY`, as an HMAC under the run directory's `run.salt` | `package` and every stage after it |
| Launch directory used by a start whose engines no longer all run | The launch directory and the SHA-256 of its `launch.json`, checked live on every run | `engine-check` for that engine; `engine-start` |
| An engine process restarted | Each engine's PID, boot ID and start ticks, checked live on every run | `attest-capture`, `sidecar-start`, `finalize-fleet` |
| Attested binding digest of an engine | The `launch_digest`, or the `attestation_digest` when the attestation has no launch evidence | `profile`, `router-start` |
| Engine contract fields of an engine | The `EngineContract` fields of its attestation | `attest-capture` for every engine; `finalize-fleet`, `profile`, `router-start` |
| Attestation sidecar restarted | The sidecar's recorded process identity, checked live on every run | `sidecar-start` for that engine; `finalize-fleet` |
| Router restarted | The router's recorded process identity, checked live on every run | `router-start`, `verify` |
| Verified router restarted or no longer ready | The router's process identity at verification, and its evidence: KV evidence for every directed pair, a routed `2 + 3` that returned `5`, and the router and engine metrics, checked live on every run | `verify` |

<!-- End of the generated stage tables. -->

For llama.cpp engines:

<!-- Generated from DIRECT_GRAPH in src/narwhal/deployment/dev_graph.py by tools/maintenance/stage_graph_doc.py. Edit the graph, then run the tool. -->

| Stage | Runs | After | Gate section |
| --- | --- | --- | --- |
| `package` | Once per run |  | [Writing the run's files](../cli/Dev.md#writing-the-runs-files) |
| `engine-start` | Once per run | `package` | [Preparing, checking, and starting each engine](../deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `profile` | Once per run | `engine-start` | [Profiling idle engines](../deploy/06-Profile-and-Preflight.md#profiling-idle-engines) |
| `router-start` | Once per run | `profile` | [Starting the router pair](../deploy/07-Serve-and-Measure.md#starting-the-router-pair) |
| `verify` | Once per run | `router-start` | [Verifying the fleet](../cli/Dev.md#verifying-the-fleet) |

| Change | Recorded as | Reruns |
| --- | --- | --- |
| Instance settings | The SHA-256 of `instance.json`, `template.json` and `fleet.json` | `package` and every stage after it |
| Narwhal source | The SHA-256 of the installed package's Python files | `package` and every stage after it |
| Engine API key | The key that the fleet's `engine.engine_api_key_env` names, or `NARWHAL_ENGINE_API_KEY`, as an HMAC under the run directory's `run.salt` | `package` and every stage after it |
| An engine process restarted | Each engine's PID, boot ID and start ticks, checked live on every run | `profile`, `router-start` |
| Router restarted | The router's recorded process identity, checked live on every run | `router-start`, `verify` |
| Verified router restarted or no longer ready | The router's process identity at verification, and its evidence: one routed completion that returned text, checked live on every run | `verify` |

<!-- End of the generated stage tables. -->

The gate sections describe the stage of the same name in [a fleet deployment](../Deploy.md#rerunning-after-a-change).

To find a stage's time budget or handle processes that survive `down`, follow [Stage deadlines and recovery](../Dev-Runtime.md#stage-deadlines-and-recovery).
