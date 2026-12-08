---
description: Join an engine to a running router, remove one after it drains, and return the membership to the fleet file with narwhal fleet reset.
type: guide
---

# Adding and removing engines

Adding or removing an engine modifies the running fleet without changing its configuration file. The router keeps serving during the change, and `narwhal fleet status` reports the engine as `not in fleet file` or `not a member` until the fleet file and the membership agree again.

`narwhal fleet reset` adds missing configured engines and readmits engines in the `drained` or `blocked` state. It does not remove engines absent from the fleet file. Update the fleet file and rerun the deployment to persist membership changes.

For the request and response fields, see [Control routes](../reference/http-api/control.md). For the checks behind a join and a leave, see [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Prerequisites

- The fleet runs with `recovery.engine_restart_policy` set to `individual` and has a complete engine contract. A router with the `whole_wave` policy refuses every join and leave.
- No engine is draining, drained, past its drain deadline, validating or blocked. The router refuses a join while any engine is out of service, and a leave while another engine is out of service.
- The workstation has `curl`, and `NARWHAL_ROUTER_TOKEN` is set to the fleet's control token.
- The router that holds the lease is reachable. On SSH hosts, forward its port as [Collecting diagnostics](diagnostics.md#forward-a-router-port) shows. On Kubernetes, send the request from inside the router pod that holds the lease, as [Read the state of a router](state.md#read-the-state-of-a-router) shows. The examples use `http://127.0.0.1:18000`.

## Add an engine

### Prepare the engine

Before the request, the new engine must meet these conditions:

- The engine and its attestation sidecar must be running, and the attestation must match the fleet's engine contract. The entry sets the sidecar in `attestation_url`.
- The router's profiles file has a profile for the engine. See [Profiling engines](../measure/profiling.md).
- The engine has its own `iid` and its own URL. The `iid` can contain only letters, digits, `.`, `_` and `-`.
- The engine belongs to no shared-device group.
- In a fleet whose engines keep fixed roles, the entry sets `pin`.

### Send the join request

The request body is one engine entry, as in the `engines` list of the [Router fleet file](../reference/configuration/router-fleet-file.md). The body cannot reference environment variables.

This request joins the engine `n5` as a decode engine:

```bash
curl -s -X POST http://127.0.0.1:18000/narwhal/engines \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"iid": "n5", "url": "http://<engine host>:<port>", "attestation_url": "http://<engine host>:<attestation port>/v1/attestation", "role": "decode"}'
```

The router reads the profiles file again and checks the attestation, the profiles and the first-token calibration of the new engine set. It then runs the readmission checks on the engine, with KV handoffs between the engine and a member engine. When every check passes, the router adds the engine and returns HTTP 200 with the new membership. `join.joined` is `true`, and `generation` is the generation of the new membership.

If the join fails, the router returns HTTP 409 and leaves the existing membership unchanged. `error` contains the reason and `join.failures` the failed checks. An entry that the router cannot parse returns HTTP 422.

The fleet file does not name the joined engine. `narwhal fleet status` lists it as `not in fleet file`, and `narwhal fleet reset` leaves it in the membership. The router includes membership in its state handoff, allowing the standby to restore it during takeover. A router that restarts with `recovery.resume` restores the membership from the handoff and keeps the engine. A router that starts from the fleet file uses only the engines in the file. To keep the engine, add it to the fleet file and [run the deployment again](../deploy/rerun.md).

## Remove an engine

The router drains the engine before removing it from the fleet. Removal occurs after its outstanding requests have completed. `deadline_s` sets the drain deadline, and the default is 300 seconds. An engine that is already drained, past its deadline or blocked can leave when it is the only engine out of service.

This request removes the engine `n5`:

```bash
curl -s -X DELETE "http://127.0.0.1:18000/narwhal/engines/n5?deadline_s=300" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN"
```

The router returns one of these statuses:

| Status | Meaning |
| :---: | --- |
| 200 | The engine held no request and has left the membership. |
| 202 | The engine is draining. `leaving` lists it until it leaves. |
| 404 | The membership has no engine of this name. |
| 409 | The router refused the leave, with the reason in `error`. |
| 503 | The router could not read the process identity of the engine, or does not control the fleet. `error` gives the cause. |

The router refuses to remove the last engine that is eligible for placement, an engine in a shared-device group, and an engine whose removal leaves fewer engines than `min_prefill + min_decode`.

### Check the membership

Read the membership until `engines` omits the engine. The route needs the control token:

```bash
curl -s http://127.0.0.1:18000/narwhal/engines \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN"
```

Stop the engine process and its sidecar after the engine has left.

When the engine is still in the fleet file, `narwhal fleet status` lists it as `not a member`, and `narwhal fleet reset` joins it again.

To remove the engine permanently, remove it from the fleet file and [run the deployment again](../deploy/rerun.md). On SSH hosts, the run stops every engine and starts the remaining engines again, so the fleet is unavailable during this time. If the host of the removed engine is also not in the fleet file, the run prints the command that stops the engine.

## Return the fleet to its fleet file

`reset` compares the membership with the fleet file that the routers loaded, and makes these changes:

- It readmits each engine that is `drained` or `blocked`.
- It joins each engine that is in the fleet file and missing from the membership.
- It keeps each member that the fleet file does not name.

```bash
narwhal fleet reset
```

`reset` needs the run directory of `narwhal deploy run`. It locates the default run directory of the fleet file automatically, and `--run RUN` sets another. On Kubernetes, add `--target kubernetes`.

`reset` prints one line for each change and one line for each engine that still differs from the fleet file. It exits with status 3 while an engine still differs. An engine that is `draining` is readmittable once it is drained, so run `reset` again then. The router's own recovery readmits an engine that is ejected.

To remove an engine permanently, or to keep a joined engine, change the fleet file and run the deployment again. See [Rerunning a deployment](../deploy/rerun.md).
