---
description: Open the Narwhal Grafana dashboard from a workstation and isolate a second monitoring stack.
---

# Accessing dashboards and isolating listeners

## Accessing the dashboard from a workstation

An open [deployment tunnel](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) already forwards both monitoring ports.

To open a monitoring tunnel:

1. Open a terminal in the management checkout, the directory that holds `config/`.
2. Open the tunnel, with `--hosts` naming the inventory of the run's last passed `discover`, as in [Opening installed role shells](../deploy/02-Install.md#opening-installed-role-shells). `narwhal deploy status` prints its attempt and directory in the line `discover: passed, attempt <n>, <directory>`:

    ```bash
    H=runs/deploy/first-deploy/stages/discover/attempt-<n>/config/hosts.local.json
    narwhal deploy tunnel --fleet config/fleet.yaml --hosts "$H" --forward 13000:3000 --forward 19090:9090
    ```

    Without `--hosts`, the command reads `hosts.local.json` in the `--config` directory, `config` by default.

3. Keep the tunnel terminal open.

On Kubernetes, reach Grafana and Prometheus with `kubectl port-forward`, as [Kubernetes monitoring](../deploy/Kubernetes.md#monitoring) describes.

The dashboard opens at `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`, and Prometheus opens at `http://127.0.0.1:19090`. Grafana grants anonymous Viewer access through the local tunnel. To edit dashboards or settings, sign in as `admin` with the password in `runs/observability/grafana-admin-password`, a random password that the stack writes at mode 0600 on its first start, beside the stack's other state on the host that runs it. Each start resets Grafana's admin password to that file, so a stack from an earlier release no longer keeps the default `admin` password. Grafana reads a copy under the stack's private `runs/observability/mounts/` directory.

## Isolating a second monitoring stack

Grafana listens on `NARWHAL_GRAFANA_BIND_ADDRESS`, default `127.0.0.1`. Prometheus listens on `NARWHAL_PROMETHEUS_LISTEN_ADDRESS`, default `127.0.0.1:9090`.

When another monitoring deployment shares the router host, run `make observe` from its own directory with its own fleet name, which names its Compose project, and distinct loopback listeners:

```bash
NARWHAL_FLEET_NAME=second-fleet \
NARWHAL_GRAFANA_BIND_ADDRESS=127.0.0.2 \
NARWHAL_PROMETHEUS_LISTEN_ADDRESS=127.0.0.2:19090 \
make observe
```

Grafana binds port `3000` and the image renderer binds port `8081` on the Grafana address. When that address is a wildcard (`0.0.0.0` or `::`), Grafana binds the wildcard and the image renderer binds loopback.

The Grafana `Prometheus` datasource and the readiness probes use the Prometheus address. When that address is a wildcard (`0.0.0.0` or `::`), Prometheus binds the wildcard and the datasource and probes use loopback.

Tunnel to the `127.0.0.2` listeners:

```bash
narwhal deploy tunnel --fleet config/fleet.yaml --hosts "$H" --remote-address 127.0.0.2 \
  --forward 13000:3000 --forward 19090:19090
```

[Read the dashboard](05-Dashboard.md)
