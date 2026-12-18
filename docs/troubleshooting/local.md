---
description: Causes and recovery steps for a local fleet that does not download, start, verify or stop.
type: troubleshooting
---

# Local fleets

Match the message printed by the local deployment command to the sections below. Keep the run directory while you inspect a failure. For the commands themselves, see [Running a local fleet](../deploy/local.md).

`run` reports a failure in one of two forms. A failure before the first stage prints `narwhal: deploy run: <message>`. A failure inside a stage prints `narwhal: deploy run: <stage> failed: <message>`, followed by `Recovery: repair the cause and run again; run resumes at that stage`. For the stages, see [Deployment stages](../reference/stages.md).

Each stage writes its logs to `launch/stages/<stage>/attempt-<n>/` in the run directory of the fleet, such as `runs/dev/run-<id>`. `narwhal deploy status --target local` prints the attempt directory of each stage.

| Message contains | Section |
| --- | --- |
| `download of <file> failed`, `SHA-256 <found> differs from the pinned <pinned>`, `cannot be unpacked` | [A download fails](#a-download-fails) |
| `pins no <build> engine build`, `the local target runs on Linux, macOS`, `the local target requires Python 3.11.4 or later` | [The template pins no engine build for the host](#the-template-pins-no-engine-build-for-the-host) |
| `cannot load the shared library` | [The engine build cannot load a library](#the-engine-build-cannot-load-a-library) |
| `already holds a fleet whose spec.local differs in`, `the fleet file's settings differ from the` | [The run directory already has a different fleet](#the-run-directory-already-has-a-different-fleet) |
| `a fleet is already up in` | [Another fleet is up](#another-fleet-is-up) |
| `port <port> is unavailable on 127.0.0.1` | [A port is unavailable](#a-port-is-unavailable) |
| `host memory check failed` | [The host memory check fails](#the-host-memory-check-fails) |
| `run this instance with the Python environment that prepared it`, `engine binary changed`, `model file SHA-256 differs`, `model path must name a copy of` | [The Python environment or a pinned file changed](#the-python-environment-or-a-pinned-file-changed) |
| `engine-start failed:` | [`engine-start` fails](#engine-start-fails) |
| `router-start failed:`, `NARWHAL_ROUTER_TOKEN must hold at least 32 random bytes` | [`router-start` fails](#router-start-fails) |
| `verify failed:` | [`verify` fails](#verify-fails) |
| `<run directory>: degraded` | [`status` reports `degraded`](#status-reports-degraded) |
| `another lifecycle command owns this instance`, `interrupted; run narwhal deploy run --target local to resume`, `the fleet is <phase>` | [A command is refused or interrupted](#a-command-is-refused-or-interrupted) |
| `narwhal: deploy down:`, `was not deleted` | [`down` fails](#down-fails) |

## A download fails

`init` or `run` prints one of these messages:

- `download of <file> failed: <error>`
- `<file> SHA-256 <found> differs from the pinned <pinned>`
- `<archive> cannot be unpacked: <error>`
- An HTTP or connection error of `github.com` or `huggingface.co`

`init` and `run` keep every file that already matches its pinned SHA-256 and delete a file that does not.

1. Check that the machine reaches `github.com` and `huggingface.co` over HTTPS.
2. Run the command again. It downloads only the files that are missing.
3. When the SHA-256 message repeats, compare the template with the installed one. A template file that you edited must pin the digest of the file that its URL serves. See [Local target and dev templates](../reference/configuration/local.md).

## The template pins no engine build for the host

`init` or `run` prints one of these messages:

- `the template pins no <build> engine build; it pins <builds>`
- `the template pins no <build> engine build for <machine>`
- `spec.local.accelerator: the template <template> pins no <accelerator> engine build; set auto or one of <builds>`
- `the local target runs on Linux, macOS, and Windows under WSL2`
- `the local target requires Python 3.11.4 or later`

1. Check the host against the prerequisites of [Running a local fleet](../deploy/local.md).
2. Set `spec.local.accelerator` in `fleet.yaml` to `auto` or to one of the builds that the message lists.
3. Run `narwhal deploy run --target local` again.

## The engine build cannot load a library

`run` or `narwhal dev demo` prints `<binary> cannot load the shared library <library>: install the library or check the library search path`. The dynamic loader did not find a shared library that the engine binary requires, or could not read it.

1. When the library is `libgomp.so.1`, `libssl.so.3` or `libcrypto.so.3`, it is a system dependency. Install its package. On Debian and Ubuntu, `libgomp1` provides the first, and `libssl3` or `libssl3t64` provides the other two.
2. When the library name starts with `libllama`, `libggml` or `libmtmd`, the file belongs to the engine build. Check that the binary in `spec.local.engineBinary` has the files of its archive beside it, or remove that field so that `run` uses the build in `runs/dev/assets`.
3. Run `narwhal deploy run --target local` again. The message names one library for each run.

<a id="the-run-directory-already-holds-a-different-fleet"></a>

## The run directory already has a different fleet

`init` prints `<fleet file> already holds a fleet whose spec.local differs in <fields>; edit it, or name another --run`. `init` does not overwrite a fleet file, and the run directory needs no cleanup.

1. Read the fields listed in the message under `spec.local` of the fleet file, and compare them with the options of the `init` command.
2. Run `narwhal deploy status --target local --run <run directory>` to see whether the existing fleet is up.
3. To change the existing fleet, edit the named fields under `spec.local` in the fleet file.
4. To keep the existing fleet and write a second one, pass another directory with `--run`.

`run` and `plan` print `the fleet file's settings differ from the <state> fleet's; stop it with narwhal deploy down --target local --run <run directory>, then run again` when the fleet file changed while its fleet is up.

1. Stop the fleet with the command in the message.
2. Run `narwhal deploy run --target local` again. `run` writes the instance again from the fleet file.

## Another fleet is up

`run` prints `a fleet is already up in <run directory>; stop it with narwhal deploy down --target local --run <run directory>, or pass --alongside to start this fleet beside it`.

1. To replace the other fleet, stop it with the command in the message, then run again.
2. To run both fleets, give this fleet its own ports and pass `--alongside`. See [Running a local fleet](../deploy/local.md).

## A port is unavailable

`run` prints `port <port> is unavailable on 127.0.0.1`, either before the first stage or as the failure of `engine-start` or `router-start`. Another process listens on the port.

1. Find the process that listens on the port.
2. Stop that process, or set `spec.local.portBase` in `fleet.yaml` to a port whose following ports are free.
3. When you changed the fleet file, stop the fleet with `narwhal deploy down --target local`.
4. Run `narwhal deploy run --target local` again.

## The host memory check fails

`run` prints `host memory check failed: <available> MiB available, <required> MiB required`. `run` makes this check when the engines run on the CPU. The required value is the engine count multiplied by the memory that the template sets for one engine.

1. Free memory on the host, or lower `spec.local.engineCount` in `fleet.yaml`. A fleet needs at least two engines.
2. Run `narwhal deploy run --target local` again.

## The Python environment or a pinned file changed

`run` prints one of these messages. `status` and `down` also print the first one:

- `run this instance with the Python environment that prepared it with narwhal deploy run --target local`
- `engine binary changed after the instance was prepared`
- `model file SHA-256 differs from the pinned model revision`
- `model path must name a copy of <file>`

The instance records the Python interpreter that prepared it and the version of the engine binary. The template pins the SHA-256 of the model file.

1. For the first message, activate the virtual environment that ran the first `narwhal deploy run --target local` and run the command again.
2. For the other messages, restore the file in `spec.local.engineBinary` or `spec.local.model`. When `init` downloaded the files, copy the logs that you need out of the run directory, delete it with `narwhal deploy down --target local --delete`, then run `init` and `run` again. `--delete` removes the fleet file, the downloads and the logs.

## `engine-start` fails

`run` prints `engine-start failed:` with one of these messages:

- `process exited before <url> became healthy; inspect its log`
- `health deadline expired: <url>`

With a template that starts its engines directly, `engine-start` starts every engine and waits up to 180 s for each to return HTTP 200 on `/health`. When one fails, the stage stops all the engines that it started.

1. Open the log of the engine whose port is in the URL. The engines take consecutive ports in order, and the log of the first engine is `engine-1.log` in the `engine-start` attempt directory.
2. When the log has `CUDA error`, the NVIDIA driver does not support the CUDA version of the engine build. Set `spec.local.accelerator` in `fleet.yaml` to `cuda12` or to `none`, then run again.
3. Otherwise repair the cause in the log, then run `narwhal deploy run --target local` again.

With a template that launches its engines, an engine can stop before it is ready. `engine-start` then fails with a message that ends in `<line>; inspect <engine log>; inspect <stage log>`:

- `<line>` is the last line that the engine wrote.
- `<engine log>` is the engine's `startup.log`, which holds its whole output.
- `<stage log>` is `native-start.log` or `native-start-shared.log` in the `engine-start` attempt directory.

1. Open `<engine log>`. When `<line>` contains `See root cause above`, the cause is in an earlier traceback of that log.
2. Repair the cause, then run `narwhal deploy run --target local` again.

`engine-start` fails with `the <backend> engines of this template take no API key: unset <variable> to run them without one` when the environment sets an engine API key that the template's engines cannot use. Unset the variable and run again.

## `router-start` fails

`run` prints `router-start failed:` with `process exited before <url> became healthy; inspect its log` or `health deadline expired: <url>`. The stage waits up to 30 s for the router's `/health`. With a template that starts its engines directly, it then waits up to 60 s for `/ready`.

1. Open `router.log` in the `router-start` attempt directory.
2. When the URL ends in `/ready`, read the `reason` field of the response while the router runs. For the reasons, see [Routers and failover](routers.md).
3. Repair the cause and run `narwhal deploy run --target local` again.

`run` prints a message that starts with `NARWHAL_ROUTER_TOKEN must hold at least 32 random bytes` before the first stage when the variable is set to a shorter token. When the `router-token` file of the run directory has the short token, the message starts with the path of that file. Unset the variable, or delete the file, and run again. With the variable unset and no file, `run` writes a new token to the file.

## `verify` fails

`run` prints `verify failed:` and exits with status 1. With a template that starts its engines directly, `verify` sends one completion through the router, and the message is `the routed request returned no text` or the HTTP error of the router's `/ready` or `/v1/completions` route. With another template, `verify` runs the preflight check of the fleet and reads `/metrics` from the router and each engine.

1. Open `router.log` in the `router-start` attempt directory and the engine logs in the `engine-start` attempt directory.
2. Send one request with `narwhal dev ask "What is the capital of France?"` and read the error that it reports. For the error codes, see [Requests and latency](requests.md).
3. Run `narwhal deploy run --target local` again. `run` resumes at `verify`.

## `status` reports `degraded`

`narwhal deploy status --target local` prints `<run directory>: degraded`, lists the problems below it and exits with status 3, or with status 1 when a stage failed or timed out.

| Problem | Meaning |
| --- | --- |
| `<name> process identity expired` | The named engine, sidecar or router has stopped. |
| `owned process count differs from the configured engines` | The number of running processes differs from the engines and the router of the fleet. |
| `<name> health: <error>` | The process runs and its `/health` does not return HTTP 200. |
| `router readiness: <error>` | The router's `/ready` does not return HTTP 200. |
| `<name>: surviving group PIDs <pids> require operator inspection` | The process exited and left child processes. |
| `<stage record>: interrupted helper PIDs <pids>` | A stage command of an interrupted run still runs. |

`status` also lists the message of the last failed stage.

1. For a process that has stopped, read its log, then run `narwhal deploy run --target local`. `run` starts the stages again from the one whose process stopped.
2. For surviving or interrupted processes, stop the fleet with `narwhal deploy down --target local`. When `down` reports that a process survived, inspect the listed PIDs and stop them, then run `down` again.

## A command is refused or interrupted

`run` or `down` prints `another lifecycle command owns this instance` while another `run` or `down` works on the same run directory. Wait for that command to end.

`run` prints `interrupted; run narwhal deploy run --target local to resume, or narwhal deploy down --target local to stop the fleet` and exits with status 130 after Ctrl+C. The processes of the stages that passed keep running until one of the two commands runs.

`run` prints `the fleet is <phase>; stop it with narwhal deploy down --target local --run <run directory>` when an earlier `down` could not stop every process and left the fleet in the `degraded` phase. Run the `down` command in the message, then run again.

## `down` fails

`narwhal deploy down --target local` prints `narwhal: deploy down: <errors>` and exits with status 4 when it cannot stop a process. An entry of the form `<stage>: surviving helper PIDs <pids>` lists processes that outlived their stage.

1. Inspect each listed PID and stop it.
2. Run `narwhal deploy down --target local` again.

`down --delete` refuses with `<run directory> holds <names>, which narwhal deploy init --target local did not write; <run directory> was not deleted` when the directory contains files of another origin. Move those files away, then run the command again.
