---
description: Open the fleet control console from the Narwhal Orchestrator dashboard and read session markers.
---

# Using the console from Grafana

The **Narwhal Orchestrator** dashboard has a **Fleet control** link in its dashboard links, which opens the console in a new tab. The dashboard also marks each action and load job on its charts.

## Open the console from Grafana

The service must be set up as in [Setting up the control service](01-Set-Up-the-Service.md).

1. If the browser reaches the console at an address other than `http://127.0.0.1:18020/console`, set `NARWHAL_CONTROL_CONSOLE_URL` to that address in the workstation's `.env`, or in the router shell for a stack you start by hand. For a console served under Grafana's own address, use its path, such as `/fleet-control/console`.
2. To mark actions and load jobs on the charts, set up [dashboard annotations](#dashboard-annotations).
3. Restart the monitoring stack with the console address: run `narwhal deploy run`, or start the stack by hand as [Dashboard annotations](#dashboard-annotations) describes.
4. Open the tunnel, as in [Reaching the console through the tunnel](02-Open-the-Console.md#reaching-the-console-through-the-tunnel).
5. Open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator` and select **Fleet control**.

The console opens in a new tab. After you connect, the session strip shows **Connected**.

## Dashboard annotations

The **Narwhal Orchestrator** dashboard marks fleet control activity on its charts with two annotation layers:

- **Fleet control actions** draws a dashed purple line at the start of each engine action, overlay, cold restart and restore, labelled with the action and target, such as `drain n7`. A restore draws one line for itself and the engine actions it runs, labelled with those steps, such as `restore: start n3, join n3, leave n4`. A step that failed carries its outcome, such as `restore: start n3, join n3 (failed)`.
- **Load jobs** shades each load job's interval and labels it with the job ID.

<div class="narwhal-panel-row" markdown>

![Request outcomes with a load job and a drain marked.](../../assets/fleet-control/annotations.png)

</div>

Prometheus reads these events from the control service's `GET /metrics`. On a fleet that `narwhal deploy` runs, the `monitoring` stage adds the scrape:

1. In the workstation's `.env`, set `NARWHAL_CONTROL_TOKEN` to the service's token, as [Set the bearer token](01-Set-Up-the-Service.md#set-the-bearer-token) describes, and `NARWHAL_CONTROL_METRICS_URL` to the service's address as Prometheus reaches it. With the default host and port:

    ```bash
    NARWHAL_CONTROL_METRICS_URL=http://127.0.0.1:8020
    ```

2. Run `narwhal deploy run --run <run>`. The router role file holds the token, and the `monitoring` stage starts the stack with the `fleet-control` scrape target and the scrape token derived from the token. A changed `NARWHAL_CONTROL_METRICS_URL` reruns only `monitoring`. A changed `NARWHAL_CONTROL_TOKEN` is a discovery change, as `NARWHAL_ROUTER_TOKEN` is, so it reruns `discover` and every stage after it: set it before the run that deploys the fleet.
3. Query the scrape status:

    ```bash
    curl -fsSG http://127.0.0.1:9090/api/v1/query \
      --data-urlencode 'query=up{job="fleet-control"}' \
      | python3 -m json.tool
    ```

    A value of `1` marks a successful scrape.

To add the scrape to a running fleet without a run, export both variables in the router shell and start the stack by hand with the command in [Starting the monitoring stack](../../deploy/07-Serve-and-Measure.md#starting-the-monitoring-stack), which takes the pair's `--router-url`, `--targets-url` and `--sidecar-url` values. A stack started by hand replaces the run's containers, so the next `narwhal deploy run` starts the stack again from the `.env` values. In a repository checkout, `make observe` reads the same variables.

The stack reads the token from `NARWHAL_CONTROL_TOKEN`, even when the service's `token_env` names another variable, and writes only its scrape token, `HMAC-SHA256(<control token>, "narwhal-metrics-scrape")` in hex, to `prometheus/fleet-control-token`. The service accepts the scrape token on `GET /metrics` alone and refuses it on every other route, so Prometheus can read the events but cannot run an action. After the service restarts with a new token, start the stack again with the new token.

## Framing boundary

With `console.embed_in_grafana` set, the console accepts frames from the `console.grafana_url` origin and from its own origin.

A console served under Grafana's own address, such as `/fleet-control/console`, shares Grafana's origin, so script in Grafana pages can read its token. Serve the console on its own port to keep the token separate from Grafana.
