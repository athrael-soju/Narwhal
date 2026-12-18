---
description: The variables, markers, rows and panels of the Narwhal Orchestrator dashboard in Grafana and the question that each panel answers.
type: guide
---

# Reading the dashboard

When latency rises, select the affected fleet and time range in Narwhal Orchestrator, compare the latency panels with the traffic, then inspect the engines that served it. [Investigate a latency rise](#investigate-a-latency-rise) walks through those steps, and the sections after it describe each row.

For the metrics behind the panels, see [Traffic metrics](../reference/telemetry/traffic-metrics.md), [Role control metrics](../reference/telemetry/control-metrics.md), [Engine and runtime metrics](../reference/telemetry/engine-metrics.md) and [Deployment and process metrics](../reference/telemetry/process-metrics.md).

## Prerequisites

- A monitoring stack that scrapes the fleet, with Grafana open at the dashboard `narwhal-router`, as in [Setting up monitoring](monitoring.md).

## Choose what the dashboard shows

### Set the variables

| Variable | Selects |
| --- | --- |
| **Data source** | The Prometheus data source that the panels query. |
| **Fleet** | One value of the `fleet` label. Every query matches it. |
| **Router** | The routers whose series the panels read, all by default. |
| **Engine detail** | The engines in the **Engines** and **GPUs** rows, all by default. |

### Set the time range

The dashboard opens on the last 15 minutes and refreshes every 5 seconds. The tables of the headline row and the **Engine joins and leaves** table count over the whole displayed range, so a longer range changes their numbers.

### Know which router a panel reads

A router pair exports two sets of series. The panels that show router state, such as the pools, admission, the queues and the retry credits, read the active router: the selected router whose last scrape succeeded and that reports ready. When no router qualifies, they read the scraped router with the highest lease epoch.

A router restart resets its latency histograms, so the quantiles start again from the restart.

### Read the markers

The panels carry these vertical markers:

| Marker | Marks |
| --- | --- |
| **Narwhal warnings** | The start of a firing alert with the severity `warn`. |
| **Narwhal pages** | The start of a firing alert with the severity `page`. |
| **Membership changes** | A new membership generation on a ready router. |
| **Router takeovers** | A router that claimed a new lease epoch. |
| **Engine drains** | An engine that left placement for a drain. |
| **Engine readmissions** | An engine that returned to placement. |

## Investigate a latency rise

1. Set **Fleet** to the affected fleet, and set the time range so that it starts before the rise. The headline tables count over the whole displayed range.
2. Read **Latency** in the headline row. **TTFT %SLO** and **TPOT %SLO** show which target the 95th percentile approaches or exceeds. In the **Latency and token throughput** row, find the time at which that percentile left the SLO line.
3. Inspect the traffic at that time. **Request outcomes** shows whether the offered rate rose and whether requests began to end as refused, rejected or expired. **Token throughput** shows whether the prompt or the output tokens per second changed with it.
4. Find where requests waited. TTFT runs from the arrival of a request to the end of its prefill, so compare a TTFT rise with **Queue depth** and with the admission queue and prefill seat lines of **Request waiting time**. TPOT runs from the end of prefill to the last output token, so it includes the KV handoff and the wait for a decode seat. Compare a TPOT rise with the decode seat line of **Request waiting time**, the decode line of **Queue depth** and the decode pool in **Pool pressure**.
5. Check the engines. The markers show an engine drain, a membership change or a router takeover at that time, and **Engine role history** shows a role change or an ejected or draining period. In the **Engines** table, read **State**, **Resident**, **Running** and **KV cache** of the engines in the loaded role.

## Read the headline row

- **Requests**: Did the fleet serve what clients offered? The table counts the requests that ended in the displayed range: **Offered**, **Served**, **Cancelled**, and **Refused**, **Rejected**, **Failed** and **Expired**. **Within SLO** is the share of ended requests that met both the TTFT and the TPOT target. **Dropped** is the share that was refused, rejected, failed or expired.
- **Latency**: How close is the latency to the SLO? **TTFT %SLO** and **TPOT %SLO** give the 95th percentile as a share of the target that the router had, amber from 80% and red from 100%. **TTFT p95** and **TPOT p95** give the same percentiles as times.
- **Router**: Does each router admit requests, and do alerts fire? The panel shows the readiness of each router scraped in the last 15 seconds and the number of firing Narwhal alerts.

## Read the Engines row

The table shows what each engine does now. It has one row for each engine, 8 engines to a page:

| Column | Shows |
| --- | --- |
| **Engine**, **Backend** | The engine ID and the engine backend. |
| **Role** | Prefill or Decode, and N/A when the router reports neither. |
| **State** | The most serious state of the engine. |
| **Resident** | The router's requests on the engine, as a bar scaled to the busiest engine. |
| **Running** | The requests that the engine reports as running, as a bar scaled to the busiest engine. |
| **KV cache** | The engine's KV cache use, on a scale to 100%. |
| **Prefix hits** | The share of prompt tokens that the engine served from its prefix cache. |
| **Tokens/s** | Prompt tokens per second on a prefill engine, and output tokens per second on a decode engine. |
| **GPU busy**, **GPU power** | The mean utilization of the engine's GPUs and their total power draw, from the NVIDIA Data Center GPU Manager (DCGM) exporter. N/A until Prometheus scrapes an exporter for the engine. |

**State** ranks the states in this order and shows the first that applies: Restarting, Unreachable, Blocked, Validating, Ejected, Leaving, Draining, Quarantined, Verifying, Probation, Preflight, Profiling, Calibrating, Probing, Backlogged, Switching and Serving. Restarting is an engine that is unreachable during a drain. Leaving is an engine that a removal drains before it leaves the membership. Preflight, Profiling and Calibrating come from a Narwhal tool that reports the engine, as in [Scrape the measurement tools](monitoring.md#scrape-the-measurement-tools). Probing is an engine that serves requests from a client other than a router or a reporting tool. Backlogged is an engine with waiting requests. Switching is an engine that still finishes requests of its previous role. For the health states, see [Engine health](../concepts/engine-health.md).

**Engine role history** shows the role of each engine over time, in the rows of the table, followed by the engines that left during the displayed range. Quarantined, Draining, Leaving, Ejected, Validating, Blocked, Unreachable and Restarting periods replace the role for their duration.

## Read the Latency and token throughput row

- **Time to first token**: The p50, p95 and p99 of the time from a request's arrival at the router to the end of its prefill, with the SLO target as a line.
- **Time per output token**: The p50, p95 and p99 of the mean decode interval of each completed request, with the SLO target as a line.
- **Token throughput**: The prompt tokens per second that the engines report and the output tokens per second that the router observes.

The SLO line is named `SLO (configured)` or `SLO (derived)` after the origin of the target.

## Read the Request outcomes and fleet events row

- **Request outcomes**: Which outcome takes the requests that are not served? The panel plots the offered rate and the rate of each outcome: completed, failed, refused (predictive), rejected (capacity), rejected (not ready), expired, cancelled and invalid. For the cause of each, see [Requests and latency](../troubleshooting/requests.md).
- **Fleet events**: Which alerts fired, and for which engine? The timeline has one row for each alert and engine, red while a page alert fires and amber while a warning fires. See [Alert rules](../reference/telemetry/alerts.md).
- **Engine joins and leaves**: Did the membership change? The table has a Join row and a Leave row for the displayed range. **Completed** counts the engines that joined or left, **Refused** counts the refused requests, and **Cancelled** counts the leaves that a readmission or a whole-wave hold ended.

## Read the Pool assignments row

**Pool assignments** plots the number of engines in the prefill pool and in the decode pool, and the number of ejected engines. Lines with the same count overlap, and the legend shows the last value of each.

## Read the Pool pressure, admission and queue depth row

- **Pool pressure**: How loaded is each pool against its latency target? The panel plots the scheduler's load of the prefill and the decode pool as a fraction of the target.
- **Admission in-flight**: How close is the router to its in-flight limit? The panel plots the requests with an admission seat against the limit.
- **Queue depth**: Where do requests wait? The panel plots the requests in the admission queue and those that wait for a prefill or a decode seat.

For the limit and the queue, see [Admission and retries](../concepts/admission.md).

## Read the Request waiting time and retries row

- **Request waiting time**: How long do requests wait at each stage? The panel plots the p95 wait in the admission queue, for a prefill seat and for a decode seat, and the p95 time a request keeps its admission seat.
- **Retries and early exits**: The rates of retry attempts, of retries that the shared quota denied, of requests completed after a retry and of requests that ended before input sizing.
- **Retry credits**: The retry credits that the router has for new retries.

## Read the Deployment row

The deployment row uses status from whichever router reported most recently.

- **Stages not passed**: Counts the stage instances in the latest run that did not pass. It shows N/A until a router reports deployment status.
- **Stage table**: Lists each stage that did not pass and its state. If all stages passed, the table says `No stage reported as not passed`.
- **Deployment age**: Shows elapsed time since the last full deployment, the last successful preflight, and the measurements used for the current profiles and calibration. A run that reuses profiles or calibration keeps their original measurement times.
- **Reused evidence**: Lists stage instances copied from an earlier run and identifies that run. It says `No reused evidence` when the latest run copied none.
- **Fabric edges**: Compares measured bandwidth on each directed edge with the handoff budget for its source engines. The panel covers edges between hosts; a fleet on one host has no measured edge.
- **Engine attestation**: Shows each engine's attested binding digest. A new digest means the router recorded a different engine binding.
- **Supervisor restarts**: Counts router and sidecar restarts under Docker's restart policy, plus engine container restarts reported by Kubernetes.

For a stage that did not pass, see [Deployment stages](../troubleshooting/deploy.md).

## Read the Router event loop row

**Router event loop** plots the share of time that the router's event loop is busy and the lag of its monitoring deadline.

## Read the GPUs row

The row is collapsed when the dashboard opens. Its panels plot each engine's GPUs from the NVIDIA DCGM exporter, and they stay empty until Prometheus scrapes one. See [Scrape the engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus).

- **GPU busy**: How busy are the engine's GPUs? The panel plots their mean utilization.
- **GPU memory**: How much GPU memory does the engine hold? The panel plots the memory in use on its GPUs.
- **GPU power**: How much power does the engine draw? The panel plots the total power draw of its GPUs.

## Read the Router pair row

The row is collapsed when the dashboard opens.

- **Router roles**: Which router holds the lease? The timeline shows each router as Active, Standby, Fenced or Down, with its lease epoch in a lane below.
- **Lease witness**: Does the witness of an SSH router pair agree? The timeline shows when the witness counts each router's lease as unexpired and shows the witness as Down while its scrape fails. The lanes below show the lease epoch, the claims the witness refused in the last minute and the seconds left before a witness that started without its state file grants a lease. When Prometheus scrapes no witness, one lane says `No witness is scraped for this fleet`.

For the lease and a takeover, see [Router lease and failover](../concepts/router-failover.md).
