---
description: Reconcile passes, gate Jobs, controller fencing, fleet requests, exports and the state volume of the Kubernetes controller.
type: concept
---

# Kubernetes controller

When a NarwhalFleet changes, the controller runs a reconcile pass on it, runs the checks of each stage that is due as gate Jobs and records the progress and the outcome in the `status` of the fleet. For the steps of a deployment, see [Deploying to Kubernetes](../deploy/kubernetes.md). For the status the controller writes, see [NarwhalFleet status](../reference/configuration/status.md).

The controller is one pod that the chart installs with `replicas: 1` and the `Recreate` strategy. It reconciles the NarwhalFleet of its own namespace by running the Kubernetes [stage graph](deployment-stages.md), the same mechanism that `narwhal deploy run` uses on the other targets. It keeps the run directory of the fleet on the state volume and reports through the `status` of the fleet.

## One update through the controller

An edit of `spec` on a deployed fleet passes through these steps:

1. **Event.** The edit changes `metadata.generation`. The informer sees the change and queues the fleet for a reconcile pass.
2. **Pass.** The worker checks `spec.stopped`, runs the deploy checks, prunes old run directories, creates the generated Secrets and starts the stage graph. See [Reconcile passes](#reconcile-passes).
3. **Stages.** The stage graph compares the edited inputs with the run record on the state volume. A stage whose facts are unchanged keeps its result. A stage whose facts the edit changed runs again.
4. **Gate Job.** A stage that runs creates a Job for each of its checks. The controller stores the Job's inputs in a ConfigMap, the Job runs the check and prints the returned files to its log, and the controller verifies the files against the manifest in the log. See [Gate Jobs](#gate-jobs).
5. **Status.** The controller writes the progress to `status` each time a stage announces work: `status.stage`, the counts in `status.stages` and the condition of the stage. After the pass it writes the outcome to the `Ready`, `Reconciling` and `Stalled` conditions, with `observedGeneration` set to the generation that the pass started from. A pass that ends in a retry before it runs the stages keeps the earlier `observedGeneration`.

When every stage up to `spec.until` passed, the pass ends, and the controller does nothing more until the next event. [Controller fencing](#controller-fencing) covers a controller that loses its Lease during these steps.

## Reconcile passes

An informer watches the NarwhalFleet objects of the namespace and queues a fleet for a pass on each of these events:

- The fleet is created or deleted.
- `metadata.generation` changes, which every edit of `spec` causes.
- The `requested-at` annotation changes. `narwhal deploy run --target kubernetes` sets it to request a pass with no edit of `spec`.
- 60 seconds pass since the last resync. This pass picks up changes outside the fleet, such as an engine node that is not Ready.

One worker runs one pass at a time. A pass makes these decisions in order:

1. When `spec.stopped` is true, the pass deletes the workloads of the fleet and reports the fleet as stopped. The volumes stay.
2. The pass checks whether the fleet may be deployed. A failed check stalls the fleet, and the pass creates nothing.
3. The pass prunes the run directories of earlier fleets down to `spec.retainRuns`.
4. The pass creates the Secrets that the fleet asks the controller to generate.
5. The pass runs the stage graph up to `spec.until`.

The deploy checks of step 2 refuse a fleet in these cases:

- The fleet is not named `fleet`, the only name a namespace allows.
- The installed custom resource definition (CRD) does not have this controller's schema.
- The admission policy of the chart or its binding is missing, or the binding does not deny.
- An input of the fleet is invalid, or `spec.engines.resources.runtimeClassName` is a RuntimeClass the chart values do not allow.
- `spec.routers` changes the storage of the existing router StatefulSet.

A pass ends in one of these outcomes:

- **Passed**: Every stage up to `spec.until` passed. The pass does nothing more until the next event.
- **Stalled**: A deploy check refused the fleet, a Secret that the controller generates exists and the fleet does not own it or cannot use it, the admission policy of the generated Secrets is missing, the stages refused a key or an input, or a stage failed or timed out.
- **Retrying**: The pass was interrupted or raised an error. The controller queues the fleet again with a rate limit.
- **Stopped**: `spec.stopped` is true, and the pass deleted the workloads.
- **Interrupted by an edit**: An edit of the fleet stopped the pass. The fleet stays not ready, and the controller runs a new pass for the new generation.

A stage that failed or timed out and a refused key wait for an edit. The controller records a failed stage in `controller-stall.json` in the run directory and repeats either stall without running a stage until `metadata.generation` or the `requested-at` annotation changes. Every other stall is checked again on the next pass, so it clears within 60 seconds once its cause is fixed.

The controller writes the outcome to the conditions of the fleet after the pass, and it writes the progress each time a stage announces work. For the conditions and their reasons, see [NarwhalFleet status](../reference/configuration/status.md). For the causes of a stall, see [Kubernetes fleets](../troubleshooting/kubernetes.md).

### An edit during a pass

When the fleet is edited while a pass runs, the controller compares the input digests of the edited fleet with those of the running pass. It cancels the stages that the changed inputs rerun, lets the instances that already run in any other stage finish, and stops the pass before the next stage instance. When the edit changes no stage, or the controller refuses the edited inputs, the pass also stops at the next stage instance. When the edit sets `spec.stopped` or the fleet is deleted, the controller cancels every stage. For which input reruns which stage, see [Deployment stages](../reference/stages.md).

### Engine nodes

At the start of each pass, the controller reads the node of every engine and the engines that the lease-holding router keeps out of placement. A fleet that passed every stage is not Ready while an engine node is not Ready or while the routers keep an engine out. The controller logs each engine node that is lost and each that returns.

## Gate Jobs

A stage of the Kubernetes graph runs each of its checks in the cluster as a Job, called a gate. A gate runs one command, on one node when the check belongs to a node, and returns files to the controller.

- **Inputs**: The controller packs the input files of a gate into a ConfigMap with the name of the Job. The gate wrapper, `python -m narwhal.deployment.kubernetes_gate`, unpacks them before it runs the command.
- **Returned files**: The wrapper prints each returned file to the Job log as one `narwhal-file-gz` line, followed by a `narwhal-manifest` line with the SHA-256 and size of each file. The controller reads the log, checks every file against the manifest and refuses a log whose files differ.
- **Kept output**: A gate also writes its output and exit status under `jobs/<job name>` in the directory of its stage attempt on the state volume.
- **Time limit**: A Job carries the time limit of its stage as `activeDeadlineSeconds`, or the limit of its gate kind when the stage has none.
- **Retries**: A Job does not retry a gate that fails (`backoffLimit: 0`). Kubernetes replaces a pod that a disruption ended, and the Job goes on.
- **Name**: The name of a Job is its gate kind and a hash of the fleet UID, stage, instance, attempt and index, so a later attempt never reuses a name.

The controller records the name and UID of each Job that an attempt creates. A new controller pod finds these Jobs in the run record and adopts those that are still live, so a long gate survives a controller restart. The controller adopts only a Job whose UID matches the record and whose specification digest matches the Job that it would create. It deletes a Job of the fleet with another specification, or one that no attempt recorded, and creates the gate again. A Job of the fleet whose UID differs from the record ends the attempt, and the next attempt deletes it. The controller deletes no Job that the fleet does not own: the stage fails and reports the Job to remove.

A gate fails its stage when its Job fails or exceeds the time limit. When the Job of a gate failed and a disruption ended its pod, or the node of the gate is not Ready, the pass is interrupted and a later pass runs the gate again. The controller deletes the Jobs of an attempt that passed.

For the wrapper's options, see [Module commands](../reference/cli/modules.md).

## Controller fencing

The controller acts only while it holds a Kubernetes Lease named `controller.<API group>` in its namespace. This Lease is separate from the Lease of the routers, which [Router lease and failover](router-failover.md) covers.

The Lease lasts 15 seconds. The controller renews it every 2 seconds and treats it as valid for 10 seconds after the last successful renewal, which leaves 5 seconds before another pod can take it. Two mechanisms stop a controller that lost the Lease:

- The API client of the controller refuses every request other than `GET` without a valid Lease and ends the process.
- A loop checks the Lease every 0.5 seconds and ends the process when it is lost.

The process ends without deleting a Job. The pod restarts, waits for the Lease and adopts the Jobs of the interrupted pass.

When a pass shows no progress for 600 seconds, the controller stops renewing the Lease, and the process ends once the Lease lapses. A stage reports progress as it works.

## Fleet requests and exports

`narwhal fleet` and the export commands on the workstation write a request as an annotation on the NarwhalFleet, and the controller writes the response to the fleet's `status`. Each request carries a nonce that identifies its response.

For a fleet request, the controller runs a `router-check` Job that sends the `status`, `drain`, `readmit` or `reset` to the routers, and writes the result to `status.fleetRequests`. The controller appends each `drain`, `readmit` and `reset` to the action log in the run directory. For the commands, see [Draining and readmitting engines](../operate/drain.md).

For an export, the controller writes the run record and any finished attempts missing from the workstation into ConfigMaps owned by an export Job. The Job prints those ConfigMaps to its log without mounting the state volume. The controller writes the Job name to `status.exports`, then records the log's SHA-256 digest and byte size once the Job succeeds. The workstation reads the log and verifies both values. For the commands, see [Collecting diagnostics](../operate/diagnostics.md).

Both kinds of request share these rules:

- One request of a kind runs at a time. The controller refuses a second fleet request with `a fleet request is running; retry` and a second export with `an export is running; retry`.
- The controller starts at most one request of a kind for a fleet every 5 seconds.
- `status` keeps the last 4 responses of each kind.
- A fleet without a run record refuses both.

When the controller restarts while a `drain`, `readmit` or `reset` runs, it responds with an error that says the outcome is unknown. Check with `narwhal fleet status` before you repeat the request.

## State volume

The controller mounts the claim in the chart value `state.claimName` at `/narwhal-state`, or the claim of `directEngines.stateClaim` when `directEngines` is set. The volume stores what outlives a controller pod:

- **`runs/<namespace>/<fleet UID>`**: The run directory of a fleet, with its run record and the evidence of every stage attempt. The directory is named by the UID, so a fleet that is deleted and created again starts a new run directory.
- **`deploy/<run ID>`**: The work tree of a run.

A pass reads the run record to decide which stages still hold, so a restarted controller resumes the run. A pass keeps the fleet's run directory, the directory in `spec.reuseFrom` and the newest `spec.retainRuns` minus one directories of earlier fleets. It deletes the older ones, after it has started a Job that empties each one's work tree. `status.previousRuns` lists the UIDs that a new fleet can name in `spec.reuseFrom`. For reuse, see [Rerunning a deployment](../deploy/rerun.md).

At startup the controller reads its mount table for the NFS export behind the state volume and refuses a model volume that reaches the same export. For the state claim and the model volume policy, see [Helm chart installation](../deploy/helm-chart.md) and [Helm chart values](../reference/configuration/helm-values.md).
