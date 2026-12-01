---
description: Subcommands, options, action log and exit codes of narwhal fleet on SSH hosts and Kubernetes.
---

# `narwhal fleet`

`narwhal fleet` reads and changes a deployed fleet at the router that holds the lease. `status` compares the fleet with the fleet file that its routers loaded. `drain` takes engines out of placement and `readmit` returns them. `reset` returns the fleet to the fleet file:

```bash
narwhal fleet status
narwhal fleet drain n2 --wait
narwhal fleet readmit n2
narwhal fleet reset
```

`drain` and `readmit` take engine IDs as the routers know them, and `status` lists them: `n1`, `n2` and so on. They correspond to the fleet file's roles `engine-1`, `engine-2`, which also name the engine pods on Kubernetes. A router refuses a name the fleet does not hold, and the refusal lists the IDs it does hold.

Each subcommand reads state from either router of a pair, finds the lease holder, and sends an action to that router only. A standby answers fleet reads with `503`. So does a router that lost the lease between the read and the action. `narwhal fleet` never retries an action at the other router. It reports the refusal, and you run the command again.

## On SSH hosts

The workstation calls the routers itself. `--fleet` is the same [NarwhalFleet](../deploy/NarwhalFleet.md) file that `narwhal deploy` reads. It names the routers in `spec.ssh.router.url` and `spec.ssh.standby.url`, and its secrets file holds `routerToken`, the control token that every action carries. `status` needs no token.

The command reaches each of those routers through an SSH forward to the router's own host. It opens the forward for the command and closes it after. The forward goes the way `narwhal deploy` reaches the hosts, with `spec.ssh.knownHosts`, `spec.ssh.jump` and each host's login. The workstation needs no route to a router's address and no tunnel. The SSH log is in `live/fleet/` in the run directory, or in `runs/access-<id>/` without one. When SSH cannot open a forward, the command exits 4 and names the cause and that log, such as `cannot reach the router on host-a over SSH: ssh: connect to host 192.0.2.10 port 22: Connection refused; ssh exited 255; inspect .narwhal/runs/first-fleet/live/fleet/host-a.log`.

`--run` is the run directory of `narwhal deploy run`. `status` compares the routers' membership with the engines of the fleet file that the `fleet-limits` stage wrote and the routers loaded. `reset` returns the fleet to that file, so `reset` needs `--run`. An action takes the run's lock, so it never interleaves with a `narwhal deploy run` of the same run.

`--router URL` calls a router directly at that URL, in place of the routers that the fleet file names over SSH. Give it once for each router of a pair. Use it for a router you started yourself, for which you give only `--router`, and for the local end of a tunnel you already hold. Without a fleet file, actions read the token from `NARWHAL_ROUTER_TOKEN`:

```bash
narwhal fleet status --router http://127.0.0.1:18000 --router http://127.0.0.1:18001
NARWHAL_ROUTER_TOKEN=... narwhal fleet drain n2 --router http://127.0.0.1:18000
```

## On a Kubernetes cluster

With `--target kubernetes`, the workstation never reaches a router. It sets the fleet's `narwhal-inference.com/fleet-request` annotation to a nonce, the verb, the engines and the drain deadline. It then waits for the controller's answer under that nonce in `status.fleetRequests`.

The controller runs the request in a router-check Job. The Job carries the control token from `spec.controlTokenSecret`. For `status` and `reset`, the controller compares with the fleet file that its own `fleet-limits` stage wrote.

The workstation writes only the annotation. A fleet that Helm, Argo CD or Flux owns therefore takes requests too, with the same fleet-editor Role that `narwhal deploy` uses.

```bash
narwhal fleet status --target kubernetes --namespace <namespace>
narwhal fleet drain n2 --target kubernetes
```

Name the fleet with `--fleet` (its `metadata.namespace` gives the namespace), with `--namespace`, or with a `--run` directory that `narwhal deploy run --target kubernetes` made. The controller takes one request per fleet every 5 seconds and runs one at a time. A request that arrives while another runs gets the answer `a fleet request is running; retry`. The workstation then asks again under a new nonce until `--timeout`. It also asks again 30 seconds after another request replaces the annotation before the controller takes this one. A controller that restarts while a request runs answers it with an error once it is back, since the router may or may not have acted on it. Check with `narwhal fleet status` before you repeat a drain, readmit or reset. `status.fleetRequests` keeps the last four answers. An error that points at the action log replaces a result larger than 32 KiB.

`--wait` follows a drain on SSH hosts only. On a cluster, run `narwhal fleet status --target kubernetes` until the engine reads `drained`.

## What each subcommand does

