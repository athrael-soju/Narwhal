---
description: A NarwhalFleet that does not reach Ready, by the condition, reason and message that the controller reports.
type: troubleshooting
---

# Kubernetes fleets

When a fleet does not become ready, read its conditions first, then follow the section for what they show. For every condition type and reason, see [NarwhalFleet status](../reference/configuration/status.md). For how the controller runs a pass, see [Kubernetes controller](../concepts/kubernetes-controller.md).

## Read the fleet's conditions

Print the fleet's state from the workstation:

```bash
narwhal deploy status --target kubernetes
```

`status` prints one line of the form `NarwhalFleet fleet in <namespace>: <type> <status>, ...; stage <stage>, engines <ready>/<total>, <serving|not serving>`. For a stalled fleet, a second line follows: `Stalled: <reason>: <message>`.

Read the full message of each condition with `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace <namespace> -o jsonpath='{range .status.conditions[*]}{.type}{"\t"}{.status}{"\t"}{.reason}{"\t"}{.message}{"\n"}{end}'
```

Each stage has its own condition of type `stage.narwhal-inference.com/<stage>`. Its message has the failure of the stage and the reasons why the stage ran.

Follow the section for what the conditions show:

| Observation | Section |
| --- | --- |
| `run` prints `the API server refused the fleet`, and the fleet was not applied | [The API server refuses the fleet](#the-api-server-refuses-the-fleet) |
| `status` prints `no status yet` | [The fleet has no status](#the-fleet-has-no-status) |
| `Stalled` is `True` with the reason `NameRefused`, `SchemaStale`, `AdmissionPolicyMissing`, `InputRefused`, `RouterStorageImmutable` or `SecretNotOwned` | [`Stalled` is `True` with an input reason](#stalled-is-true-with-an-input-reason) |
| `Stalled` is `True` with the reason `StageFailed` | [`Stalled` is `True` with `StageFailed`](#stalled-is-true-with-stagefailed), then [A gate Job fails](#a-gate-job-fails) or [An engine pod does not start](#an-engine-pod-does-not-start) by the failure |
| `Reconciling` has the reason `Retrying` | [`Reconciling` has the reason `Retrying`](#reconciling-has-the-reason-retrying) |
| `Ready` is `False` with the reason `EngineNodeNotReady` | [An engine node is not Ready](#an-engine-node-is-not-ready) |
| `Ready` is `False` with the reason `EnginesHeld` | [The routers keep engines out of placement](#the-routers-keep-engines-out-of-placement) |
| `run` prints `the fleet was neither ready nor stalled` | [`run` stops following the fleet](#run-stops-following-the-fleet) |

## The API server refuses the fleet

`narwhal deploy run` prints `narwhal: deploy run: the API server refused the fleet: <message>` and exits with status 2. Check `<message>` to see which field failed the custom resource definition (CRD) schema or an admission policy, fix that field, and run again. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).

`run` exits with status 4 and prints `other field managers own fields this apply sets: <field> (<manager>), ...` when another client set a field of the fleet's spec. Change those fields through that client, or remove them from the fleet there.

## The fleet has no status

`status` prints `no status yet` in place of the conditions, and `kubectl` shows no `status` on the fleet. The controller has not published a status for the fleet.

1. Check that the controller pod runs:

    ```bash
    kubectl get pods --namespace <namespace> --selector app.kubernetes.io/component=controller
    ```

2. Read the controller log:

    ```bash
    kubectl logs --namespace <namespace> deployment/<release>-controller
    ```

    A controller that reconciles logs `holding the controller Lease`. A line that starts with `controller Lease:` reports why it cannot take the Lease.

3. When the Deployment does not exist, install the chart as in [Helm chart installation](../deploy/helm-chart.md).

## `Stalled` is `True` with an input reason

The controller creates nothing and waits for an edit. `run` prints `the fleet is stalled: <reason>: <message>`.

| Reason | Message starts with | Action |
| --- | --- | --- |
| `NameRefused` | `a namespace holds one NarwhalFleet, and it is named fleet` | Name the resource `fleet`. |
| `SchemaStale` | `the installed CRD narwhalfleets.narwhal-inference.com does not hold this controller's schema` | Apply the CRD of the installed chart release with `kubectl apply --server-side`. |
| `AdmissionPolicyMissing` | `the admission policy <name> or its binding is missing or does not deny` | Install or upgrade the chart so that it creates the policy and its binding. |
| `InputRefused` | The field that the controller refuses | Correct the field in the fleet. |
| `RouterStorageImmutable` | The `spec.routers` storage field that changed | Put the earlier `spec.routers` block back, or delete the StatefulSet `router`. |
| `SecretNotOwned` | `the Secret <name> exists and the fleet does not own it` or `the Secret <name> is not Opaque or holds no key <key>` | Delete the Secret so that the controller generates it, or set your own Secret in the spec field shown in the message. |

If `InputRefused` reports `engines.resources.runtimeClassName: the cluster admin allows only <names> in runtimeClassNames`, add the fleet's RuntimeClass to the chart value `runtimeClassNames`. See [Helm chart values](../reference/configuration/helm-values.md).

`run` exits with status 2 for `InputRefused`, `NameRefused` and `RouterStorageImmutable`.

## `Stalled` is `True` with `StageFailed`

A stage failed or exceeded its time limit, and the controller stopped the pass. The message is `<stage>[<instance>] <status>: <failure>`, and the stage's own condition has the reason `Failed` or `Timeout`. `run` prints the failed stage with a `Recovery` link and the `Evidence` directory, which contains the files `run` copied from the state volume.

1. Read the failure and the files in the `Evidence` directory.
2. Repair the cause. The next sections cover the failures of gate Jobs and engine pods.
3. Run `narwhal deploy run --target kubernetes` again. `run` asks the controller for a new pass and prints `The fleet was stalled: <message>; it runs again.` An edit of the fleet's spec also starts a new pass.

When the message contains `engines stopped for discovery; the fleet is not serving`, the `discover` stage stopped the engines before it failed, and `Ready` has the reason `EnginesStopped`. The fleet serves again once a pass succeeds.

## A gate Job fails

The stage failure message has the form `<node>: Job <name> exited <status>: <cause>; inspect <log>`. A gate Job runs one check of a stage on the cluster.

| Cause | Action |
| --- | --- |
| `the kubelet on <node> refused the pod: <reason>: <message>` | Repair what the kubelet reports, such as a missing device or volume on the node. |
| `container <name>: CreateContainerConfigError: <message>` or `container <name>: InvalidImageName: <message>` | Correct the Secret, ConfigMap or image reference in the message. |
| `did not finish within its time limit` | Raise the limit of the stage in `spec.timeouts.stages`. |
| `the Job is gone before it finished` | Run again. |
| The last line that the check printed | Read the Job's log in the `Evidence` directory for the lines before it. |

The controller reports `Job <name> exists and another owner controls it; this fleet's gate cannot run under its name, so remove it` when a Job of the same name does not belong to the fleet. Delete that Job.

A message of the form `Job <name>: the cluster ended pod <pod> on <node>: <reason>: <message>; the next pass runs the gate again` reports an eviction, a preemption or a node shutdown. The controller runs the gate again without an edit.

## An engine pod does not start

The `engine-start` stage fails with `<node>: <role> start exited <status>: <cause>; inspect <log>`. The engine pods are named `engine-1`, `engine-2` and so on, and each has the containers `engine` and `attestation`.

| Cause | Action |
| --- | --- |
| The image pull message of the container | Correct `spec.engines.image` or the pull credentials of the namespace. |
| `the engine pod's runtime check refused: <line>` | Correct the launch setting in the line. See [Engine launch settings](../reference/configuration/engine-launch.md). |
| `no node can schedule the pod: <message>` | Free the GPU or remote direct memory access (RDMA) resource the scheduler reports on the node. |
| `the engine container did not become ready within <seconds>s` | Read the engine log, then raise the `engine-start` limit in `spec.timeouts.stages` when the model needs longer to load. |

Read the log of an engine that did not become ready:

```bash
kubectl logs --namespace <namespace> engine-1 --container engine
```

The stage fails with `<node>: <role> placement exited 1: the scheduler placed <role> on <node>, and discovery inspected <other node>` when the pod landed on a node other than the one that `discover` inspected for it. Free the inspected node for the engine, or set the engine's entry in `spec.engines.nodes` to the node that the scheduler chose, then run again.

## `Reconciling` has the reason `Retrying`

The pass ended on an error that the controller tries again without an edit. The message has the error, such as `<error type>: <text>` for a failed API call or `<run directory>: another runner holds this run: ...` while an earlier pass still owns the run directory.

1. Wait for the next pass.
2. When the message stays the same, read the controller log for the full error:

    ```bash
    kubectl logs --namespace <namespace> deployment/<release>-controller
    ```

The controller logs `the pass has shown no progress for 600s; the controller stops renewing its Lease and ends once the Lease lapses, and the next holder adopts its Jobs` when a pass hangs. The controller that takes the Lease next adopts the Jobs of the pass.

## An engine node is not Ready

`Ready` is `False` with the reason `EngineNodeNotReady`, and `EngineNodesReady` is `False` with the reason `NodeNotReady`. The message lists each lost node with its engines and counts the engines on Ready nodes. The routers keep serving while one prefill and one decode engine remain. The controller runs a pass every 60 seconds until the node returns.

1. Bring the node back. Each engine pod stays on its node and serves again when the node returns.
2. When the node does not return, confirm that it is powered off, then delete its Node object or taint it:

    ```bash
    kubectl taint node <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute
    ```

3. Remove the taint once the node is back.

A stage that needs the lost node reports `Job <name> cannot run: node <node> <reason>; the controller tries again once the node is Ready` or `<role> cannot start: node <node> <reason>; ...`.

<a id="the-routers-hold-engines-out-of-placement"></a>

## The routers keep engines out of placement

Every stage passed, and `Ready` is `False` with the reason `EnginesHeld`. The message is `the routers hold <engines> out of placement: <engine> <reason>; ...`. The `engines` column of the fleet counts only the engines in placement.

Follow [Engines](engines.md) for the reason the message gives for each engine.

## `run` stops following the fleet

`run` prints `the fleet was neither ready nor stalled after <seconds> s; the controller keeps running it, and narwhal deploy status reports it` and exits with status 4. The controller continues the pass.

Run `narwhal deploy status --target kubernetes` to read the stage that runs, or run `narwhal deploy run --target kubernetes` again with a larger `--timeout` to keep following.
