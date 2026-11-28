---
description: Write the fleet control service's private configuration, set its bearer token, and start and check the service on the router host.
---

# Setting up the control service

The fleet control service runs on the router host. Write its configuration and bearer token, start it, and check that it answers.

Fleet control runs on SSH deployments only. On Kubernetes, the `NarwhalFleet` and the fleet controller handle drain, readmission and restarts: see [Engine restarts](../../deploy/Kubernetes.md#engine-restarts), [Recovery](../../deploy/Kubernetes.md#recovery) and [Rerunning after a change](../../deploy/Kubernetes.md#rerunning-after-a-change).

## Prerequisites

- A deployed fleet with its router serving on the router host, as in [Starting and locally verifying the router](../../deploy/07-Serve-and-Measure.md#starting-the-router-pair).
- The router shell: opened with `narwhal deploy shell --run <package> --role router`.
- The monitoring stack, started as in [Starting Prometheus and Grafana](../../observability/01-Start-and-Verify.md#starting-prometheus-and-grafana).
- The baseline fleet configuration file that the router is running.
- A [hook](09-Configuration-Reference.md#hooks) command for each action you plan to run.
- For load jobs, AIPerf on the router host, at the version in [Ordered benchmark points](../../measure/05-Benchmark-Runner.md).

## Write the private configuration

In the router shell, write the example configuration from the installed wheel:

```bash
.venv/bin/python -m narwhal.fleet_control.cli --print-example-config > config/fleet-control.local.json
```

In a repository checkout, the same file is `config/fleet-control.example.json`.

Edit the copy for your deployment with the keys in [Configuration reference](09-Configuration-Reference.md). Each hook, and the `load` and `console` sections, enables one feature. Give the deployment's files by absolute path. The service refuses a relative `fleet`, and the router environment's `NARWHAL_FLEET` is relative, so set `fleet` to the absolute path of the fleet file the router runs. On a fleet that `narwhal deploy` runs, that is the `fleet.json` in the run's `fleet-limits` attempt directory, `runs/deploy/<run-id>/stages/fleet-limits/attempt-<n>/fleet.json` under the deployment directory. The router unit's `--fleet`, which `systemctl --user show -p ExecStart <unit>` prints, names it. The installed `runs/deployment/fleet.json` lacks the engine contract and the limits that `finalize-fleet` and `fleet-limits` add.

The service reads `config/fleet-control.local.json` by default. To use another file, pass `--config` or set `NARWHAL_CONTROL_CONFIG`.

## Router pair values

`narwhal deploy` does not write the service's configuration. For a pair it started, take the `router` values from the deployment inputs in the workstation's `.env`:

| Key               | Value                                                                                                     |
| ----------------- | --------------------------------------------------------------------------------------------------------- |
| `router.urls`     | `NARWHAL_ROUTER_URL`, then `NARWHAL_STANDBY_ROUTER_URL`                                                   |
| `router.load_url` | `NARWHAL_LOAD_BALANCER_URL`, where clients enter                                                          |
| `router.journals` | `journal.jsonl` in each router's `router-start` attempt directory, at the path this host reads it from |

Do not set `router.url` to `NARWHAL_LOAD_BALANCER_URL`: the load balancer answers HTTP 404 for every state, membership and lifecycle route. The service finds the router that controls the fleet from `router.urls`, as [Router](09-Configuration-Reference.md#router) describes.

A fleet without `NARWHAL_STANDBY_ROUTER_SSH` runs one router and no load balancer. Set `router.url` to `NARWHAL_ROUTER_URL` and `router.journal` to that router's journal.

On the router host, a router's attempt directory is under `runs/deploy/<run-id>/` in the deployment directory, and `narwhal deploy status` prints it. Each router writes its journal on its own host, so `router.journals` can list the standby's journal only where this host mounts it. Otherwise set `router.journal` to the primary's journal, and the extracts miss the standby's rows after a takeover.

## Set the bearer token

Generate a token:

```bash
openssl rand -hex 32
```

On a fleet that `narwhal deploy` runs, set it as `NARWHAL_CONTROL_TOKEN` in the workstation's `.env` before the run that deploys the fleet. The router role file then holds it, so the router shell exports it, and the `monitoring` stage gives Prometheus its scrape token, as [Dashboard annotations](03-Grafana-Dashboard.md#dashboard-annotations) describes. Otherwise, export it in the router shell as `NARWHAL_CONTROL_TOKEN`.

Keep the token in your secret store. The console and every API request need it. It is an operator credential: with it a caller can join an engine, so never give it to monitoring or any other service. Prometheus scrapes `GET /metrics` with a read-only token derived from it, as [Dashboard annotations](03-Grafana-Dashboard.md#dashboard-annotations) describes.

The service sends the router's own [control token](../../HTTP-API.md#control-token) with each drain, readmission, join and removal, from `NARWHAL_ROUTER_TOKEN`. The router shell already exports it from the router's role file. The two tokens must differ, because the service's token reaches browsers and Prometheus; the service refuses to start when they match or when `NARWHAL_ROUTER_TOKEN` is unset or shorter than 32 random bytes.

## Start the service

In the router shell, run:

```bash
.venv/bin/python -m narwhal.fleet_control.cli --config config/fleet-control.local.json
```

The service runs in the foreground. To change the log level, add `--log-level` with `critical`, `error`, `warning`, `info` (default) or `debug`.

If the configuration or token is invalid, a hook's command cannot start, or the listener address is unavailable, the service exits with status `2` and lists every problem after `fleet control failed:`. [Hook execution](09-Configuration-Reference.md#hook-execution) lists the hook checks.

## Check the service

From another router-host shell with the token exported, run:

```bash
curl -fsS -H "Authorization: Bearer $NARWHAL_CONTROL_TOKEN" http://127.0.0.1:8020/api/health
```

An idle service returns:

```json
{"status": "ok", "session": null, "job": null, "in_progress": null, "in_progress_since": null}
```

Next, [open the console](02-Open-the-Console.md).

## Upgrading from 0.13

The reference engine hook moved from the tools checkout into the wheel, from `tools.fleet_control.engine_hook` to `narwhal.fleet_control.engine_hook`. In each engine hook's `argv`, replace the module:

```json
"argv": [".venv/bin/python", "-m", "narwhal.fleet_control.engine_hook",
         "--launch-dirs", "config/fleet-control.launch-dirs.json", "pause"]
```

A configuration that still names a `tools.fleet_control` module stops the service at startup with `module tools.fleet_control.engine_hook moved to narwhal.fleet_control.engine_hook`. The reference engine hook no longer stops or starts an engine, so remove the `engine_stop` and `engine_start` hooks that run it; the service refuses them at startup. Bring a stopped engine back with `narwhal deploy run`.

A relative `fleet` is refused. 0.13 resolved it against the directory the service started in, and the 0.13 example used `config/fleet.production.json`. Give `fleet` as an absolute path, as [Write the private configuration](#write-the-private-configuration) describes, or the service stops at startup with `fleet must be an absolute path`.

## Stop the service

Press Ctrl+C in the service's shell. This also stops any running load job.
