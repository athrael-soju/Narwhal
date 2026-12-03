---
description: Write a router fleet file for engines that already run, attest and profile them, run preflight and start narwhal-serve by hand.
---

# Running a router over existing engines

In this setup you start the engines and their attestation sidecars, and you supply the router fleet file. Narwhal then profiles the engines, runs preflight and starts the router with `narwhal-serve`, each from a command that you run. `narwhal deploy` takes no part.

`narwhal deploy` runs these same commands as stages. To let it run them, see [Deploying to SSH hosts](ssh.md) or [Deploying to Kubernetes](kubernetes.md). For every key of the fleet file, see [Router fleet file](../reference/configuration/router-fleet-file.md).

## Prerequisites

- **Engines**: Start every engine with the same model and the same engine build, so that every sidecar reports the same engine contract. For what each backend supports, see [Engine backends](../reference/backends.md). Keep client traffic away from the engines until the router serves. Profiling and preflight need idle engines.
- **Attestation sidecars**: Complete [Get started](../get-started/index.md) on each engine host, which installs `narwhal-attest`. You start one sidecar beside each engine in [Attest the engines](#attest-the-engines).
- **Router fleet file**: Complete [Get started](../get-started/index.md) on the router host. You write the file there in [Write the router fleet file](#write-the-router-fleet-file).
- **Network**: Make the HTTP port of every engine, and the port of its attestation sidecar, reachable from the router host.

## Write the router fleet file

### Start from the example

`narwhal-check --print-example-config` prints the annotated example of a router fleet file:

```bash
narwhal-check --print-example-config > fleet.json
```

The router ignores every key that starts with `_`, so the notes of the example can stay in the file.

### List the engines

Set `model` to the served model name and `hardware` to the accelerator shape of one engine. Give each engine one entry in `engines`:

| Key | Value |
| --- | --- |
| `iid` | Engine ID, unique in the file |
| `url` | Base URL of the engine's HTTP API |
| `attestation_url` | URL of the engine's sidecar, ending in `/v1/attestation` |
| `role` | Role that the engine opens in: `prefill` or `decode` |

Set `profiles.path` to the path where `narwhal-profile` writes the profile store. For `slo`, `controller` and the other sections, see [SLO and role control](../reference/configuration/role-control.md) and [Serving](../reference/configuration/serving.md).

### Set the credentials

The router reads its control token from `NARWHAL_ROUTER_TOKEN` and does not start without one. The token holds at least 32 random bytes, as 64 hex digits or 43 base64url characters. Generate one and export it in the shell that starts the router:

```bash
export NARWHAL_ROUTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
```

When the engines require an API key, set `engine.engine_api_key_env` in the fleet file to the name of an environment variable, and export the key under that name in every shell that runs a command of this page. For how Narwhal uses both credentials, see [Security model](../concepts/security.md).

### Validate the file

```bash
narwhal config validate --fleet fleet.json
```

`validate` checks the schema version, the fields, the endpoint references and the cross-field limits, and prints the engine count. `narwhal config inspect --fleet fleet.json` prints the settings with their defaults as JSON.

## Attest the engines

An attestation sidecar serves the engine contract of one engine and the start of its process. For how the router uses them, see [Engine attestation](../concepts/attestation.md).

### Write the attestation document

Copy `config/engine-attestation.example.json` from the repository for each engine. Replace every value of `contract` with the value of the running engine, and every value of `sources` with where that value comes from. For the fields, see [Attestation and fabric evidence](../reference/files/evidence.md).

### Start a sidecar beside each engine

Start `narwhal-attest` on the host of the engine. `--host` and `--port` set the address that `attestation_url` names, and `--engine-pid` names the engine process:

```bash
narwhal-attest --document engine-attestation.json --engine-base http://127.0.0.1:8000 \
  --backend vllm --host <engine-host-address> --port 8010 --engine-pid <pid>
```

For an engine in a container, pass `--engine-container` with the container in place of `--engine-pid`. When the engines require an API key, add `--engine-key-env` with the name of the variable that holds it.

`narwhal-attest` reads the version of the live engine at its start. It exits with an error when that version differs from `contract.engine_version` of the document. For every option, see [`narwhal-attest`](../reference/cli/narwhal-attest.md).

### Write the engine contract to the fleet file

`finalize-fleet` reads the attestation of every engine in the fleet file and checks it against the live engine:

```bash
python -m narwhal.deployment.attestation_contract.cli finalize-fleet --fleet fleet.json
```

When every sidecar reports the same contract, `finalize-fleet` writes it to the fleet file as `engine_contract` and keeps the earlier file beside it as `fleet.before-attestation-<id>.json`. Its last line is `Router fleet contract verified across live sidecars: <fingerprint>`. When the file already holds a contract, `finalize-fleet` checks that contract against the sidecars and changes nothing.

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

When every gate passes, the last line starts with `all gates pass` and the exit status is 0. A failed gate gives exit status 1, and so does a skipped gate with `--evidence-out`. `--evidence-out` needs `engine_contract` in the fleet file.

### Calibrate the first-token deadline

Without a calibration file, the router starts and logs that the first-token deadline is uncalibrated. To measure the calibration and set `engine.first_token_calibration_path` and `engine.first_token_timeout_s`, see [Running preflight and calibration](../measure/preflight.md).

## Start the router

`narwhal-serve` binds `127.0.0.1` by default. `--host` sets the address that clients reach:

```bash
narwhal-serve --fleet fleet.json --host <router-address> --port 8000
```

The router appends the request journal to `journal.jsonl` beside the profile store, unless `--journal` names another file. When a startup check fails, `narwhal-serve` prints `narwhal-serve: start router: a startup check failed; the log above names it` and exits.

For a standby router and its lease, see [Router lease and failover](../concepts/router-failover.md). For every option, see [`narwhal-serve`](../reference/cli/narwhal-serve.md).

### Check the router

`/ready` returns HTTP 200 with `"status": "ready"` once the router serves:

```bash
curl -fsS http://<router-address>:8000/ready
```

While the router is not ready, `/ready` returns HTTP 503 and names the cause in `reason`. For the states, see [Checking fleet state](../operate/state.md).

## Launch the engines with narwhal-engine

`narwhal-engine` starts an engine from a checked launch plan, as the stages of `narwhal deploy` do. Each command reads or writes one launch directory. `prepare` takes its inputs from the launch record that `NARWHAL_ENGINE_LAUNCH_CONFIG` names and from the `NARWHAL_*` variables of the engine. See [Engine launch settings](../reference/configuration/engine-launch.md) and [Environment variables](../reference/configuration/environment.md).

Run the commands in this order on the engine host:

| Step | Command | Result |
| :---: | --- | --- |
| 1 | `narwhal-engine inspect-host --out <dir>` | Checks the host against the launch record and writes `host-inspection.json` |
| 2 | `narwhal-engine prepare --out <launch>` | Writes a new launch directory with the launch plan |
| 3 | `narwhal-engine check --run <launch>` | Runs the runtime check of the plan and writes `checked.json` |
| 4 | `narwhal-engine start --run <launch> --ready-seconds <n>` | Starts the engine container and waits for its health endpoint |
| 5 | `narwhal-engine probe --run <launch> --out <dir>` | Checks the live engine over HTTP and writes `probe.json` |

`start` applies to container plans. For a native plan, `narwhal-engine start-native` starts the engine process. For every subcommand, see [`narwhal-engine`](../reference/cli/narwhal-engine.md).

For an engine that has a launch directory, these two commands replace the hand-written attestation document and the `narwhal-attest` command:

```bash
python -m narwhal.deployment.attestation_contract.cli capture --run <launch>
python -m narwhal.deployment.attestation_contract.cli serve --run <launch>
```

`capture` writes the attestation document from the evidence of the started engine. `serve` starts the sidecar on the attestation address of the launch plan once the document matches the current evidence. For both commands, see [Module commands](../reference/cli/modules.md).
