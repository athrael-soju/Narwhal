---
description: Write a router fleet file for engines that already run, attest and profile them, run preflight and start narwhal-serve manually.
type: guide
---

# Running a router with existing engines

This procedure starts a Narwhal router using existing engines without running `narwhal deploy`. It covers the router fleet file, engine attestation, profiling, preflight checks and router startup.

`narwhal deploy` runs these same commands as stages. To let it run them, see [Deploying to SSH hosts](ssh.md) or [Deploying to Kubernetes](kubernetes.md). For the complete key reference of the fleet file, see [Router fleet file](../reference/configuration/router-fleet-file.md).

## Prerequisites

- **Engines**: Start all engines using the same model and engine build, so that every sidecar reports the same engine contract. For what each backend supports, see [Engine backends](../reference/backends.md). Keep client traffic away from the engines until the router is ready. The engines must remain idle during profiling and preflight.
- **Attestation sidecars**: Complete [Get started](../get-started/index.md) on each engine host, which installs `narwhal-attest`. You start one sidecar beside each engine in [Attest the engines](#attest-the-engines).
- **Router fleet file**: Complete [Get started](../get-started/index.md) on the router host. You write the file there in [Write the router fleet file](#write-the-router-fleet-file).
- **Network**: Make the HTTP port of every engine, and the port of its attestation sidecar, reachable from the router host.

## Write the router fleet file

### Start from the example

`narwhal-check --print-example-config` prints the annotated example of a router fleet file:

```bash
narwhal-check --print-example-config > fleet.json
```

The router ignores configuration keys beginning with `_`, so the example's notes can remain in the file.

### List the engines

Set `model` to the served model name and `hardware` to the accelerator shape of one engine. Give each engine one entry in `engines`:

| Key | Value |
| --- | --- |
| `iid` | Engine ID, unique in the file |
| `url` | Base URL of the engine's HTTP API |
| `attestation_url` | URL of the engine's sidecar, ending in `/v1/attestation` |
| `role` | Initial engine role: `prefill` or `decode` |

Set `profiles.path` to the path where `narwhal-profile` writes the profile store. For `slo`, `controller` and the other sections, see [SLO and role control](../reference/configuration/role-control.md) and [Serving](../reference/configuration/serving.md).

### Set the credentials

The router reads its control token from `NARWHAL_ROUTER_TOKEN` and does not start without one. The token is at least 32 random bytes, as 64 hex digits or 43 base64url characters. Generate one and export it in the shell that starts the router:

```bash
export NARWHAL_ROUTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
```

When the engines require an API key, set `engine.engine_api_key_env` in the fleet file to the name of an environment variable, and export the key under that name in every shell that runs a command of this page. For how Narwhal uses both credentials, see [Security model](../concepts/security.md).

The sidecars sign each attestation with an attestation key, and the router refuses an attestation that it cannot verify. Generate the key, store it in a file with restricted permissions, copy the file to every engine host and the router host, and set `engine.attestation_key_path` in the fleet file to its path on the router host:

```bash
(umask 077 && python -c 'import secrets; print(secrets.token_hex(32))' > attestation.key)
```

### Validate the file

```bash
narwhal config validate --fleet fleet.json
```

`validate` checks the schema version, the fields, the endpoint references and the cross-field limits, and prints the engine count. `narwhal config inspect --fleet fleet.json` prints the settings with their defaults as JSON.

## Attest the engines

Each attestation sidecar exposes the engine contract and process start time of its engine. For how the router uses them, see [Engine attestation](../concepts/attestation.md).

### Write the attestation document

Download [`config/engine-attestation.example.json`](https://github.com/athrael-soju/Narwhal/blob/main/config/engine-attestation.example.json) and make a copy for each engine. Under `contract`, enter the running engine's values. Under `sources`, enter where each value came from. For the fields, see [Attestation and fabric evidence](../reference/files/evidence.md).

### Start a sidecar beside each engine

Start `narwhal-attest` on the host of the engine. `--host` and `--port` set the address in `attestation_url`, and `--engine-pid` is the PID of the engine process:

```bash
narwhal-attest --document engine-attestation.json --engine-base http://127.0.0.1:8000 \
  --engine-url http://<engine-host-address>:8000 \
  --key-file attestation.key --attestation-url http://<engine-host-address>:8010/v1/attestation \
  --backend vllm --host <engine-host-address> --port 8010 --engine-pid <pid>
```

Set `--attestation-url` to the engine's `attestation_url` in the fleet file. Each signature covers it, and the router refuses a signature for another URL. The router accepts the configured URL and its normalized form, with a lower-case scheme and no empty query string. Each signature also covers the engine's URL, which the sidecar reads from `--engine-base`. When the fleet file lists the engine under another URL, pass that URL as `--engine-url`.

For an engine in a container, pass `--engine-container` with the container in place of `--engine-pid`. When the engines require an API key, add `--engine-key-env` with the name of the variable that contains it.

`narwhal-attest` reads the version of the live engine at its start. It exits with an error when that version differs from `contract.engine_version` of the document. For the complete option reference, see [`narwhal-attest`](../reference/cli/narwhal-attest.md).

### Write the engine contract to the fleet file

`finalize-fleet` reads the attestation of every engine in the fleet file and checks it against the live engine:

```bash
python -m narwhal.deployment.attestation_contract.cli finalize-fleet --fleet fleet.json
```

When every sidecar reports the same contract, `finalize-fleet` writes it to the fleet file as `engine_contract` and keeps the earlier file beside it as `fleet.before-attestation-<id>.json`. Its last line is `Router fleet contract verified across live sidecars: <fingerprint>`. When the file already has a contract, `finalize-fleet` checks that contract against the sidecars and changes nothing.

The fleet file must be a regular file. `finalize-fleet` refuses a symbolic link.

## Measure the engines

### Profile the engines

`narwhal-profile` measures the prefill and decode curves of every engine and writes the profile store to `profiles.path`:

```bash
narwhal-profile --fleet fleet.json
```

The router refuses to start when the profile store lacks an engine of the fleet file. For the sweep options, see [Profiling engines](../measure/profiling.md).

### Run preflight

`narwhal-check` runs the preflight gates on the running engines and on their profiles. With `--evidence-out`, it also writes the KV handoff result of every directed engine pair to a new file:

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

When every gate passes, the last line starts with `all gates pass` and the exit status is 0. A failed gate exits with status 1, and so does a skipped gate with `--evidence-out`. `--evidence-out` needs `engine_contract` in the fleet file.

### Calibrate the first-token deadline

Without a calibration file, the router starts and logs that the first-token deadline is uncalibrated. To measure the calibration and set `engine.first_token_calibration_path` and `engine.first_token_timeout_s`, see [Running preflight and calibration](../measure/preflight.md).

## Start the router

`narwhal-serve` binds `127.0.0.1` by default. `--host` sets the address that clients reach:

!!! warning

    The router serves completion routes without authentication, so any client that can reach this address can send inference requests. Bind a private network address or place an authenticating proxy in front of the router. See [Security model](../concepts/security.md#client-requests).

```bash
narwhal-serve --fleet fleet.json --host <router-address> --port 8000
```

The router appends the request journal to `journal.jsonl` beside the profile store, unless `--journal` sets another file. When a startup check fails, `narwhal-serve` prints `narwhal-serve: start router: a startup check failed; the log above names it` and exits.

For a standby router and its lease, see [Router lease and failover](../concepts/router-failover.md). For the complete option reference, see [`narwhal-serve`](../reference/cli/narwhal-serve.md).

### Check the router

`/ready` returns HTTP 200 with `status` set to `ready` once the router accepts requests:

```bash
curl -fsS http://<router-address>:8000/ready
```

While the router is not ready, `/ready` returns HTTP 503 with the cause in `reason`. For the states, see [Checking fleet state](../operate/state.md).

## Launch the engines with narwhal-engine

`narwhal-engine` starts an engine from a checked launch plan, as the stages of `narwhal deploy` do. Each command reads or writes one launch directory. `prepare` reads its inputs from the launch record in `NARWHAL_ENGINE_LAUNCH_CONFIG` and from the engine's `NARWHAL_*` variables. See [Engine launch settings](../reference/configuration/engine-launch.md) and [Environment variables](../reference/configuration/environment.md).

Run the commands in this order on the engine host:

| Step | Command | Result |
| :---: | --- | --- |
| 1 | `narwhal-engine inspect-host --out <dir>` | Checks the host against the launch record and writes `host-inspection.json` |
| 2 | `narwhal-engine prepare --out <launch>` | Writes a new launch directory with the launch plan |
| 3 | `narwhal-engine check --run <launch>` | Runs the runtime check of the plan and writes `checked.json` |
| 4 | `narwhal-engine start --run <launch> --ready-seconds <n>` | Starts the engine container and waits for its health endpoint |
| 5 | `narwhal-engine probe --run <launch> --out <dir>` | Checks the live engine over HTTP and writes `probe.json` |

`start` applies to container plans. For a native plan, `narwhal-engine start-native` starts the engine process. For every subcommand, see [`narwhal-engine`](../reference/cli/narwhal-engine.md).

For an engine that has a launch directory, these two commands replace the manually written attestation document and the `narwhal-attest` command:

```bash
python -m narwhal.deployment.attestation_contract.cli capture --run <launch>
python -m narwhal.deployment.attestation_contract.cli serve --run <launch>
```

`capture` writes the attestation document from the evidence of the started engine. `serve` starts the sidecar on the attestation address of the launch plan once the document matches the current evidence. For both commands, see [Module commands](../reference/cli/modules.md).
