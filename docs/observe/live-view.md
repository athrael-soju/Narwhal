---
description: Each part of the terminal view that narwhal fleet watch and narwhal dev watch draw, and where its figures come from.
type: guide
---

# Reading the live view

The live view displays engine roles, load, lifecycle states, recent latency measurements and role changes. `narwhal dev watch` draws it for a local fleet and `narwhal fleet watch` for a fleet on SSH hosts, both from the `/narwhal/state` and `/metrics` routes of the router.

For the options, see [`narwhal dev`](../reference/cli/dev.md) and [`narwhal fleet`](../reference/cli/fleet.md). For the fields behind the view, see [State route](../reference/http-api/state.md) and [Traffic metrics](../reference/telemetry/traffic-metrics.md).

## Prerequisites

- A running fleet. `narwhal dev watch` needs a launched local fleet, as in [Running a local fleet](../deploy/local.md).
- For `narwhal fleet watch`, SSH access from the workstation to the router hosts, or a router URL reachable from the workstation, and the control token: the secrets file of the fleet file, or `NARWHAL_ROUTER_TOKEN`. `narwhal dev watch` reads the token of the local fleet itself.

## Open the view

### Watch a local fleet

```bash
narwhal dev watch
```

The command reads the fleet in `runs/dev`. Pass `--run` for another run directory.

### Watch a fleet on SSH hosts

```bash
narwhal fleet watch
```

The command reads the routers in the fleet file, over SSH. After a takeover it reads the router that holds the lease. To read a router that is directly reachable from the workstation, such as the local end of a tunnel, pass `--router` with its base URL, once for each router of a pair. `--router` stops the command from reading `narwhal-fleet.yaml` by default, so pass `--fleet` with it to read the control token from the secrets file, or set `NARWHAL_ROUTER_TOKEN`.

`narwhal fleet watch` does not support `--target kubernetes`, because the workstation has no network access to the routers of a cluster. Watch a Kubernetes fleet in Grafana, as in [Reading the dashboard](dashboard.md).

### Configure the refresh interval

Both commands redraw every second until you press Ctrl+C. `--interval` sets the seconds between redraws. `--once` takes two readings one interval apart, prints one frame and exits. `narwhal dev watch --once` prints the frame as JSON, and `narwhal fleet watch --once` prints it as text.

When standard output is not a terminal, the commands print plain-text snapshots without the history or trend columns.

## Observe an engine role change

A role change shows in three places of the view. To see one on a local fleet, run `narwhal dev demo`, which draws the same view and changes its load halfway through.

1. Find an engine in the engine table and note its `role`.
2. Watch the row. In the frame in which the controller moves the engine, `role` shows the new role, highlighted.
3. In the frames that follow, read the `role, last <seconds> s` column of the same row. A vertical mark separates the color of the old role from the color of the new one.
4. Read the `role switches` line. The counter increments, and the most recent entry identifies the engine and its new role.

The `controller` line shows the decision behind the change while it is the last decision, as `moved to` and the new split.

The sections below describe each part of the view for lookup.

## Read the heading

The first line shows the served model, the URL of the router that responded and the run directory or the fleet file. The second line shows the number of prefill and decode engines. `narwhal dev watch` adds the slots of each engine. After the second reading, the line ends with `figures cover the last <seconds> s`: latency and throughput are calculated from the difference between the latest and oldest samples within the displayed window, up to 30 seconds.

## Read the engine table

The table has one row for each engine:

| Column | Shows |
| --- | --- |
| `engine` | The engine ID. |
| `role` | `prefill` or `decode`. The view highlights the role in the frame in which it changed. |
| `requests` | The router's requests on the engine, as a bar and a count. |
| `state` | `live`, `draining`, `ejected` or `quarantined`. |
| `role, last <seconds> s` | The role of the engine in each earlier frame, newest on the right, in the color of the role. A vertical mark shows the frame in which the role changed. |

For `ejected` and `quarantined`, see [Engine health](../concepts/engine-health.md). For `draining`, see [Draining and readmitting engines](../operate/drain.md).

## Read the latency and throughput figures

The second table shows the time to first token and the time per output token at the median and the 95th percentile, and the served requests and the output tokens per second. The view computes each figure from the change of the router's histograms and counters over the window in the heading. The `trend` column draws the value of each earlier frame, scaled between the lowest and the highest value shown.

The view displays `-` when no request completed during the measurement window.

## Read the totals

The line below the figures shows three counts since the router started:

- **`served`**: Completed requests.
- **`failed`**: Failed requests.
- **`refused, rejected or expired`**: Requests that the router refused at admission, rejected or let expire. For each outcome, see [Admission and retries](../concepts/admission.md).

## Read the role switches

The `role switches` line shows the number of role switches that the router reports and the last five, newest first, each as the engine and its new role with the time since the view saw it.

The `controller` line shows the last decision of the role controller. `moved to 3P:1D` means that the controller applied a split of three prefill and one decode engines. Any other line starts with the result and shows the split the fleet stays at and, when it differs, the split the controller evaluated. The reason for the decision follows the split when the controller reports one. For the decisions, see [Role control](../concepts/role-control.md).

During `narwhal dev demo`, a `load` line shows the phase of the demo.

## Recognize a lost or restarted router

When a read fails, the view shows `router unreachable:` and the error, and it tries again at the next interval. When the router changed or its counters fell, the view clears its window, the role history and the trends, and starts again from the new router's readings.
