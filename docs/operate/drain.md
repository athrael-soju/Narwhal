---
description: Take an engine out of placement with narwhal fleet drain, wait for its requests to finish and return it with narwhal fleet readmit.
---

# Draining and readmitting engines

`narwhal fleet drain` takes one engine out of placement. New requests go elsewhere. Requests already on the engine finish there. The engine stays out of placement until `narwhal fleet readmit` returns it.

For every option, see [`narwhal fleet`](../reference/cli/fleet.md). For the lifecycle states and the readmission checks, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md). To restart the engine while it is drained, see [Restarting engines](restart-engines.md).

## Prerequisites

- The fleet runs with `recovery.engine_restart_policy` set to `individual`, which is the default. A router with the `whole_wave` policy refuses the drain of one engine. See [Restarting engines](restart-engines.md#restart-every-engine-as-one-wave).
- The fleet has an engine contract. `narwhal deploy` writes one. A router without a complete `engine_contract` refuses a drain.
- Run the commands from the directory that holds the fleet file, or add `--fleet FILE`. On Kubernetes, add `--target kubernetes`.
- Take the engine IDs from `narwhal fleet status`. See [Checking fleet state](state.md).

## Drain an engine

The router holds one engine out of service at a time. It refuses a drain while another engine is draining, drained, past its deadline, validating or blocked, and it refuses to drain the last engine that is eligible for placement. Drain one engine and readmit it before you drain the next.

This command drains the engine `n1` and waits until it is drained:

```bash
narwhal fleet drain n1 --wait
```

New requests go elsewhere. Requests already on the engine finish there. The engine passes through these states:

| State | Meaning | Readmission |
| --- | --- | --- |
| `draining` | The router places no new request on the engine, and the engine still holds requests. | Refused. Wait for `drained`. |
| `drained` | The last request finished. The engine stays out of placement. | Needed to return the engine. |
| `blocked` | The router could not read the process identity of the engine from its attestation sidecar. The drain request returns HTTP 503. | Needed, once the sidecar answers. |

`drain` prints one line for each engine, in the form `drain <engine> at <router>: <outcome>`, with the reason when the router refused the request.

`drain` accepts several engine IDs and sends one request for each, in order. The router accepts the first request and refuses the second while the first engine is out of service. `drain` then stops, prints `not_sent` for the engines after the second, and exits with status 1.

### Set the deadline

The router allows each engine 300 seconds to drain. `--deadline SECONDS` sets another limit, up to 86400 seconds:

```bash
narwhal fleet drain n1 --deadline 900 --wait
```

When the deadline passes while requests remain, the state is `deadline_exceeded`, and the `error` of the engine in the lifecycle document names how many requests remain. The router keeps the engine out of placement, and the state changes to `drained` once the last request ends.

### Wait for the drain

Without `--wait`, `drain` returns as soon as the router accepts the request. With `--wait`, it reads the lifecycle state every second until each engine is `drained` or `deadline_exceeded`. `--timeout SECONDS` limits the wait, and the default is 600 seconds.

| Result of the wait | Exit status |
| --- | :---: |
| The engine is `drained` | 0 |
| The engine is `deadline_exceeded` | 3 |
| The engine is in another state when the wait ends | 4 |

`--timeout` also limits each request to the router. `--wait` applies on SSH hosts. On Kubernetes, the fleet controller runs the drain request, so follow the drain with `narwhal fleet status --target kubernetes`.

## Readmit the engine

`readmit` asks the router to check the engine and return it to placement. The router accepts the request for an engine that is `drained` or `blocked`.

```bash
narwhal fleet readmit n1
```

The router moves the engine to `validating` and runs its readmission checks: the health of the engine, its attestation against the engine contract, its profile generation, its model, its process identity, a one-token completion and a KV handoff with a peer engine in each direction that the engine serves. When every check passes, the engine is `active` and takes new requests.

An engine drained with `narwhal fleet drain` passes the process identity check with the process that it ran before the drain or with a new one.

When a check fails, the router leaves the engine `blocked`, and `readmit` prints the failed checks and exits with status 1. Repair the cause and run `readmit` again. For the causes, see [Engines](../troubleshooting/engines.md).

## Check the result

`narwhal fleet status` shows the engine as `active` and `in placement`, and no longer lists it under `Differs from the fleet file:`.

```bash
narwhal fleet status
```

With a run directory, `drain` and `readmit` append each action to `fleet/actions.jsonl` in that directory. For its fields, see [Command results and contract versions](../reference/files/command-results.md).
