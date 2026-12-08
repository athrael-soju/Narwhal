---
description: Read the routers, the lease, the membership, the deployment stages and the router states of a running fleet.
type: guide
---

# Checking fleet state

Use the following commands and HTTP endpoints to inspect deployment status, fleet membership and router readiness:

| Question | View |
| --- | --- |
| Which router holds the lease, and which engines are in placement? | [`narwhal fleet status`](#check-the-routers-and-the-engines) |
| Where did the deployment stop, and are its recorded processes still running? | [`narwhal deploy status`](#check-the-deployment) |
| What does this router report about itself? | [`/health` and `/ready`](#read-the-state-of-a-router) of that router |

For the options of each command, see [`narwhal fleet`](../reference/cli/fleet.md) and [`narwhal deploy`](../reference/cli/deploy.md). For the response fields of the routes, see [Inspection routes](../reference/http-api/inspection.md).

## Prerequisites

- Run the commands from the directory that contains the fleet file, `narwhal-fleet.yaml`. For another file, add `--fleet FILE`.
- On Kubernetes, add `--target kubernetes` to every `narwhal` command on this page.

## Check the routers and the engines

`narwhal fleet status` queries `/ready` on each router and retrieves fleet state, lifecycle records and membership from the current lease holder. This command does not modify fleet state.

```bash
narwhal fleet status
```

`status` prints these lines:

| Line | Content |
| --- | --- |
| `Router <url>:` | Whether the router holds the lease, and `ready` or `not ready (<reason>)` |
| `Lease epoch <n>; membership generation <n>` | The lease epoch and the generation of the engine membership |
| `<engine>: <role>, <state>, in placement` | One line for each member engine, with `out of placement` and the flags `ejected`, `draining`, `quarantined` and `leaving` when they apply |
| `Differs from the fleet file:` | One line for each engine whose membership or state differs from the fleet file that the routers loaded |

When no engine differs, the last line is `Every engine matches the fleet file.`

A router pair with eight engines, with the router addresses replaced:

```text
Router http://192.0.2.10:8000: holds the lease, ready
Router http://192.0.2.11:8000: not ready (shadowing)
Lease epoch 11; membership generation 0
  n1: prefill, active, in placement
  n2: decode, active, in placement
  n3: decode, active, in placement
  n4: decode, active, in placement
  n5: decode, active, in placement
  n6: decode, active, in placement
  n7: decode, active, in placement
  n8: decode, active, in placement
Every engine matches the fleet file.
```

The standby reports `not ready (shadowing)` while it follows the lease holder.

`status` compares the fleet with the fleet file only when it has the run directory of `narwhal deploy run`. By default, the command locates the run directory associated with the configured fleet file. For another directory, add `--run RUN`.

An engine differs from the fleet file in one of these ways:

| Difference | Meaning |
| --- | --- |
| `not a member` | The engine is configured in the fleet file but is not a member of the running fleet. |
| `not in fleet file` | The engine is a member of the running fleet but is not configured in the fleet file. |
| `draining`, `drained`, `deadline exceeded`, `validating`, `blocked` | The lifecycle state of an engine that is out of service. See [Draining and readmitting engines](drain.md). |
| `ejected` | The router removed the engine from placement after a failed check. |
| `quarantined` | The router keeps the engine out of placement after a failed request. |

For why a router ejects or quarantines an engine, see [Engine health](../concepts/engine-health.md).

The exit status of `status` reports the result:

| Exit status | Meaning |
| :---: | --- |
| 0 | Every engine matches the fleet file, the lease holder is ready and the other router of a pair shadows it. |
| 3 | An engine differs from the fleet file, the lease holder is not ready, or no standby router is available to take over. |
| 4 | No router controls the fleet, no router responded, or the SSH forward to a router failed. |

To return every engine to the fleet file, see [Adding and removing engines](membership.md#return-the-fleet-to-its-fleet-file).

### Reach a router directly

On SSH hosts, `narwhal fleet` reaches each router through an SSH forward to its host. For a manually started fleet, or through a tunnel that is already open, name each router with `--router`:

```bash
narwhal fleet status --router http://127.0.0.1:18000
```

Repeat `--router` for each router of a pair. Without a fleet file, every action reads the control token from `NARWHAL_ROUTER_TOKEN`.

### Watch the fleet

`narwhal fleet watch` redraws each engine's role and requests in flight for a fleet on SSH hosts. See [Reading the live view](../observe/live-view.md). For a Kubernetes fleet, see [Reading the dashboard](../observe/dashboard.md).

## Check the deployment

`narwhal deploy status` reports recorded deployment stages and verifies their associated runtime resources, such as the processes that the run started and the images on each host.

```bash
narwhal deploy status
```

On SSH hosts, `status` prints one line for each stage with its state, its attempt and its evidence directory. A failed stage also shows its failure and a recovery link. One line for each live check follows. An excerpt from a fleet of eight engines whose `profile` evidence came from an earlier run through `--reuse-from`:

```text
profile: passed, reused from run 89a2ae60ed67489f927d8b5024b8c431 (<earlier run directory>), attempt 6, <run directory>/stages/profile/attempt-6
calibrate: passed, attempt 3, <run directory>/stages/calibrate/attempt-3
router-start[node-1]: passed, attempt 7, <run directory>/stages/router-start/node-1/attempt-7
monitoring: passed, attempt 3, <run directory>/stages/monitoring/attempt-3
launch[engine-1]: holds
engine_identity[engine-1]: holds
router_identity[node-1]: holds
load_balancer_identity: holds
monitoring_identity: holds
```


| Live check state | Meaning |
| --- | --- |
| `holds` | The recorded fact is still current. |
| `restarted and checked` | The process restarted and passed its check. `status` records the new process in the run record. |
| `restarted, not checked` | The process restarted. Another command has locked the run directory, so `status` did not check or record it. Run `status` again when that command ends. |
| `changed` | The recorded fact is not current. |
| `gone` | The recorded process or fact does not exist. |
| `unreadable` | `status` could not read the fact from the host. |
| `not observed` | `status` could not observe this fact, for example while another command has locked the run directory. |
| `not recorded` | An earlier Narwhal release deployed the fleet and did not record this fact. The next `narwhal deploy run` records it. |

`status` also prints the SLO targets of the fleet, and each container on a host that the run never recorded. The next `narwhal deploy run` or `narwhal deploy down` removes such a container.

On SSH hosts, `status` exits with 1 when a stage failed or timed out, and with 3 when a live check is in a state other than `holds`, `restarted and checked` and `not recorded`. `narwhal deploy run` starts again whatever is gone or changed. See [Rerunning a deployment](../deploy/rerun.md).

On Kubernetes, `status` first prints one line with the conditions of the NarwhalFleet, its current stage, its engine count and whether it serves. A stalled fleet shows a `Stalled:` line with the reason and the message. `status` also copies the run record and the finished attempts from the cluster into the run directory. For the conditions, see [NarwhalFleet status](../reference/configuration/status.md).

## Read the state of a router

Each router reports its own state on `/health` and `/ready`. On SSH hosts, call the routes from the router host, or forward the router port to the workstation as [Collecting diagnostics](diagnostics.md#forward-a-router-port) shows. On Kubernetes, the router listens on its pod address, so call the routes from inside the pod. This command prints the status and the body of `/ready`:

```bash
kubectl exec --namespace <namespace> router-0 -c router -- python3 -c \
  'import os, httpx; r = httpx.get("http://" + os.environ["NARWHAL_POD_IP"] + ":8000/ready"); print(r.status_code, r.text)'
```

For an IPv6 pod address, put the address in brackets.

### `/health`

`/health` reports the router state in `status`. The earliest matching row sets the value:

| `status` | Meaning |
| --- | --- |
| `ok` | The router controls the fleet and has a verified engine to serve with. |
| `fenced` | The router lost its lease, or a problem blocks its takeover. |
| `maintenance` | A whole-wave drain, recovery or restart prevents request placement. |
| `standby` | The router is the standby. |
| `degraded` | The router controls the fleet and cannot serve. |

`/health` returns HTTP 503 after the router failed to renew its lease or an engine sidecar refused its role change for a stale lease epoch, and HTTP 200 otherwise.

### `/ready`

A load balancer sends traffic to a router while `/ready` returns HTTP 200. Any other router returns HTTP 503 with `status: not_ready` and the cause in `reason`. The earliest matching row sets the reason:

| `reason` | Meaning |
| --- | --- |
| `lease renewal failed`, `no fresh handoff`, `lease unavailable: ...` and other takeover problems | The router is fenced, or the standby cannot take over. See [Recovering a router](routers.md). |
| `shutting down` | The router is stopping. |
| `whole-wave drain <id>`, `whole-wave recovery <id>`, `whole-wave restart required: ...` | A whole-wave operation prevents request placement. See [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave). |
| A monitoring reason | The monitoring loop of the router is degraded. |
| `shadowing` | The router is the standby and follows the lease holder. |
| `lease expired` | The router does not have a valid lease. |
| `engine identity validation pending` | The router has not yet verified the process of each engine. |
| `no available engines` | No engine is eligible for placement. |

`control_ready` is true while the router controls the fleet and its monitoring loop is healthy, also when no engine is available. `epoch` and `holder` name the lease that the router last held.

While a router is not ready, it returns HTTP 503 for completion requests. For the error codes, see [Completion routes](../reference/http-api/completions.md).

## Call a control route on Kubernetes

The control routes need the control token, which the router pod has in a file. This command reads the lifecycle document from the router that holds the lease:

```bash
kubectl exec --namespace <namespace> <router pod> -c router -- python3 -c '
import os, sys, httpx
token = open("/narwhal-credentials/NARWHAL_ROUTER_TOKEN").read().strip()
response = httpx.request(
    sys.argv[1],
    "http://" + os.environ["NARWHAL_POD_IP"] + ":8000" + sys.argv[2],
    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    content=sys.argv[3] if len(sys.argv) > 3 else None,
    timeout=600,
)
print(response.status_code, response.text)
' GET /narwhal/lifecycle
```

For another request, replace the method and the route. Add a JSON body as the last argument.
