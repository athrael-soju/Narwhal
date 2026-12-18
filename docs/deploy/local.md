---
description: Start a fleet on one machine with narwhal deploy --target local, send load through it and remove it.
type: guide
---

# Running a local fleet

Start two to eight engines and a router on one Linux, WSL2 or Apple silicon macOS machine with `narwhal deploy --target local`, send load through the router, then stop the fleet and delete its files.

For the complete option reference with defaults, see [`narwhal deploy`](../reference/cli/deploy.md) and [`narwhal dev`](../reference/cli/dev.md).

## Prerequisites

- Complete [Get started](../get-started/index.md) on the machine, and run every command on this page from that Python environment.
- Check the machine against this table. The values are for the default template with four engines.

| Requirement | Value |
| --- | --- |
| OS | Ubuntu or a comparable Linux, Windows with WSL2 and an Ubuntu distribution, or macOS on Apple silicon (Metal) |
| CPU architecture | x86-64 on Linux and WSL2, arm64 on macOS |
| Python | 3.11.4 or later |
| Network | HTTPS access to `github.com` and `huggingface.co` for the downloads |
| Disk | 0.3 GB with the CPU build, 2.2 GB with the CUDA 12 build |
| Memory | 1,800 MiB of available host memory on the CPU (450 MiB per engine), or 4.4 GB of GPU memory with the CUDA 12 build |
| Ports | 18000 and 18101 to 18104 free on `127.0.0.1` |
| GPU | Optional. The `cuda12` build needs an NVIDIA driver with CUDA 12 support |
| System dependencies | On Linux, the CPU build requires GNU OpenMP and OpenSSL 3. On Debian and Ubuntu, install `libgomp1` and `libssl3`. On Debian 13 and Ubuntu 24.04, install `libssl3t64` instead of `libssl3`. A minimal container image such as `python:3.12-slim` has no `libgomp1` |

## Start the fleet

### Choose a template

A dev template pins the model, the engine build, the ports and the role control settings of a fleet. Choose one of the two templates whose engines are llama.cpp servers:

| Template | Model | Engines | Memory check on the CPU |
| --- | --- | :---: | --- |
| `direct-ernie45-03b-v1.json` (default) | ERNIE-4.5-0.3B | 4 | 450 MiB available for each engine |
| `direct-qwen35-08b-v1.json` | Qwen3.5-0.8B | 4 | 700 MiB available for each engine |

The other installed templates launch vLLM, SGLang or TensorRT-LLM engines on NVIDIA GPUs and need the engine packages that they pin. For those templates and for every template field, see [Local target and dev templates](../reference/configuration/local.md).