| Subcommand | Operation |
| --- | --- |
| `status` | Prints each router's readiness and the router that holds the lease, with its epoch. Prints each member with its role, its lifecycle state and whether it accepts new requests. It also prints each engine that differs from the fleet file. An engine differs when it is not a member, is not `active`, is ejected or is quarantined. It also differs when it is a member that the file does not name. A quarantined engine is `active` but out of placement. It stays out until the router's inference probe ejects it or its quarantine lapses. A `blocked` engine carries `relaunch: true` when its peers' KV transfers to its process fail, as after a long freeze. The text report then names the relaunch. Stop the engine's container and run `narwhal deploy run --run <run>`, or on Kubernetes delete its engine pod. `status` reports the fleet as degraded in three cases. An engine differs. The lease holder is not ready. No other router of the pair stands by to take over. A router stands by when its `/ready` answers 503 with the reason `shadowing`. A router does not stand by when it lost its lease, is blocked (such as with `no fresh handoff`), or does not answer. |
| `drain` | Sends one lifecycle drain per engine, in order. It stops at the first drain that the router refuses and reports the engines after it as `not_sent`. Each drain sends `restart: false`, so the engine keeps running out of placement and `readmit` takes the same process back. `--deadline` sets the router's drain deadline. With `--wait`, `drain` follows each engine until it is `drained`, and reports the fleet as degraded once an engine is past its deadline. |
| `readmit` | Sends one readmission per engine, in order, and stops at the first that the router refuses. The router readmits only a `drained` or `blocked` engine, once its [readmission checks](../http-api/07-Handoff-and-Lifecycle.md#post-narwhallifecyclereadmit) pass. The checks test the attestation of the process that runs now. An engine restarted during the drain comes back the same way as one that kept running. |
| `reset` | Readmits each `drained` or `blocked` engine. It joins each engine that the fleet file names and that is not a member, with its endpoint as the file gives it. On SSH hosts, a `${VAR}` endpoint resolves as the run resolved it. The sources, in order, are the variables that the run's `discover` stage derived (such as `NARWHAL_NODE_<n>_URL`), the `--fleet` file's variables, and the shell's variables. `reset` refuses an endpoint that does not resolve and never sends it. It leaves a member that the file does not name. It reports an engine that is draining, past its deadline, validating or ejected as degraded, because the router owns those states. |

Every action reports each change with its `engine`, `action`, `outcome`, the `router` that answered, the router's `error` and the engine's state `after` it.

## The action log

Each `drain`, `readmit` and `reset` with `--run` appends its result document as one JSON line to `<run>/fleet/actions.jsonl`. `narwhal fleet` creates `fleet/` at mode 0700 and the file at mode 0600. It refuses a file that is not a regular file you own, or that other users can read. `status` writes nothing. On Kubernetes, the controller also appends each action to the same file in the fleet's run directory on the state volume.

## Output and exit codes

In text mode, stdout carries the report, and a failure writes one stderr line, `narwhal: fleet <subcommand>: <cause>`. With `--format json`, every subcommand prints a [versioned command result](../Command-Results.md) whose `data` is the result document.

| Outcome | Status | Exit code | Error code |
| --- | --- | :--: | --- |
| Every change took effect, or `status` found nothing to report | `success` | `0` | |
| A router refused an action. Examples: a drain of an engine it does not hold, a readmission whose checks failed, or a router that lost the lease before the action. | `failed_gate` | `1` | `router_refused` |
| Invalid arguments, a fleet file that `narwhal deploy` would refuse, a run directory of another target, or a missing control token. | `invalid_input` | `2` | `invalid_input` |
| An engine differs from the fleet file, such as one drained, blocked, ejected or quarantined. Also: a drain passed its deadline, the lease holder is not ready, or no other router stands by. | `degraded` | `3` | `fleet_differs` |
| No router controls the fleet, or a router did not answer. Also: SSH could not open the forward to a router's host, another runner holds the run, or the controller did not answer within `--timeout`. | `error` | `4` | `no_controller`, `operation_failed` or `follow_timeout` |

## Options

Every subcommand takes `--format`, `--target`, `--fleet`, `--run`, `--router`, `--namespace` and `--timeout`. `drain` adds `--deadline` and `--wait`. When none of `--fleet`, `--router`, `--namespace` and `--run` is given, a subcommand reads `narwhal-fleet.yaml` where it exists. It also reads the run directory that `narwhal deploy` keeps for that fleet under `.narwhal/runs/`, where that exists.

| Option | Default | Description | Valid values |
| --- | --- | --- | --- |
| `--format` | `text` | Output format, either `text` or `json` for [versioned command results](../Command-Results.md). | |
| `--target` | `ssh` | Where the fleet runs: on SSH hosts, whose routers the command calls over SSH, or on a Kubernetes cluster, whose controller runs the request. | `ssh` or `kubernetes` |
| `--fleet` | None | The NarwhalFleet file. On SSH hosts it names the routers, and its secrets file holds the control token. On Kubernetes its `metadata.namespace` names the fleet. On SSH hosts, required unless you give `--router`. | A file `narwhal deploy` accepts |
| `--run` | None | The run directory of `narwhal deploy run`. It holds the fleet file that the routers loaded, which `status` compares and `reset` returns to. The action log goes there. On SSH hosts it needs `--fleet`, and `reset` needs it. | A run directory you own, mode 0700 |
| `--router` | The fleet file's routers, each through an SSH forward to its host | On SSH hosts, a router URL to call directly, in place of the routers that the fleet file names. Use it for a router you started yourself, or a tunnel's local end. Repeatable, once for each router of a pair. | `http://HOST:PORT` or `https://HOST:PORT` |
| `--namespace` | The one the run directory follows | On Kubernetes without `--fleet`, the namespace whose fleet to act on. | A DNS label |
| `--deadline` | The router's `300` | Seconds the router lets each engine drain before it reads `deadline_exceeded`. | A positive number up to `86400` |
| `--wait` | Off | On SSH hosts, follow each drained engine until it reads `drained` or passes its deadline. | |
| `--timeout` | `600` | Seconds each router request, the `--wait` follow, or the controller's answer may take. | A positive number |
