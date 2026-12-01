---
description: Open the Narwhal Grafana dashboard from a workstation and isolate a second monitoring stack.
---

# Accessing dashboards and isolating listeners

## Accessing the dashboard from a workstation

An open [deployment tunnel](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) already forwards both monitoring ports.

To open a monitoring tunnel, run this from the directory that holds `narwhal-fleet.yaml`, and keep its terminal open:

```bash
narwhal deploy tunnel --forward 13000:3000 --forward 19090:9090
```

The tunnel reaches the primary router's host, as the run's record names it.

On Kubernetes, reach Grafana and Prometheus with `kubectl port-forward`, as [Kubernetes monitoring](../deploy/Kubernetes.md#monitoring) describes.

The dashboard opens at `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`, and Prometheus opens at `http://127.0.0.1:19090`. Grafana grants anonymous Viewer access only when it listens on a loopback address, such as the default `127.0.0.1`, which only the tunnel reaches. On any other address, such as a `grafanaBindAddress` of `0.0.0.0`, Grafana asks every visitor to sign in, including through the tunnel.

To edit dashboards or settings, or to read them where Grafana listens beyond loopback, sign in as `admin`. The password is in `runs/observability/grafana-admin-password`. The stack writes a random password there at mode 0600 on its first start, beside its other state on the host that runs it. Each start sets Grafana's admin password to the contents of that file, so Grafana never keeps the default `admin` password. Grafana reads a copy under the stack's private `runs/observability/mounts/` directory.

## Isolating a second monitoring stack

Grafana listens on port 3000 at `NARWHAL_GRAFANA_BIND_ADDRESS`, default `127.0.0.1`. Give the address alone, because the port is fixed. `make observe` and `narwhal deploy plan` refuse an address with a port, such as `127.0.0.1:13000`. Prometheus listens on `NARWHAL_PROMETHEUS_LISTEN_ADDRESS`, default `127.0.0.1:9090`.

When another monitoring deployment shares the router host, run `make observe` from its own directory. Give it its own fleet name, which names its Compose project, and distinct loopback listeners:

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
narwhal deploy tunnel --remote-address 127.0.0.2 --forward 13000:3000 --forward 19090:19090
```

[Read the dashboard](05-Dashboard.md)