Narwhal and the engines of these templates run in one Python environment. For the vLLM templates, the image from [Build an engine image for GGUF models](release.md#build-an-engine-image-for-gguf-models) holds the pinned packages. In a container of that image, `python3 -m pip install narwhal-inference` adds Narwhal and leaves the image's packages at their versions.

### Write the fleet file

`init` writes the fleet file to `runs/dev/fleet.yaml` and downloads the engine build and the model that the template pins into `runs/dev/assets`. It checks each download against the SHA-256 in the template.

With no options, `init` uses the default template, four engines and the engine build that fits the host:

```bash
narwhal deploy init --target local
```

Add any of these options to change the fleet:

| Option | Effect |
| --- | --- |
| `--template NAME` | The template the fleet runs. |
| `--engine-count N` | The number of engines the fleet starts. |
| `--accelerator BUILD` | The engine build that `init` downloads. |
| `--run RUN` | The fleet's run directory. |

`--accelerator` takes one of these values:

- **`auto`**: `init` downloads the `cuda12` build when it finds an NVIDIA driver, the `metal` build when it finds Metal on macOS, and the `none` build otherwise.
- **`none`**: The engines run on the CPU.
- **`cuda12`**: The engines run on an NVIDIA GPU whose driver supports CUDA 12.
- **`cuda`**: The engines run on an NVIDIA GPU whose driver supports CUDA 13.5. `auto` never selects this build.
- **`metal`**: The engines run on the GPU of an Apple silicon Mac through Metal.

For a fleet of eight Qwen3.5-0.8B engines on the CPU, run this command instead of the first `init`. The fleet needs 5,600 MiB of available memory:

```bash
narwhal deploy init --target local --template direct-qwen35-08b-v1.json --engine-count 8 --accelerator none
```

`init` records the options in `spec.local` of the fleet file. Pass the same `--run` to every later command. When the run directory already has a fleet file with different settings, `init` stops with an error and leaves the file as it is. To change a fleet after `init`, edit `spec.local` in `fleet.yaml`, stop the fleet with `narwhal deploy down --target local`, and run it again. For the fields, see [Local target and dev templates](../reference/configuration/local.md).

### Preview the run

`plan` reads the fleet file and prints each stage, whether `run` would run it, and why. It starts nothing.

```bash
narwhal deploy plan --target local
```

Before the first run, `plan` lists the five stages of a llama.cpp fleet: `package`, `engine-start`, `profile`, `router-start` and `verify`.

### Run the fleet

```bash
narwhal deploy run --target local
```

`run` downloads any pinned file that the run directory lacks, starts the engines and the router, and sends one completion through the router to verify the fleet. Its last line prints the router URL, `http://127.0.0.1:18000` with the default ports.

With the default template and four engines, the first `run` after `init` takes about 2 s on the CPU and about 24 s on an NVIDIA GPU.

When a stage fails, `run` reports the stage. After you repair the cause, the next `run` starts at the failed stage. For the causes, see [Local fleets](../troubleshooting/local.md).

### Check the fleet

```bash
narwhal deploy status --target local
```

`status` prints the state of the fleet first, then each stage's state from the run record and whether each engine and the router still runs. For a running fleet, the first line ends in `ready`.

### Send a request

```bash
narwhal dev ask "What is the capital of France?"
```

`ask` sends the prompt through the router and prints a JSON object with the reply, its time to first token, its output tokens per second and the engines that served its prefill and decode.

## Send load

### Send a batch of prompts

With `--repeat` and no prompt, `ask` cycles through 12 built-in prompts. This command sends 200 requests with 8 in flight at once:

```bash
narwhal dev ask --repeat 200 --concurrency 8
```

`ask` prints the request and failure counts, the wall time, the time to first token and the time per output token at the median and the 95th percentile, and the request and output token throughput. It exits with status 1 when a request fails.

To watch each engine's role and requests in flight during the batch, run `narwhal dev watch` in a second terminal. See [Reading the live view](../observe/live-view.md).

### Run the role change demo

`demo` runs two phases of 30 s each with 8 requests in flight. The first phase sends short prompts that ask for long replies, and the second sends long prompts that ask for short replies. In a terminal, `demo` shows the live view while the load runs.

```bash
narwhal dev demo
```

`demo` prints a JSON object with the requests that each phase sent and failed, the role switches and the final split. On a fleet of eight engines on a CPU-only machine, `demo` served 134 requests in the first phase and 355 in the second. All 489 requests succeeded. The role controller made 10 role switches, and the fleet ended with 6 prefill engines and 2 decode engines.

For how the controller decides each switch, see [Role control](../concepts/role-control.md).

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target local
```

`down` stops the router and the engines and prints each as stopped. It keeps the fleet file, the downloads and the logs, so a later `narwhal deploy run --target local` starts the same fleet without downloading again.

### Delete the run directory

!!! warning

    `down --delete` deletes the run directory with its fleet file, downloads and logs. Copy the logs first when you need them.

```bash
narwhal deploy down --target local --delete
```

`down --delete` stops the fleet when it is still up, then deletes `runs/dev`.

## Run a second fleet beside the first

`run` refuses to start a fleet while another local fleet is up on the machine, and reports that fleet's run directory. A second fleet needs its own run directory, its own ports and the `--alongside` option. Each fleet downloads its own files and takes its own memory.

### Write the second fleet file

The run directory and every port must differ from those of the first fleet:

| Value | First fleet, with the defaults | Second fleet in this example |
| --- | --- | --- |
| Run directory, set by `--run` | `runs/dev` | `runs/dev-b` |
| Router port, set by `--port-base` | 18000 | 19000 |
| Engine ports | 18101 to 18104 | 19001 to 19004 |

With `--port-base` and a llama.cpp template, the engines take the ports directly above the router port, so choose a port whose following ports are free.

This command writes the second fleet file to `runs/dev-b`:

```bash
narwhal deploy init --target local --run runs/dev-b --port-base 19000
```

### Start the second fleet

```bash
narwhal deploy run --target local --run runs/dev-b --alongside
```

Pass `--run runs/dev-b` to every `narwhal deploy` and `narwhal dev` command that addresses the second fleet, including `down` and `down --delete`.
