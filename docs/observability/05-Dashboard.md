---
description: Read the Narwhal Orchestrator dashboard from the service-level headline down to individual engines.
---

# Reading the dashboard

Use the **Narwhal Orchestrator** dashboard to find where a problem starts. The headline row shows whether requests meet their SLOs. The engine, outcome and pool panels below it show how the fleet carries the load and why requests drop. The latency, admission, queue, retry and router event-loop panels at the bottom show where delays and failures start.

Select a row title to hide or show its panels. [Headline row](#headline-row) describes the **Headline** row. [Engines and engine role history](#engines-and-engine-role-history) describes the **Engines** row. The section with the same title describes every other row.

Open the dashboard through the tunnel in [Accessing the dashboard from a workstation](02-Access.md#accessing-the-dashboard-from-a-workstation).

The dashboard is about 3,900 pixels tall with every row open. Grafana's image renderer caps a render at 3,000 pixels, its `BROWSER_MAX_HEIGHT` default. A render of `/render/d/narwhal-router/narwhal-orchestrator` with a larger `height` stops at the **Deployment** row. To render the rows below it, use one of these:

- `height=-1`, a full-page capture that the cap does not apply to
- a higher `BROWSER_MAX_HEIGHT` on the renderer
- single-panel renders of those rows

[Needs verification: a full-page render with `height=-1` through Grafana 13]

## Walkthrough

[![Dashboard walkthrough title frame.](../assets/observability/walkthrough/thumbnail.png)](../assets/observability/walkthrough/index.html){ .narwhal-walkthrough-trigger }

<dialog id="dashboard-walkthrough" class="narwhal-walkthrough-dialog" aria-label="Dashboard walkthrough"><button type="button" class="narwhal-walkthrough-close" aria-label="Close walkthrough">×</button><iframe title="Dashboard walkthrough"></iframe></dialog>

<script>
(() => {
  const trigger = document.querySelector(".narwhal-walkthrough-trigger");
  const dialog = document.querySelector("#dashboard-walkthrough");
  const frame = dialog.querySelector("iframe");

  trigger.addEventListener("click", (event) => {
    event.preventDefault();
    frame.src = trigger.href;
    dialog.showModal();
  });
  dialog.querySelector("button").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("close", () => { frame.src = "about:blank"; });
})();
</script>

## Selectors

**Fleet** picks the one fleet whose series every panel and marker reads. It selects by the `fleet` label that Prometheus gives each series, and it defaults to the first fleet. It scopes the engines' own series too, so two fleets that share an engine ID never add up. It has no All option, because the panels that follow the active router and count each series once expect one router pair.

The **Router** selector scopes every panel built from router metrics. **Engine detail** narrows the engine table and **Engine role history** to the engines you pick. Both default to All.

With a [router pair](01-Start-and-Verify.md#monitoring-a-router-pair) selected, these panels read the [active router](#engines-and-engine-role-history):

- **Router**
- the engine table
- **Engine role history**
- **Pool assignments**
- **Pool pressure**
- **Admission in-flight**
- **Queue depth**
- **Retry credits**

The panels that count requests add the counts of every selected router. These include **Requests**, **Latency** and the latency percentiles. Each router counts only the requests it handled, so the sum counts no request twice across a takeover. The former router finishes its open streams after its last successful scrape. Prometheus never receives those counts, so the sum leaves them out.

When two routers report ready at once, the panels follow both. **Router** shows each as Ready. The router-state charts draw one series for each router. `NarwhalMultipleRoutersReady` pages for this state.

## Colours

Each colour keeps one meaning on every panel. In the headline row, cells that judge the service fill green, yellow or red, and count cells show plain values.

These colours mark the engine roles, the phases and completed work on every panel:

| Colour      | Hex                  | Meaning                                                                       |
| ----------- | -------------------- | ----------------------------------------------------------------------------- |
| Teal        | `#299E97`            | Prefill role, pool and phase, **Prefill/s** and TTFT p95                      |
| Teal shades | `#1A847E`, `#49B7B0` | TTFT p50 and p99                                                              |
| Blue        | `#336B9E`            | Decode role, pool and phase, **Decode/s** and TPOT p95                        |
| Blue shades | `#21537E`, `#69A2D8` | TPOT p50 and p99                                                              |
| Violet      | `#8C84CE`            | Colocated role                                                                |
| Green       | `#56A64B`            | Serving, completed, readmission markers, KV cache below 80% and headline values within their limit |

The engine table and **Engine role history** colour engine states:

| Colour       | Hex       | Meaning                                                                    |
| ------------ | --------- | -------------------------------------------------------------------------- |
| Amber        | `#C8963E` | Backlogged, Probation, Verifying and KV cache from 80%                     |
| Burnt orange | `#E0752D` | Quarantined                                                                |
| Red          | `#D44A3A` | Ejected, Unreachable and KV cache from 95%                                 |
| Maroon       | `#A11D1D` | Blocked                                                                    |
| Magenta      | `#9E4AA4` | Switching and Validating                                                   |
| Grey         | `#8E9196` | Draining, Restarting, N/A, the engine table bars and drain markers         |
| Brown        | `#9C6B4E` | Probing, Calibrating, Profiling and Preflight                              |
| Slate        | `#4F6D7A` | Leaving                                                                    |

The charts and the headline row colour request outcomes, alerts, status values and the router's own measurements:

| Colour       | Hex       | Meaning                                                                                                      |
| ------------ | --------- | ------------------------------------------------------------------------------------------------------------ |
| Light blue   | `#5794F2` | offered                                                                                                      |
| Pale blue    | `#8AB8FF` | ended before sizing                                                                                          |
| Light yellow | `#FFEE52` | cancelled                                                                                                    |
| Yellow       | `#F2CC0C` | refused, retries denied, warnings, the pool target, the in-flight limit and headline values near their limit |
| Orange       | `#FF9830` | rejected                                                                                                     |
| Pink         | `#FF7383` | invalid                                                                                                      |
| Red          | `#D44A3A` | failed, pages, SLO lines, ejected engines and headline values past their limit                               |
| Dark red     | `#C4162A` | expired requests                                                                                             |
| Purple       | `#B877D9` | retry attempts and retry credits                                                                             |
| Dark purple  | `#A352CC` | admission queue and wait, and event-loop lag                                                                 |
| Light purple | `#CA95E5` | seat time, requests in flight and event-loop busy share                                                      |
| Cyan         | `#00BCD4` | membership change markers                                                                                    |
| Light green  | `#96D98D` | router takeover markers                                                                                      |

## Headline row

The **Requests** and **Latency** tables summarise the selected time range.

**Router** shows two things. It shows whether the active router admits traffic, named by its instance. It also shows how many Narwhal page and warning alerts are firing now, so a healthy fleet shows 0. The count leaves out `NarwhalWatchdog`, which always fires, as [Monitor](../operate/02-Monitor.md) describes. When no selected router answered its scrape in the last 15 seconds, **Router** shows each one as Offline.

| Requests column                    | Shows                                                                          |
| ---------------------------------- | ------------------------------------------------------------------------------ |
| Within SLO                         | Share of ended requests that met both the TTFT and TPOT SLOs                   |
| Offered, Completed, Cancelled      | Requests clients sent, requests completed and requests their clients abandoned |
| Dropped                            | Share of ended requests with outcome refused, rejected, failed or expired         |
| Refused, Rejected, Failed, Expired | The count of each dropped outcome                                              |

Ended requests are those with outcome completed, failed, refused, rejected, expired or cancelled.

| Latency column         | Shows                                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------------------- |
| TTFT / SLO, TPOT / SLO | 95th-percentile time to first token and time per output token as a share of the SLO the router ran with |
| TTFT p95, TPOT p95     | The same percentiles as times                                                                           |

The router's time to first token runs from request arrival to the end of prefill, as in [Latency and token throughput](#latency-and-token-throughput). A client's first token also waits for the KV handoff and the first decode step, so a client measures a longer time.

Status colours:

| Value                     | Green       | Yellow      | Red                  |
| ------------------------- | ----------- | ----------- | -------------------- |
| Within SLO                | 95% or more | 90% to 95%  | below 90%            |
| Dropped                   | below 1%    | 1% to 5%    | 5% or more           |
| TTFT / SLO and TPOT / SLO | below 80%   | 80% to 100% | 100% or more         |
| Admission                 | Ready       |             | Not ready or Offline |
| Alerts                    | 0           |             | 1 or more            |

**Router roles**, below the tables, gives each selected router a lane. The lane shows the router's lease role over the selected time range, from [`narwhal_router_role`](../telemetry/03-Metrics-and-Control.md#reading-router-lease-gauges). The lane colours are green for Active, grey for Standby, maroon for Fenced, and red for Down while the router's scrape fails. A second lane for each router shows its `narwhal_router_lease_epoch`.

In a takeover, the router that held the lease turns Fenced while it finishes its open streams. It then turns Down, and Standby once it restarts. The other router turns Active at a higher epoch.

**Lease witness**, below it, shows the [`narwhal-witness`](../telemetry/03-Metrics-and-Control.md#reading-the-lease-witness) of a pair started with `--lease-url`. Each router gets a green lane while the witness counts its lease unexpired, and the Witness lane turns red while the witness's scrape fails. The lanes below give the lease epoch, the claims the witness refused in the last minute and the seconds left of a start hold. When Prometheus scraped no witness for the fleet in the selected time range, the panel shows one lane labelled **No witness is scraped for this fleet**. A fleet with a single router shows it because it has no witness. A router pair shows it when the monitoring stack was started without `--witness-url`.

## Engines and engine role history

The engine table shows each engine the active router lists, 8 engines per page. A row gives the engine's backend, current role, state and load.

The active router is the selected router that reports ready and that Prometheus scraped in the last 15 seconds. When no such router reports ready, as during a whole-wave drain, the panels follow the scraped router with the highest `narwhal_router_lease_epoch`. That router holds the lease, or held it last. The panels follow all routers that tie, such as routers without fencing. When Prometheus scraped no router, the table lists the engines Prometheus scrapes.

**Engine role history** beside it lists the same engines in the same order. Each lane is level with its row in the table. The panel shows how the roles changed over the selected time range, following the router active at each moment.

Each panel has its own page controls. Page *n* of one panel lists the same engines as page *n* of the other.

Engines that left during the selected time range follow the current engines. Each carries its ID and `(left)` as its label, and its lane ends at the engine's last sample.

**Role** and **State** tell you what the engine does and whether it takes placements. The **Resident** and **Engine running** bars scale to the busiest engine.

| Column         | Shows                                                                                                                                                                                                  |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Engine         | Engine ID (`iid`)                                                                                                                                                                                      |
| Backend        | Logo of the engine's backend, vLLM, SGLang, TensorRT-LLM or llama.cpp                                                                                                                                                           |
| Role           | Current pool assignment: Prefill, Decode or Colocated                                                                                                                                                  |
| State          | The most serious [engine state](#engine-states)                                                                                                                                                        |
| Resident       | Narwhal requests currently on the engine                                                                                                                                                               |
| Engine running | Requests the engine reports as running in `vllm:num_requests_running`, `sglang:num_running_reqs` or `trtllm_num_requests_running`                                                                                                     |
| KV cache       | KV cache use from `vllm:kv_cache_usage_perc`, `sglang:token_usage` or `trtllm_kv_cache_utilization`, amber from 80% and red from 95%                                                                                                  |
| Prefix hits    | Share of prompt tokens served from the engine's prefix cache: `vllm:prefix_cache_hits_total` over `vllm:prefix_cache_queries_total`, `sglang:cached_tokens_total` over `sglang:prompt_tokens_total`, or `trtllm_prompt_cached_tokens_total` over `trtllm_prompt_tokens_total` |
| Tokens/s       | Prompt tokens prefilled per second on prefill engines, and output tokens per second on decode and colocated engines                                                                                    |

In **Engine role history**, teal means Prefill, blue means Decode and violet means Colocated. A change between roles is a role flip. While an engine is out of service, its row takes the colour of its **State** cell in the engine table.

## Request outcomes and fleet events

**Request outcomes** plots client requests per second by outcome. In a healthy fleet, **completed** follows **offered** and the other series stay near zero. When a gap opens between those two lines, the series that rises in the gap shows where the missing requests went.

| Series               | Requests per second                                                                                                                |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| offered              | Original completion requests received, including early refusals                                                                    |
| completed            | Requests completed successfully                                                                                                    |
| failed               | Requests that ended in an error                                                                                                    |
| refused (predictive) | Requests that predictive admission refused with HTTP 429, for any [refusal cause](../telemetry/01-Journal.md#refusal-causes) |
| rejected (capacity)  | Requests refused with HTTP 429 at the router in-flight limit or under router saturation                                            |
| rejected (not ready) | Requests refused with HTTP 503 for router readiness, such as during a whole-wave hold (reason `not_ready`)                         |
| expired              | Requests that their admission or total deadline stopped                                                                           |
| cancelled            | Requests their client abandoned before completion                                                                                  |
| invalid              | Requests rejected with HTTP 400 as invalid                                                                                         |

A standby whose last probe found its primary controlling the fleet counts its refused requests apart, in `narwhal_standby_refusals_total`. No series or headline column shows them.

The [shipped HAProxy configuration](../operate/01-Start-Routers.md#configuring-the-client-path) sends a standby no requests. This count rises only for requests that reach the standby another way.

Every other router counts its refusals as **rejected (not ready)**. The refusals of a fenced router raise **Dropped**. So do the refusals of a standby that waits for the lease of a killed primary to expire.

Alerts appear on both panels. When a Narwhal alert starts firing, a red (page) or yellow (warning) dashed marker appears on **Request outcomes**. Hover over a marker for its severity and, for `NarwhalEngineDown`, the engine.

**Fleet events** gives each alert its own row. `NarwhalEngineDown` gets one row per engine. A red or yellow bar marks the time the alert fires. Compare the two panels to see which alert fired while a series rose.

When no alert fired in the selected time range, **Fleet events** shows one empty row labelled **No alerts in this window**.

A cyan marker on every chart marks a membership change. The dashboard compares each router's [membership generation](../telemetry/03-Metrics-and-Control.md#reading-membership-changes) at each point of the chart with the point before. It marks a change only on a router that reported ready at the earlier point and reports ready at this one.

A join, a removal, and a router restart that returns to the fleet file's engines each change the generation. The dashboard does not mark a standby that takes over, because it was not ready before. It does not mark a router that restarts as a standby, because it is not ready after.

The marker appears at the first point after the change. On short ranges that is up to 15 seconds later. On long ranges it is up to one point later, and one marker can cover several changes. Hover over a marker for the router instance.

A grey marker on every chart marks the start of an engine drain. It appears when the active router's `narwhal_engine_draining` for the engine turns from `0` to `1`.

A green marker marks a readmission. It appears when the gauge turns back to `0`, as after `narwhal fleet readmit`. It also appears when `narwhal_engine_readmissions_total` rises, which happens when the router returns an ejected engine to placement itself.

Both markers come from the router. They mark a drain or readmission from any source: `narwhal fleet`, a script that calls the lifecycle API, or the router's own recovery. Hover over a marker for the engine and, for a readmission, its evidence.

A light green marker on every chart marks a router takeover. A takeover is a router whose `narwhal_router_lease_epoch` is above `0` and differs from its value at the point before. The dashboard marks a standby that claims the lease. It also marks a single router that restarts and claims a new epoch between two points. It does not mark a router without a sample at the point before. Hover over a marker for the router that claimed the lease.

**Engine joins and leaves**, below **Fleet events**, counts the joins and removals in the selected time range, in a **Join** row and a **Leave** row. **Completed** counts engines that joined or left. **Refused** counts refused requests and turns yellow from 1. **Cancelled** counts leaves that a readmission or a whole-wave hold ended before the engine left. A join cannot be cancelled, so the **Join** row shows `N/A` there.

## Pool assignments

**Pool assignments** shows how many engines serve each phase over time.

The teal line counts prefill engines, the blue line counts decode engines and the red line counts engines the breaker ejected. Mirrored steps in the teal and blue lines mark a role flip.

## Latency and token throughput

**Time to first token** plots the p50, p95 and p99 time from router arrival to the end of prefill. **Time per output token** plots the same percentiles of each ended request's average time between output tokens after prefill. Each panel draws the selected router's SLO as a dashed red line. When p95 is above that line, more than 5% of requests in the window missed the SLO.

**Token throughput** plots two rates: prompt tokens the engines prefill (**Prefill/s**) and output tokens the router observes (**Decode/s**). Prefill/s leaves out engines in the decode role, which count each prompt they receive or already hold. On vLLM, it counts the `local_compute` and `local_cache_hit` prompt tokens, or `vllm:prompt_tokens_total` on engines that report only the total. On SGLang and TensorRT-LLM, it counts `sglang:prompt_tokens_total` or `trtllm_prompt_tokens_total`.

## Pool pressure, admission and queue depth

**Pool pressure** plots each pool's load as a fraction of its SLO target, and the dashed yellow line at 1 marks the target. When a pool's load stays at or above `controller.thresholds.expand` (default 1.0), [reactive role control](../concepts/02-Role-Control.md#expansion-and-consolidation) can move an engine into that pool.

**Admission in-flight** plots the requests holding an admission seat (`narwhal_admission_inflight`) against the router [in-flight limit](../configuration/02-Serving-and-Role-Control.md#in-flight-limit) (`narwhal_admission_inflight_limit`), drawn as a dashed yellow line.

**Queue depth** plots the requests waiting at each stage:

| Series    | Metric                    | Requests waiting                                                                          |
| --------- | ------------------------- | ----------------------------------------------------------------------------------------- |
| admission | `narwhal_queued`          | For an admission seat                                                                     |
| prefill   | `narwhal_waiting_prefill` | For a prefill [engine seat](../configuration/02-Serving-and-Role-Control.md#engine-seats) |
| decode    | `narwhal_waiting_decode`  | For a decode engine seat                                                                  |

## Request waiting time and retries

**Request waiting time** plots the p95 wait from `narwhal_queue_wait_seconds`, split by its `stage` label. **admission wait p95** is the wait for an admission seat. **prefill seat wait p95** and **decode seat wait p95** are the waits for an engine seat. **seat time p95** is how long a request holds an admission seat. [Queue waits](../configuration/02-Serving-and-Role-Control.md#queue-waits) defines the bounds and outcomes.

**Retries and early exits** plots these rates:

| Series                | Per second                                                                                     |
| --------------------- | ---------------------------------------------------------------------------------------------- |
| retry attempts        | Additional prefill attempts after an original attempt failed                                   |
| retries denied        | Retries the shared retry quota denied, each ending a request the retry policy would retry      |
| completed after retry | Requests completed by an attempt after the first                                               |
| ended before sizing   | Requests that ended before [input sizing](../http-api/03-Backend-and-Failures.md#input-sizing) |

**Retry credits** plots `narwhal_retry_credits`, the credits available for new retries. The [retry settings](../configuration/02-Serving-and-Role-Control.md#waiting-engine-seats-and-retries) define the pool's size, spending and replenishment.

## Deployment

The **Deployment** row reads the status of the last `narwhal deploy run`. On Kubernetes it reads the status of the fleet controller's last pass. Each router exports that status from the [deployment status](../telemetry/06-Deployment-Runs.md#deployment-status) the run gives it:

| Panel | Shows |
| --- | --- |
| **Stages not passed** | Stage instances of the last run that did not pass, red from 1. A fleet stuck on a failed stage keeps this red until a run passes. N/A while no router exports a status |
| **Stage table** | Each of those stage instances with its state: `failed`, `timeout`, `cancelled`, `interrupted`, `invalidated` or `running` |
| **Deployment age** | Time since the last run that passed every stage. Time since preflight last qualified the fleet. Time since the profiling of the engines and the calibration of the first-token deadline. Profiles and a calibration that a run [reused from an earlier run](../Deploy.md#reusing-profiles-and-calibration) keep the time of the run that measured them |
| **Fabric edges** | Each directed edge's bandwidth from fabric qualification, against the bandwidth its sources' KV handoffs need |
| **Engine attestation** | Each engine's attested binding digest. A new digest means the engine attested again |
| **Supervisor restarts** | How often Docker restarted each router and attestation sidecar, and on Kubernetes the kubelet restart count of each engine pod container |
| **Reused evidence** | Each stage instance whose evidence the run copied from an earlier run instead of measuring it again, with that run's ID |

Each panel reads the router whose status has the newest `narwhal_deployment_updated_timestamp_seconds`. A router that missed the last upload and still exports the previous run does not show. Both routers of a pair normally export the same status. Each panel takes the maximum over them and counts each series once.

The row stays empty for routers that `narwhal deploy` did not start, because they have no status to export.

On Kubernetes the controller hands the status to the routers through a ConfigMap and serves no metrics itself. While no router runs, the row shows N/A. This happens when a new fleet's first pass fails before `router-start`. Read that failure from the fleet's [stage conditions](../deploy/Kubernetes.md#reading-the-status) or `narwhal deploy status --target kubernetes`.

## Router event loop

**Router event loop** plots two series for the selected router:

| Series | Shows                                                                                                                        |
| ------ | ---------------------------------------------------------------------------------------------------------------------------- |
| busy   | Share of wall time the event-loop thread spends on CPU, from `rate(narwhal_event_loop_busy_seconds_total)`, on the left axis |
| lag    | `narwhal_event_loop_lag_seconds`, the delay beyond the latest scheduled monitoring deadline, on the right axis               |

## Engine states

The **State** column shows the most serious state that applies to an engine. The states run from least to most serious:

| State       | Meaning                                                                                                            | Service        |
| ----------- | ------------------------------------------------------------------------------------------------------------------ | -------------- |
| Serving     | Normal operation                                                                                                   | In service     |
| Switching   | The engine finishes requests from its previous role after a flip                                                   | In service     |
| Backlogged  | The engine reports waiting requests in `vllm:num_requests_waiting`, `sglang:num_queue_reqs` or `trtllm_num_requests_waiting`                      | In service     |
| Probing     | The engine serves requests from a client other than a router or a Narwhal tool that reports it                     | In service     |
| Calibrating | `narwhal-check --calibrate-first-token` reports the engine in its tool metrics                                     | In service     |
| Profiling   | `narwhal-profile` reports the engine in its tool metrics                                                           | In service     |
| Preflight   | `narwhal-check` preflight reports the engine in its tool metrics                                                   | In service     |
| Probation   | Placement ranks the engine lower after latency drift                                                               | In service     |
| Verifying   | A breaker health or inference probe is in flight                                                                   | In service     |
| Quarantined | A failure quarantine or inference-probe hold keeps the engine out of placement                                     | Out of service |
| Draining    | An operator drain holds the engine out of placement                                                                | Out of service |
| Leaving     | A removal drains the engine before it leaves the membership                                                        | Out of service |
| Ejected     | The breaker removed the engine from placement                                                                      | Out of service |
| Validating  | Readmission probes run against the engine                                                                          | Out of service |
| Blocked     | The engine waits for an operator, for example after a failed readmission check or during a whole-wave restart hold | Out of service |
| Unreachable | The engine's metrics endpoint fails to answer Prometheus                                                           | Out of service |
| Restarting  | The engine is unreachable while a drain holds it                                                                   | Out of service |

Probing marks work from another client, such as a direct request or a Narwhal tool that Prometheus does not [scrape](01-Start-and-Verify.md#scraping-narwhal-tools). It appears 8 to 14 seconds after the work starts. When the engine worked in the previous 23 seconds, it appears at the next scrape. It clears 5 to 10 seconds after the work ends.

On SGLang 0.5.21, a prefill engine's work ends with its last KV transfer. A request that starts and ends between two of the engine's 5-second scrapes shows only when the engine also worked 8 to 23 seconds earlier.

Probing stays off in these cases:

- during an engine's first 23 seconds of scrapes
- for 32 to 37 seconds after a router's last request to the engine
- for 37 seconds after a router last held work on the engine or a scraped tool last reported it
- on every engine, from a router's first scrape after the router starts or stops until 32 to 37 seconds after the change. That scrape comes 0 to 5 seconds after the change

An engine that a scraped tool reports reads Calibrating, Profiling or Preflight. It returns to Serving 0 to 5 seconds after the tool exits.

[Alerts, troubleshooting and captures](03-Telemetry-and-Recovery.md)
