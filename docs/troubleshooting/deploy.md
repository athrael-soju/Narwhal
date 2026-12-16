---
description: Failures of narwhal deploy run on SSH hosts, by the message each stage reports, with the recovery for each.
type: troubleshooting
---

# Deployment stages

When `narwhal deploy run` stops on SSH hosts, first check whether a stage started. The evidence is in a different place in each case:

- **No stage started**: `run` printed lines of the form `narwhal: deploy run: <host>: <problem>` and exited with status 1. These lines are the report. See [`run` stops before the first stage](#run-stops-before-the-first-stage).
- **A stage stopped the run**: `run` printed `<stage>[<instance>] <status>`. The log and the `Evidence` directory of that stage have the command and its error. See [A stage stops the run](#a-stage-stops-the-run), then the section for the stage or the kind of failure.

For the order of the stages on each target, see the [Deployment stages reference](../reference/stages.md). For a fleet on a cluster, see [Kubernetes fleets](kubernetes.md).

## `run` stops before the first stage

`run` checks the Docker daemon, the ports and the clock of each host before it starts a stage. It also checks the engine backend, the model dtype, the KV cache dtype and the per-engine launch entries that `discover` would refuse. It prints one line for each problem and exits with status 1:

```text
narwhal: deploy run: <host>: <problem>
```

`run` prints a `discover would refuse` problem without `<host>`. `run` adds neither a failed stage nor an `Evidence` directory to the run record for these checks, and `narwhal deploy status` does not report them. Read the problems from the lines on stderr.

| Problem starts with | Action |
| --- | --- |
| `port <number>, where <process> will listen, is held by` | Stop the process that uses the port, or move the listener as the message says. |
| `port <number>: <first> and <second> would both listen on it on this host` | Give one of the two another port. |
| `the model directory <path>` | Stage the checkpoint in that directory, or name a checkpoint source in the fleet file. |
| `the engine image <image>, which <roles> run, is not on this host` | Pull or load the image on the host, or set an image the host has. |
| `this host's clock runs at least <seconds>s` | Synchronize the clocks of the router hosts and the witness host. |
| `discover would refuse` | Change the fleet file or the checkpoint as the message says. |
| `<role>'s UCX TCP port range` | Set the range in the message to one that overlaps no other engine's range on the host and lies outside the host's `net.ipv4.ip_local_port_range`. |

For what each host needs, see [SSH host preparation](../deploy/ssh-hosts.md).

## A stage stops the run

`run` stops at the first stage that does not pass and prints a panel titled `<stage>[<instance>] <status>` with the cause, followed by the rows `Log`, `Evidence`, `Recovery` and `Resume`. Without a terminal, it prints these lines on stderr:

```text
narwhal: deploy run: <stage>[<instance>] <status>: <message>
Recovery: <link>
Evidence: <attempt directory>
```

The exit status shows the kind of failure:

| Exit status | Meaning |
| :---: | --- |
| 1 | A check of the stage failed, a command of the stage exited with status 1, or the measured bandwidth of a fabric edge was below its budget. |
| 4 | The stage stopped for another reason: a command could not run or exited with a status other than 1, or the stage exceeded its time limit. |
| 130 | The run was interrupted. |

1. Read the file in the `Log` row, which the message gives after `inspect`. It has each script the stage ran on the host, its exit status and its output.
2. Read the files in the `Evidence` directory. For the files of each stage, see [Run directory](../reference/files/run-directory.md).
3. Repair the cause.
4. Run the command in the `Resume` row. `run` skips every stage whose recorded result still holds and starts at the stage that stopped.

To print the recorded state of every stage again, run `status`:

```bash
narwhal deploy status
```

`status` exits with status 1 while a stage is `failed` or `timeout`. For the fields of the record, see [Run record and deployment status](../reference/files/run-record.md).

## A command on a host fails

An operation that runs over SSH, such as `management access` or `pull the release images`, reports `<host>: blocked at <operation>: <cause>; inspect <log>`. An operation that runs in the host image, such as `check the image and plan`, `start the engine and wait for its health endpoint` or `run preflight`, reports `<host>: <operation> exited <status>: <cause>; inspect <log>`.

1. Read the cause. After `blocked at`, it is the last line the script printed for the operator, and it is absent when the script printed none. After `exited`, it is the last line of the command's error output, or of its output when the error output is empty.
2. Open the log and find the heading `[<stage>: <operation>]`. The lines below it show the script, `exit=<status>` and the command's output.
3. Repair the cause and run `narwhal deploy run` again.

Two causes come from SSH itself:

- **`the host key differs from the spec.ssh.knownHosts file or is missing from it`**: Add the host's current key to the known-hosts file after you compare its fingerprint with a trusted source.
- **`the SSH connection failed before the command started`**: The workstation could not connect to the host. Check the destination, the jump host and the credentials in the fleet file and its secrets file. See [SSH target](../reference/configuration/ssh.md).

## A stage exceeds its time limit

The stage has the status `timeout` and reports `<host>: <operation> exceeded the <limit>s <stage> time limit; inspect <log>`. The log has `timeout=<limit>s; the host did not answer` when the host never replied, and `timeout=<limit>s; the host stopped the command` when the command ran out of time.

1. When the host did not reply, check that the workstation still reaches it.
2. When the command ran out of time and the work is slow for a known reason, such as a large checkpoint in `model` or a long sweep in `profile`, raise the limit of that stage in `spec.timeouts.stages`, or the limit of every stage in `spec.timeouts.defaultSeconds`. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).
3. Run `narwhal deploy run` again.

`engine-start` also fails with `the engine-start stage limit leaves no time for readiness; raise it above <seconds> seconds` when its limit is too low for the engine to become ready.

<a id="another-runner-holds-the-run"></a>

## Another runner is using the run

`run` reports `<run directory>: another runner holds this run: pid <pid> of <user> on <hostname> (<command>)`. One `run` at a time uses a run directory.

1. Wait for the process in the message, or stop it.
2. Run `narwhal deploy run` again.

`status` reads a held run directory and prints the same message with `; reporting without recording restarts`.

When an earlier `run` died without releasing the directory, the next `run` continues and prints `this run found a stale lock of <owner>, which stopped without releasing the run; its owner is kept in the record's stale_locks`. No action is needed.

## The run was interrupted

`run` exits with status 130, and the stage it was in has the status `interrupted` or `cancelled`. Run the same command again. `run` reports `resumes interrupted attempt <number>` as the reason for a stage whose attempt it continues.

## `images` refuses a host

| Message | Action |
| --- | --- |
| `the images stage needs the release manifest spec.release pins; run with --release-manifest FILE for a pre-release or air-gapped deploy` | Pass the manifest file. See [Verifying a release](../deploy/release.md). |
| `<host>: <name> <reference> has image ID <id> on <platform>, which the release manifest does not record` | Remove that image from the host and run again, or pin the manifest of the release that the image belongs to. |
| `<host>: <name> <reference>: the host reported no image ID` | Read the log of the `pull the release images` operation for the pull error. |

## `fabric-edge` measures below the budget

The stage fails with `measured <rate> Gbit/s, below the <budget> Gbit/s budget of <role>; see <link>`, and `run` exits with status 1. The edge between two engine hosts carries KV data more slowly than the role needs to meet the first-token target.

1. Read the sample files in the `Evidence` directory for the measured edge.
2. Repair the network path between the two hosts.
3. Run the fabric stages again as in [Qualifying the transfer fabric](../deploy/fabric.md).

For how the budget is derived, see [Fabric qualification](../concepts/fabric-qualification.md).

## `witness-start` cannot read the lease

The stage fails with `<host> cannot read the lease at <witness URL>: <error>; let both router hosts reach the witness port on <witness host>, as in <link>`.

1. Open the witness port on the witness host to both router hosts.
2. Run `narwhal deploy run` again.

## `router-start` finds no router in control

The stage fails with `no router of the pair controlled the fleet within <seconds>s; read each router's /ready reason`.

1. Request `/ready` on each router and read `reason`.
2. Follow [Routers and failover](routers.md) for that reason.
3. Run `narwhal deploy run` again.

`router-start` also fails when the router adds more latency than the fleet allows. The message ends with `; the terms are in overhead.json`, and that file is in the `Evidence` directory.

## `load-balancer` does not start

The operation `start HAProxy` fails with one of these causes:

- **`HAProxy refused its rendered configuration, or Docker could not run it`**: Read the log for the HAProxy error, and correct `spec.haproxy` in the fleet file.
- **`Docker could not start the HAProxy container`**: Read the log for the Docker error.

## `status` reports a degraded fleet

`narwhal deploy status` exits with code 3 when no stage is `failed` or `timeout`, but at least one live check reports a state other than `holds`, `restarted and checked`, or `not recorded`. See [Check the deployment](../operate/state.md#check-the-deployment) for details on each state.

- If you see `restarted, not checked` or `not observed`, wait for the other `narwhal deploy` command to finish and run `status` again.
- For any other state, run `narwhal deploy run` to re-run stages whose recorded state is out of date. See [Rerunning a deployment](../deploy/rerun.md).

If an interrupted or failed start leaves a container behind, `status` prints `<container> on <host>, the <name>: <running|exited>, from a start the run never recorded; the next narwhal deploy run or down removes it`.
