---
description: Drain, readmit and reset engines of a deployed fleet with narwhal fleet, and change its serving settings in the fleet file.
---

# Controlling the fleet

`narwhal fleet` changes a running fleet at the router that holds the lease. It drains and readmits engines, reports how the fleet differs from the fleet file its routers loaded, and returns the fleet to that file. Each action is one command with a command result and a line in the run's action log:

```bash
narwhal fleet status --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal fleet drain engine-2 --fleet config/fleet.yaml --run runs/deploy/first-deploy --deadline 120 --wait
narwhal fleet readmit engine-2 --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

On a Kubernetes cluster, add `--target kubernetes` and name the namespace. The controller runs the request, so the workstation needs no route to the routers. [`narwhal fleet`](../cli/Fleet.md) lists the options, the exit codes and the action log.

## Draining an engine for maintenance

1. Run `narwhal fleet status` and check that the other engines of the role can take the load.
2. Drain the engine with `--wait`. The router stops placing new requests on it and waits for its resident requests to finish, up to `--deadline` seconds. A drain past its deadline exits with code `3`, and the engine reads `deadline_exceeded`.
3. Do the maintenance. The drain asks for no restart, so the engine may keep running. An engine whose process restarts needs its replacement profiles, as [Engine restart and process replacement](03-Restart-Engines.md) describes.
4. Readmit it. The router readmits a drained engine only once its readmission checks pass, and they check the attestation of whichever process runs then; a refusal exits with code `1` and names the failed check.

The **Engine drains** and **Engine readmissions** annotations on the Narwhal Orchestrator dashboard mark each drain and readmission, from `narwhal fleet` or from the router itself.

## Returning the fleet to its fleet file

`narwhal fleet reset` readmits every drained or blocked engine and joins every engine the fleet file names that is no longer a member. It leaves a member that the file does not name, and leaves an engine that is draining, past its deadline, validating or ejected to the router, reporting it as degraded. Run `status` first to see what it will change:

```bash
narwhal fleet status --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal fleet reset --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

To add or remove an engine for good, edit the fleet file and run `narwhal deploy run`, as [Joining and removing engines](08-Joining-and-Removing-Engines.md) describes.

## Changing serving settings

Admission, queue, retry and recovery settings live in the fleet file's `spec.controller`, `spec.serving` and `spec.recovery`. Edit them, check the change with `narwhal deploy plan`, and apply it with `narwhal deploy run`, which reruns `fleet-limits`, `preflight`, `router-start` and `trial` and no engine stage. On Kubernetes, the controller acts on the edited spec. [Admission, queue and retry settings](07-Admission-Queue-and-Retry-Settings.md) explains how to choose each value.

## Running load against the fleet

Run load as [ordered benchmark points](../measure/05-Benchmark-Runner.md), which check readiness and wait for an idle router around each point, or with `narwhal deploy run --trial` for the capacity trial.
