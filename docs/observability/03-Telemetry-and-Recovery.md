---
description: Inspect Narwhal alerts, troubleshoot the monitoring stack, add a GPU exporter, and retain captures.
---

# Alerts, troubleshooting and captures

## Alert evaluation

Prometheus evaluates the rules in `src/narwhal/observability/stack/prometheus-alerts.yml` and publishes their state in the `ALERTS` series. Each rule carries `severity="page"` or `severity="warn"`, apart from `NarwhalWatchdog`, which carries `severity="watchdog"` and always fires for a dead man's switch, as [Monitor](../operate/02-Monitor.md) describes. Every alert carries the `fleet` label of its series. Prometheus sends firing alerts to the Alertmanager that `--alertmanager-url` names, where you route them by those labels. Without one, the Prometheus alerts page at `/alerts` is the only place alerts show, and nobody is paged.

List the loaded rules on the router host:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/rules | python3 -m json.tool
```

Rules select the router by `job="narwhal-router"`, each engine by `job="engines"` and `iid=<engine identity>`, and each attestation sidecar by `job="sidecars"`.

## GPU metrics

The monitoring stack scrapes the router, the engines, the attestation sidecars and the Narwhal tools. To chart GPU sensor metrics, run a GPU exporter that Prometheus can reach, add a scrape job for it to the stack's `prometheus.yml`, start the stack again, and build the GPU dashboard in Grafana.

In a repository checkout, the file is `src/narwhal/observability/stack/prometheus.yml`, and `make observe` starts the stack again. On a router host that `narwhal deploy` installed, the stack runs from the installed wheel, so the file is under the wheel's package directory, which this prints from the deployment directory:

```bash
.venv/bin/python -c 'import narwhal.observability.stack as s; print(s.__path__[0])'
```

Every install of the wheel replaces that file, so repeat the edit after each `install`, and then start the stack by hand as [Starting the monitoring stack](../deploy/07-Serve-and-Measure.md#starting-the-monitoring-stack) shows.

## Troubleshooting

| Symptom | Check or action |
| --- | --- |
| Browser connection fails | Check the SSH tunnel and the route to the router host |
| `make observe` reports an occupied listener | Stop the reported process or socket unit, or [move to isolated listeners](02-Access.md#isolating-a-second-monitoring-stack) |
| Startup reports a command deadline | Check Docker daemon health, registry reachability, and the [Compose service status](#inspecting-compose-services) |
| Startup reports a container exit or readiness deadline | Inspect the Prometheus and Grafana [Compose logs](#inspecting-compose-services) |
| Prometheus reports `config permission denied`, or Grafana returns dashboard 404 | Follow the [mount permission failure](#mount-permission-failures) steps |
| Router target fails | Check `NARWHAL_ROUTER_URL`, its route from the router host, and Prometheus `/targets` |
| An engine replica disappears from charts | Check its entry in the router's `/narwhal/targets` and its `iid` label |
| Grafana shows an older dashboard | Rerun `make observe` |
| `make observe` fails the [dashboard readiness check](01-Start-and-Verify.md#readiness-contract) | Read the Grafana provisioning log |
| An alert evaluates against the wrong scope | Inspect target relabelling for `job`, `instance`, and `iid` |

After a fix, rerun `make observe`. It returns once the [readiness contract](01-Start-and-Verify.md#readiness-contract) passes.

### Inspecting Compose services

Every Compose command for the stack requires `NARWHAL_RENDERER_TOKEN`, which `make observe` stores in `runs/observability/renderer-token`. The stack's project directory is `runs/observability` under the directory `make observe` ran from, and its project is `narwhal-observability-<fleet name>`, as [Starting Prometheus and Grafana](01-Start-and-Verify.md#starting-prometheus-and-grafana) describes.

From that directory, with `.venv` active, load the token, then query the services:

```bash
export NARWHAL_RENDERER_TOKEN="$(cat runs/observability/renderer-token)"
compose="$(python -c 'from narwhal.observability.stack.start import stack; print(stack.COMPOSE_FILE)')"
project=narwhal-observability-"${NARWHAL_FLEET_NAME:-default}"
docker compose -p "$project" --project-directory runs/observability -f "$compose" ps
docker compose -p "$project" --project-directory runs/observability -f "$compose" logs prometheus grafana
```

### Mount permission failures

1. Rerun `make observe` from the directory that holds `runs/observability`.
2. Read the [staged mount permissions](01-Start-and-Verify.md#staged-monitoring-files) and container logs.
3. Save the failure output in the private deployment record.

## Retaining monitoring captures

- Save deployment addresses and captured responses under `runs/`.
- Attach the verified Prometheus targets and dashboard queries to the load record from the [deployment acceptance sequence](../deploy/07-Serve-and-Measure.md).

[Monitor placement and control](../operate/02-Monitor.md#monitoring-placement-and-control)
