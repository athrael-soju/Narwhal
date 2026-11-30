---
description: Subcommands, options, host-key checks, time limits and exit codes of narwhal deploy on SSH hosts and Kubernetes.
---

# `narwhal deploy`

`narwhal deploy` [deploys a fleet](../Deploy.md) to SSH hosts. `run` runs every stage from host access to a ready router pair behind HAProxy with the monitoring stack running, and with `--trial` the capacity trial after it, and resumes at the stage that failed. Every subcommand but `cache-groups` and `convert-env` reads the fleet from the [NarwhalFleet](../deploy/NarwhalFleet.md) file that `--fleet` names. Run it from the directory that holds `config/`, since relative paths in the file are relative to it:

```bash
narwhal deploy plan --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/first-deploy --trial config/capacity-trial.json
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/second-deploy --reuse-from runs/deploy/first-deploy
narwhal deploy status --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal deploy down --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`init` writes a first fleet from read-only inspection of the SSH hosts, or from a Kubernetes cluster's nodes, and the model's configuration, as [Writing a first fleet with init](#writing-a-first-fleet-with-init) describes:

```bash
narwhal deploy init --target ssh --hosts deploy@<host-a>,deploy@<host-b> --known-hosts config/ssh.known_hosts \
  --model /srv/models/<model> --engine-key --out config/fleet.yaml
narwhal deploy init --target kubernetes --model models/<model> --engine-key --namespace <namespace> --out config/helm/fleet.yaml
narwhal deploy plan --target kubernetes --run runs/deploy/first-deploy --fleet config/helm/fleet.yaml
```

With `--target kubernetes`, `plan`, `run`, `status` and `down` work on the namespace's `NarwhalFleet` instead: the fleet controller in the cluster runs the graph, and the workstation applies the same file, follows its status and copies the evidence back, as [On a Kubernetes cluster](#on-a-kubernetes-cluster) describes and [Applying the fleet](../deploy/Kubernetes.md#applying-the-fleet) walks through. With `--target local`, `init`, `plan`, `run`, `status` and `down` run a development fleet on this workstation from a dev template, with `--run` defaulting to `runs/dev` and `--fleet` to the `fleet.yaml` that `init` writes there, as [`narwhal dev`](Dev.md#running-the-fleet) describes. The other subcommands work on SSH hosts only.

## The fleet file

`--fleet` takes a NarwhalFleet manifest in YAML or JSON. On SSH hosts it needs `spec.ssh`, which names the hosts, the routers, the release they install and a secrets file. `narwhal deploy` refuses a secrets file that is not a regular file you own, or that other users can read or write: keep it at mode 0600. The [NarwhalFleet reference](../deploy/NarwhalFleet.md) lists every field, the target that reads it and its default.

`narwhal deploy` reads no `.env` and no deployment variable from the environment. This is a breaking change from 0.13.0:

- A `--fleet` that holds `NAME=value` lines is refused with exit code `2` and error code `invalid_input`. The first error names `convert-env`, and each further error names one variable and the field that replaces it, such as `NARWHAL_TTFT_S is retired: set spec.slo.ttftS`.
- `plan` and `run` refuse, the same way, an environment that still sets a deployment variable. Unset them before you run either.
- The environment keeps only what the workstation itself uses: `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBECTL` and `NARWHAL_KUBERNETES_STATE_CLAIM` for reaching a cluster, `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS` and `NARWHAL_STAGE_KILL_GRACE_SECONDS` for the stage runner, and the `NARWHAL_TRIAL_` variables of the measurement pages.

`convert-env` turns an existing `.env` into a fleet file:

```bash
narwhal deploy convert-env .env --secrets config/fleet-secrets.yaml > config/fleet.yaml
```

It prints the fleet file on stdout and a `note:` line on stderr for each input that takes a default it did not set. With `--secrets`, it writes the router token, engine key and SSH passwords to that new file at mode 0600 and names it in `spec.ssh.secretsFile`; without it, the file names `config/fleet-secrets.yaml`, the name `init` gives the secrets of `config/fleet.yaml`, and a note lists the secrets to put there. The YAML never holds a secret. Each variable keeps its value in its field, so the converted fleet gives every stage the inputs it had and `run` reruns no stage for the move. `--target kubernetes` writes the cluster's fleet instead. [Moving from an .env to a fleet file](../operate/04-Upgrade-and-Validate.md#moving-from-an-env-to-a-fleet-file) lists the field of each variable.

The other subcommands run one stage, or one gate's stages, alone: discovery, the access check, packaging, installation, SGLang handoff measurement, the cache-equivalence groups and fabric qualification. They also open role shells and port tunnels:

```bash
narwhal deploy discover --fleet config/fleet.yaml --out runs/discovery/first-deploy
narwhal deploy access --fleet config/fleet.yaml
narwhal deploy package --fleet config/fleet.yaml --out runs/deployment-env/first-deploy
narwhal deploy install --fleet config/fleet.yaml --run runs/deployment-env/first-deploy
narwhal deploy transfer-measure --fleet config/fleet.yaml --run runs/deployment-env/first-deploy \
  --out runs/transfer-measure/first-deploy
narwhal deploy cache-groups --run runs/deployment-env/first-deploy --out runs/cache-groups/first-deploy \
  --cache-layout engine-1=runs/cache-layouts/engine-1.json --cache-layout engine-2=runs/cache-layouts/engine-2.json
narwhal deploy fabric --fleet config/fleet.yaml --run runs/deployment-env/first-deploy \
  --groups runs/cache-groups/first-deploy/cache-groups.json --out runs/fabric/first-deploy
narwhal deploy shell --fleet config/fleet.yaml --run runs/deployment-env/first-deploy --role router
narwhal deploy tunnel --fleet config/fleet.yaml --forward 18000:8000
```

These subcommands read the files `discover` writes from the directory `--config` names, `config` by default: `hosts.local.json`, `fleet.json` and `engine-launch.local.json`. `package`, `install`, `transfer-measure`, `fabric`, `shell` and `tunnel` also read the variables `discover` derived from `deployment.env` there, so you no longer source it.

| Subcommand | Operation | Procedure |
| --- | --- | --- |
| `init` | Inspects the SSH hosts read-only, or reads the cluster's Node objects, and the model's `config.json` with `--model`, and writes a commented `NarwhalFleet` with each value they give and its source, a `CHANGE-ME` placeholder for each value they do not, and a new router token, and engine key with `--engine-key`, in a secrets file beside it: the file `spec.ssh.secretsFile` names on SSH hosts, Secret manifests on Kubernetes. Prints each value and placeholder, and no secret. | [Writing a first fleet with init](#writing-a-first-fleet-with-init) |
| `plan` | Checks every input and the `--trial` file, each host's systemd user manager and Docker Compose on the primary router's host, then prints each stage instance up to `--until` with whether `run` would run it, and why. Reaches each host once, and runs no stage. | [Running the stage graph](#running-the-stage-graph) |
| `run` | Runs every stage up to `--until`, skipping each stage whose recorded result still holds, and stops at the first stage that fails. | [Running the stage graph](#running-the-stage-graph) |
| `status` | Prints each stage's state, attempt and evidence directory from the run record, with the recovery section of a failed stage, and the SLO targets in the routers' fleet with their origin, then checks each engine, sidecar, router and fabric route the run recorded. | [Running the stage graph](#running-the-stage-graph) |
| `down` | Stops the monitoring containers, HAProxy, the routers, the sidecars and the engine containers the run started, in that order, each only while its recorded identity still matches. A recorded monitoring container goes whether it runs or not, so one that exited leaves none of the others running. It also removes every other engine container that a launch directory of the run started, running or not, found by the launch directory's ownership label, which the container carries from its creation. So `down` also stops the engine of a start that was interrupted before the run recorded it. | [Running the stage graph](#running-the-stage-graph) |
| `discover` | Logs in to every host of `spec.ssh.hosts` that an engine, router or load balancer runs on, inspects the GPUs, the engine image and the checkpoint on each engine host, checks each checkpoint against `spec.engines.model.treeSha256`, and writes the host inventory, launch records, fleet and `deployment.env`. | [Running discovery and access checks](../deploy/01-Discover.md#running-discovery-and-access-checks) |
| `access` | Checks the inventory, then logs in once to each host and records its `hostname` output. Prints each host ID with its roles. | [Running discovery and access checks](../deploy/01-Discover.md#running-discovery-and-access-checks) |
| `package` | Checks the release wheel that `spec.ssh.package.wheel` names and the dependency lock that `spec.ssh.package.requirements` names against their SHA-256 values, then writes them, the helper snapshots from it and each host's role files into a new directory with a private manifest. | [Building the deployment package](../deploy/02-Install.md#building-the-deployment-package) |
| `install` | Copies a package to each selected host, checking the SHA-256 of every file, and installs the locked dependencies and the wheel into a virtual environment in the host's deployment directory. | [Installing Narwhal on each host](../deploy/02-Install.md#installing-narwhal-on-each-host) |
| `transfer-measure` | Measures eight KV handoffs from every engine whose backend sizes its fabric budget from them, on SGLang, to the next engine role with the same launch inputs, and writes each engine's `transfer.json`. | [Measuring KV handoffs](../deploy/04-Qualify-Fabric.md#measuring-kv-handoffs) |
| `cache-groups` | Groups the engine roles of the launch records in `engine-launch.local.json` under `--config`, by their discovered image and model configuration, their allocation, runtime and transport, and each engine's captured cache layout or measured KV handoff, and writes `cache-groups.json`. Prints each group's ID, representative and roles. | [Deriving cache-equivalence groups](../deploy/03-Validate-Engines.md#deriving-cache-equivalence-groups) |
| `fabric` | Sizes each cache group's KV budget, then checks the tools, routes, test port and RDMA GID entries of every directed edge between engine hosts and measures it with `iperf3` or `ib_write_bw`, or reuses a retained sample whose link record is unchanged, against the budget of every source role. | [Qualify the transfer fabric](../deploy/04-Qualify-Fabric.md) |
| `shell` | Opens an interactive login shell on a role's host. With `--run`, the shell starts in the deployment directory with the role environment loaded and `.venv` active. | [Opening installed role shells](../deploy/02-Install.md#opening-installed-role-shells) |
| `tunnel` | Forwards workstation loopback ports to a role's host until you press Ctrl+C or send it SIGTERM or SIGHUP, which close its forwards. | [Tunnelling router, Prometheus, and Grafana to the workstation](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) |
| `convert-env` | Prints the fleet file an `.env` describes and writes its secrets to a separate file. Reaches no host. | [The fleet file](#the-fleet-file) |

`access`, `package`, `install`, `transfer-measure`, `fabric`, `shell` and `tunnel` read the inventory that discovery writes. `plan`, `run`, `status` and `down` derive the hosts from `spec.ssh.hosts` and the hosts the engines and routers name, as `discover` does. [Host inventory and SSH trust](../configuration/04-Deployment-Inputs.md#host-inventory-and-ssh-trust) describes it.

## Running the stage graph

`run` keeps a [run record](../telemetry/06-Deployment-Runs.md), `run.json`, in the directory `--run` names, and writes each stage attempt to `stages/<stage>/<instance>/attempt-<n>/` beside it. On a host, the attempt works in `runs/deploy/<run-id>/stages/<stage>/<instance>/attempt-<n>/` under the deployment directory, and its files come back to the workstation attempt. The [stage table](../Deploy.md#rerunning-after-a-change) lists what reruns each stage.

`plan` and `run` check every input before they reach a host, and exit with code `2` naming the field of each one that is missing or malformed: the discovery, fabric and package inputs and the [deployment run inputs](../configuration/04-Deployment-Inputs.md#deployment-run-inputs). With `--model`, `plan` then estimates from the model's `config.json` whether preflight's first-token budget can fit `spec.slo.ttftS`, as [Estimating the budget before the run](../deploy/06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) describes. It exits with code `1` and status `failed_gate` when it cannot, naming the term that does not fit and the longest calibration length that would, and the error's `context` holds the terms. A close estimate prints a warning, and every estimate is in the result's `data.estimate`. `plan` then checks that each host's systemd user manager can run the sidecar and router units, and that `docker compose version` answers on the primary router's host, which runs the monitoring stack. It exits with code `1` naming each host that fails a check. It reads the run record without writing it and checks the recorded processes and routes read-only. A stage after one that would rerun shows `runs after <stage>, whose output changed` when that stage's files would change, and `runs after <stage> if <fact> changes` when that stage's new result decides, as a new engine or unit identity does. A unit that systemd restarted is planned as if its check passes, since that check writes evidence on the host, and `plan` prints a `Note:` line naming the stage that reruns if it fails.

With `--reuse-from`, `plan` and `run` compare `profile` and `calibrate` with an earlier run directory, as [Reusing profiles and calibration](../Deploy.md#reusing-profiles-and-calibration) describes. `run` copies a stage whose digests all match and prints `profile: reuses run <id>'s evidence`, also when a later pass of the same run found the copy holding; its JSON result lists each compared stage under `data.reuse` with `run_id`, `reused`, `mismatches` and `pending`. With `--target kubernetes`, the controller compares and copies, and `run` prints the same line for each stage the fleet's run record names as copied once the fleet is ready, and lists them under `data.reused`. `plan` adds the same comparison to each stage row as `reuse`, and prints `reuse of run <id> blocked:` with every mismatch. `status` prints `reused from run <id>` for a copied stage and gives `reused_from` in its row. An earlier run directory that is missing, holds no run record or salt, belongs to another user or lets other users in, or is the `--run` directory itself is refused with exit code `2`.

Each stage runs on its hosts:

| Stage | What `run` does |
| --- | --- |
| `access` | Logs in to the host and keeps its `hostname` output. |
| `model` | With `spec.engines.model.fetch` set, fetches the checkpoint on the workstation and stages it in `spec.ssh.modelDir` on each engine host, as [Fetching the checkpoint](../deploy/01-Discover.md#fetching-the-checkpoint) describes. |
| `discover` | Runs discovery into the attempt and writes `hosts.local.json`, `fleet.json`, `engine-launch.local.json`, `engine-launch.sources.json` and `deployment.env` to its `config/`. Later stages read these instead of your `config/`. |
| `package`, `install` | Builds the package from the discovered files and installs it on each host. |
| `engine-inspect`, `engine-prepare`, `engine-check`, `engine-probe`, `cache-capture` | Runs `narwhal-engine inspect-host`, `prepare`, `check`, `probe` or `capture-cache` for the engine. `engine-prepare` writes a new launch directory in its attempt. Before `engine-inspect` runs again, the run stops its own sidecar and engine container of that role, whose ports the inspection checks. |
| `engine-start` | Removes the container of the engine's previous start, running or not, including one Docker started again in place, then runs `narwhal-engine start --ready-seconds --replace-unrecorded` with the stage limit less 60 seconds. A container that fails to answer is removed after its logs are kept. A launch directory starts one recorded engine: when `engine-start` reruns on a directory whose container the run recorded, it stops nothing, `engine-prepare` writes a fresh directory and the run continues from there. An interrupted start recorded nothing, so the next run starts again from the same directory once the container it left is removed. |
| `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Measures the engine's KV handoffs, derives the groups and qualifies each edge as the matching subcommand does. `fabric-edge` reuses the previous attempt's sample while its link record holds. |
| `fleet-inventory` | Checks that the router's installed fleet names every engine of the inventory and that its role environment defines every `${...}` reference of the fleet. |
| `attest-capture`, `sidecar-verify`, `finalize-fleet` | Captures and publishes the engine's attestation, verifies its sidecar, and writes the attested `engine_contract` into the router's fleet. |
| `sidecar-start` | Starts the attestation sidecar as a systemd user unit of the run, in place of the previous attempt's unit, and waits for its attestation URL to answer HTTP 200. |
| `profile`, `calibrate`, `preflight` | Runs `narwhal-profile` or `narwhal-check --calibrate-first-token` once on the primary router's host, or `narwhal-check` on each router host, with the fleet that `fleet-limits` or the stage before it wrote. |
| `lease-check` | Checks the lease path on both router hosts with the router's lease code, as [Checking the shared lease path](../deploy/07-Serve-and-Measure.md#checking-the-shared-lease-path) describes. |
| `router-start` | Starts each router of the pair as a systemd user unit, the primary first, and measures the router overhead, as [Starting the router pair](../deploy/07-Serve-and-Measure.md#starting-the-router-pair) describes. |
| `load-balancer`, `monitoring` | Starts HAProxy from `deploy/ha/haproxy.cfg` on the load balancer's host, or the monitoring stack on the primary router's host, as [Serve and measure](../deploy/07-Serve-and-Measure.md#starting-the-load-balancer) describes. |
| `trial` | With `--trial`, runs the load client from the workstation through SSH forwards, reconciles each rate with the router journals and counters, checks the engine, request, token, role and pool-load series in Prometheus and runs the KV ring, as [Running the initial capacity trial](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial) describes. |
| `fleet-limits` | Writes the SLO, `engine.first_token_timeout_s` as the calibrated candidate plus `spec.firstTokenMarginS`, the calibration path, and the `spec.controller`, `spec.serving` and `spec.recovery` settings into the router's fleet. |

When `router-start` reruns only because an engine restarted, and the router still runs on an unchanged fleet with the router pair settings it started with, it keeps the router. The router that holds the lease waits up to 120 seconds for the router to serve each restarted engine again. The router finds the new process itself, as [Detect process replacement](../operate/03-Restart-Engines.md#detect-process-replacement) describes, and its recovery returns the engine to placement. An engine the router holds `blocked` or `drained` is readmitted with its own `POST /narwhal/lifecycle/readmit`. An engine counts as back once it is `active`, accepts new requests, and the router's accepted process start differs from the one it held before the restart. A refused readmission, or an active whole-wave restart, fails the stage with the router's reason.

`run` and `status` check each recorded engine container, sidecar unit, router unit, HAProxy container, monitoring container and fabric route first. A unit that systemd restarted after its process failed, or that you restarted with `systemctl --user restart`, has a new identity. When its sidecar verification or router health check passes, the run records the new identity in place and reruns only the stages after it. When the check fails, its stage reruns. `status` takes the run's lock to record it. It exits with code `1` while the last run stopped at a failed or timed-out stage, and otherwise with code `3` when a recorded process is gone or changed, or a route changed. While another runner holds the run, `status` reads the record and each process without running the check, records nothing, reports a restarted unit as `restarted, not checked`, and sets `locked` in its JSON data. `run` and `down` exit with code `4` instead.

Once `fleet-limits` has passed, `status` prints the SLO targets it wrote into the routers' fleet, such as `slo: ttft 2.871s, tpot 0.0275s, derived`, and gives them as `slo` in its JSON data, with `origin` set to `configured` when `spec.slo` sets them or `derived` when `fleet-limits` [derived them](../deploy/06-Profile-and-Preflight.md#deriving-the-targets). `slo` is `null` before `fleet-limits` passes.

A failed stage prints its cause, its recovery section and its evidence directory:

```text
narwhal: deploy run: engine-check[engine-1] failed: node-1: check the engine-1 launch exited 1: ...
Recovery: https://athrael-soju.github.io/Narwhal/deploy/03-Validate-Engines/#preparing-checking-and-starting-each-engine
Evidence: runs/deploy/first-deploy/stages/engine-check/engine-1/attempt-1
```

Fix the cause and run `run` again. It resumes at the failed stage. `down` stops each process only while its recorded identity matches, so it never stops a process another run started.

Only container engines run on SSH hosts. `down` keeps the monitoring volumes, the deployment directories on the hosts and the run directory.

`run --trial` takes the stages to `trial`, and `plan --trial` decides them. Without `--trial`, `run` stops at `monitoring` and leaves a recorded trial as it is. `--trial` needs the default SSH target, and `--until trial` needs `--trial`; both refusals exit with code `2`.

## Writing a first fleet with init

`init --target ssh` logs in to each host `--hosts` names, through `--jump` when given, and accepts only the host keys in `--known-hosts`. Each host must accept a key or the SSH agent, since `init` asks for no password. It runs one read-only command there, which lists the GPUs with `nvidia-smi` or `rocminfo`, the interfaces and default route with `ip`, the HCA ports from `/sys/class/infiniband`, and the model's `config.json` in the `--model` directory when the host holds one. It changes nothing on the hosts.

`init` writes no engine topology: `discover` derives the engines, their GPUs, ports, fabric interface, HCA port and transport from the hosts on every run, as [Engine topology](../configuration/04-Deployment-Inputs.md#engine-topology) describes. `init` applies the same derivation to check the hosts, and prints the topology `discover` will derive. It refuses a host with too few GPUs for its engines, and with `--transport ucx_rdma` a host with no ACTIVE HCA port with a verbs device. From what the hosts report it derives:

| Value | From |
| --- | --- |
| `spec.ssh.hosts` | Each `--hosts` destination, named `node-1`, `node-2` and so on as discovery names them |
| `NARWHAL_TRANSFER_TRANSPORT` in `engines.launch` | `--transport` only |
| `spec.ssh.router.url` | Port 8000 at the address of the default route's interface on engine 1's host |
| `spec.ssh.standby`, `spec.ssh.loadBalancer.url` | On several hosts, a standby router on the second host at port 8000 and HAProxy on the primary router's host at port 8080. The pair keeps serving while HAProxy's host, the witness's host and one router host remain, so it survives the loss of the second host but not of the first. Set `spec.ssh.loadBalancer.host` to the witness's host to survive the loss of either router host |
| `spec.ssh.lease` | On several hosts, `kind: witness`, with `witnessHost` the third host. With two hosts, `witnessHost` holds `CHANGE-ME`, since a witness on the first host survives only the loss of the second host, and one on the second host survives neither: add a third host, or use `kind: file` with a `path` on shared storage |
| `spec.ssh.modelDir` | The `--model` directory, when every host holds `config.json` there |

The context, calibration and profiling lengths, `engines.model.name` and `engines.model.fetch` come from `--model` as on Kubernetes, below. `spec.ssh.knownHosts` and `spec.ssh.jump` are the options given. Each value `init` cannot derive holds `CHANGE-ME`: the engine image, the checkpoint digest, `spec.ssh.package` with its digests, `spec.ssh.runDir`, `spec.ssh.modelDir` when no host holds the model, the witness host of a router pair on two hosts, and the SLO targets. The engines take the default ports, and HAProxy its default image. The secrets file holds `routerToken`, and `engineKey` with `--engine-key`.

`init --target kubernetes` reads the cluster's Node objects with `kubectl get nodes`, through `NARWHAL_KUBECTL` and `NARWHAL_KUBERNETES_CONTEXT` as the other subcommands do, and writes nothing to the cluster. It takes every node that is Ready, schedulable and offers a GPU resource, an extended resource whose name ends in `/gpu`, or the nodes `--hosts` names, and refuses a named node that is not. As on SSH hosts, it writes no engine topology and prints the one `discover` will derive. Only nodes that `--hosts` names enter the fleet, as `engines.nodes[].node`, so that `discover` places the engines on them alone. From the nodes it derives:

| Value | From |
| --- | --- |
| `engines.nodes[].node` | The nodes `--hosts` names, one entry for each engine the layout places there |
| `engines.resources.gpu`, `engines.resources.rdma` | The GPU resource the nodes offer, and when the engines would send KV over `ucx_rdma`, the resource whose name holds `rdma` or `hca` that every node offers |
| `NARWHAL_TRANSFER_TRANSPORT` in `engines.launch` | `--transport` only |
| `NARWHAL_CONTEXT_LENGTH` in `engines.launch` | The model's `max_position_embeddings`, at most 16,384, the longest context the launch discovers, and at most 8,192 over `ucx_tcp`: the transport `--transport` names, or the one `discover` would derive, taking a node that offers an RDMA resource as one with an HCA. Without `--model`, 16,384 or 8,192 |
| `calibration.inputTokens` | 256, half the context, and the longest input that leaves two output tokens within the live context, which SGLang reports six tokens short |
| `profiling.prefillLens`, `profiling.decodeInputLens` | The starting lengths of Getting started below the context |
| `engines.model.name` | The `--model` directory's name, or the last segment of its source |
| `engines.model.fetch.source` | A `--model` of `hf://<owner>/<name>` or `s3://<bucket>/<prefix>`, which the [`model` stage](../deploy/Kubernetes.md#fetching-the-checkpoint-into-the-model-volume) fetches into the model volume. A `hf://` source also gets a `revision` placeholder for the commit hash |

The other values are the starting values of Getting started, and the Secret names `router-token-v1` and `engine-key-v1`. Each value `init` cannot derive, such as the images, the checkpoint digest, the model volume and the SLO targets, holds `CHANGE-ME`. A comment above each field says where its value came from, or what to set it to.

`init` writes the fleet at `--out` and the secrets file beside it, named after it with `-secrets` added, such as `fleet-secrets.yaml`, both at mode 0600. It refuses with code `2` when either file exists, or when `--out`'s directory does not, and writes neither. On Kubernetes, the metadata of the fleet and the Secrets name the `--namespace` when it is given. It prints each value with its source and each placeholder with what to set, and never a secret. With `--format json`, `data.values` and `data.placeholders` list them, and `data.secrets` names the file and the Secrets.

`plan --target kubernetes --fleet FILE` checks the fleet in `FILE` instead of building one from the environment. It refuses with code `2` naming each field that still holds `CHANGE-ME`, such as `spec.slo.ttftS` or `spec.engines.image`, then each field the controller would refuse. Of the environment it reads only `NARWHAL_KUBERNETES_NAMESPACE`, `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBECTL` and `NARWHAL_KUBERNETES_STATE_CLAIM`, and it refuses a fleet whose metadata names another namespace or another name than `fleet`. `plan` and `run` also refuse any deployment variable that still holds `CHANGE-ME`, naming it.

## On a Kubernetes cluster

With `--target kubernetes`, the subcommands apply the file `--fleet` names as the namespace's `NarwhalFleet`, named `fleet`, in the namespace its `metadata.namespace` gives. `run` sets `spec.until` from `--until` and `spec.stopped` to false, and applies every other field as written. The controller ignores `spec.ssh`, so one file can serve both targets, and `plan` notes it. A missing or malformed field exits with code `2` before the cluster is touched.

- `run` applies the fleet server-side as the field manager `narwhal-cli`, without forcing a conflict, then follows its status until it is `Ready`, `Stalled` or `--timeout` passes. It prints each stage's progress as it changes, such as `engine-check: running (1/2 passed)`, and copies the evidence each time a stage instance passes. When the fleet was stalled on a failed stage and the inputs did not change, `run` sets a new `narwhal.example.com/requested-at` annotation so the controller runs the stage again.
- `plan` checks the inputs and dry-runs the apply on the API server. Each input that differs from the live fleet's reruns the stages the [stage table](../deploy/Kubernetes.md#rerunning-after-a-change) names for it, and each stage instance of the run record the run directory last copied that has not passed runs again. It starts no Job, and leaves the live pods and routes to the controller, which checks them on each pass. With `--reuse-from <uid>`, the applied fleet carries `spec.reuseFrom`, and `plan` notes that the controller decides on its pass whether `profile` and `calibrate` reuse that fleet's evidence.
- `status` copies the evidence again, then prints the fleet's conditions, each stage of the run record, the SLO targets with their origin, and the live checks of the engine, sidecar and router pods. With a `--run` directory that does not exist, as for a fleet that Helm or kubectl applied, it only gets the fleet: it prints the fleet's conditions and each stage from its stage conditions, copies no evidence, checks no pod and creates no directory. It refuses with code `2` when the namespace holds no fleet either. A route needs a Job on each node to observe, so `status` reports each fabric route `not observed`; the controller observes them on every pass. A stalled fleet exits as `run` would: `2` for a refused input, even when the run record still holds a failed stage from an earlier pass, and `1` for a failed check.
- `down` sets `spec.stopped` and waits for the fleet's `Stopped` condition, within `--timeout`. With `--delete` it then deletes the fleet, in the background, and the garbage collector removes what the controller made. It prints each process the run started as `stopped` only once the fleet reports `Stopped`; a process whose stop it did not see prints `not confirmed stopped`, with `stopped: false` in the JSON data and `ran` saying whether its pod ran until then. A fleet that has not stopped within `--timeout` is not deleted, and `down` exits with code `4`. The volumes stay either way, and `run` starts a stopped fleet again.

A fleet whose `spec` another field manager owns, such as Helm, Argo CD or Flux, is followed and never written: `run` prints a note and follows it, and `down` refuses it with code `2`. Set `spec.stopped` through that tool instead. An apply, or `plan`'s dry run of it, that meets a field another manager took in the meantime exits with code `4` and error code `apply_conflict`, and its `context.fields` lists each field and manager.

The run directory belongs to the workstation and keeps the owner and mode checks above. `kubernetes-fleet.json` names the fleet it follows by uid, and the subcommands refuse a fleet with another uid, such as one deleted and made again: start a new run directory for it. Beside it, the directory mirrors the controller's run directory: `run.json` and the evidence of every stage attempt that has ended. An attempt still running arrives once it ends, and `kubernetes-export.json` keeps which attempts the directory holds whole.

The mirror arrives through export Jobs, never `exec`, and the workstation never creates one. It sets the fleet's `narwhal.example.com/export-request` annotation to a nonce and the attempts it holds; the controller creates the export Job from its own image, user and group, and names the Job under that nonce in `status.exports`. The Job has no ServiceAccount token and mounts, read-only, only `run.json` and the attempt directories asked for, so the salt that keys the run record's digests and the key check's salt and HMACs never reach it. Once the Job's pod succeeds, the controller reads the pod's log itself and adds the pod's name and the log's SHA-256 and size to the answer. The workstation reads that pod's log, imports nothing unless its digest matches, and checks each file against the manifest at its end, so a truncated or altered log writes nothing, and a copied file never replaces evidence the directory already holds. A log stays under 8 MiB, below the kubelet's 10 MiB log rotation, and the next Job carries the rest. The controller runs one export Job per fleet at a time and takes one request every 5 seconds. A request that arrives while another export Job runs is answered `an export is running; retry`, and the workstation asks again under a new nonce for up to the Job's 300-second limit. Only an export Job that an answer in `status.exports` names counts as running. The controller deletes any other Job that carries the export label and the fleet as its owner, since anyone who may create Jobs can make one. The controller deletes the Job of each answer that drops out of `status.exports`. A file too large for one log stays in the cluster, and the command result names it.

The workstation's identity needs the chart's `<release>-fleet-editor` Role and the Role `narwhal-workstation-pods`. Write this to `config/workstation-role.yaml` and create it with `kubectl apply --namespace <namespace> -f config/workstation-role.yaml`:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: narwhal-workstation-pods
rules:
  - apiGroups: [""]
    resources: [pods]
    verbs: [get]
  - apiGroups: [""]
    resources: [pods/log]
    verbs: [get]
```

Of the fleet-editor Role, it uses `get`, `create`, `patch` and `delete` on `narwhalfleets`. The Role above lets it read the export Job's pod the controller names and its log, and the engine, sidecar and router pods for the live checks of `plan` and `status`. Together they grant no verb on Jobs, Secrets, RBAC, `pods/exec` or the fleet's status, so the identity cannot start a pod of its own. Editing the fleet is still a lot of power: the fleet chooses the engine image, which receives the engine API key, and names the Secrets the engines and routers read, so whoever can edit it can read any Secret of the namespace. The controller and the namespace's admission policy bound the rest, as [Security and access](../deploy/Kubernetes.md#security-and-access) describes.

To give the workstation a ServiceAccount as that identity, bind both Roles to the account and put a token for it in the workstation's kubeconfig:

```bash
kubectl create serviceaccount <account> --namespace <namespace>
kubectl create rolebinding <account>-fleet --namespace <namespace> \
  --role <release>-fleet-editor --serviceaccount <namespace>:<account>
kubectl create rolebinding <account>-pods --namespace <namespace> \
  --role narwhal-workstation-pods --serviceaccount <namespace>:<account>
kubectl create token <account> --namespace <namespace> --duration 8h
```

Write the token into a kubeconfig of its own, with the cluster's API server and CA, and point `KUBECONFIG` at it:

```bash
kubectl config set-cluster <cluster> --server https://<api server>:6443 \
  --certificate-authority <ca.crt> --embed-certs --kubeconfig ws.kubeconfig
kubectl config set-credentials <account> --token <token> --kubeconfig ws.kubeconfig
kubectl config set-context <account> --cluster <cluster> --user <account> \
  --namespace <namespace> --kubeconfig ws.kubeconfig
kubectl config use-context <account> --kubeconfig ws.kubeconfig
export KUBECONFIG=$PWD/ws.kubeconfig
```

The API server may give the token a shorter life than `--duration` asks for. Create a new one when it expires.

This identity cannot run `kubectl port-forward`, which the [Kubernetes walkthrough](../deploy/getting-started/Kubernetes-One-Node.md#applying-and-following-the-fleet) uses to reach Grafana, Prometheus and HAProxy: it fails with `cannot get resource "services"`. Open the forwards with another kubeconfig, or bind a Role such as this one to whoever opens them, as above:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: narwhal-port-forward
rules:
  - apiGroups: [""]
    resources: [services]
    verbs: [get]
  - apiGroups: [""]
    resources: [pods]
    verbs: [get, list]
  - apiGroups: [""]
    resources: [pods/portforward]
    verbs: [get, create]
```

`kubectl port-forward svc/<service>` gets the Service, lists its pods and opens the forward to one of them. The Role reads no Secret. A forward skips the NetworkPolicy, and the kubelet connects it to the port on the pod's loopback address, so it reaches whatever a pod in the namespace serves there. The routers listen only on the pod's own address, so a forward to a router pod is refused with `connect: connection refused`. An engine pod runs on its node's host network, so a forward to it reaches what listens on the node's loopback address. [Needs verification: a forward to a host-network engine pod] Keep this Role apart from the workstation's, and give it only to people who may reach those.

## Host keys and time limits

Every connection checks the host's key against `spec.ssh.knownHosts` alone, with OpenSSH `StrictHostKeyChecking=yes`, before it authenticates, whatever your SSH config sets. `narwhal deploy` never adds or replaces a key in that file. A host whose key is missing from the file or differs from it fails with `<host-id>: blocked at <operation>: the host key differs from the spec.ssh.knownHosts file or is missing from it`. [Known-hosts handling](../configuration/04-Deployment-Inputs.md#known-hosts-handling) lists the options that override your SSH config, and [Jump host](../configuration/04-Deployment-Inputs.md#jump-host) how to reach the hosts through one.

Key authentication runs with OpenSSH `BatchMode=yes`, so a key that needs a passphrase fails instead of prompting. Add it to your SSH agent first. `shell` can prompt. Password authentication passes the password to OpenSSH through a private askpass helper and a FIFO, never a file. Every connection needs OpenSSH 8.5 or later.

Each remote command runs under the time limit of its stage:

| Stage | Remote commands | Limit |
| --- | --- | --- |
| `access` | The login check of `discover` and `access` | 60 s |
| `model` | Each engine host's check, copy and hash of the checkpoint, and each live read of its file status | 21,600 s |
| `discover` | GPU and image inspection, checkpoint hashing | 3,600 s |
| `install` | File checks, file transfers and the wheel installation | 1,800 s |
| `transfer-measure` | Each engine's handoff measurement | 900 s |
| `fabric-budget` | Copying each representative's budget sources | 300 s |
| `fabric-edge` | Each tool, route, GID and port check, and each server start, client run and server stop | 300 s |
| `engine-inspect`, `engine-prepare`, `engine-probe`, `fleet-limits`, `sidecar-start`, `sidecar-verify`, `finalize-fleet`, `load-balancer`, `down` | Each host step of the stage | 300 s |
| `lease-check` | Each lease operation on a router host | 120 s |
| `engine-check`, `engine-start` | The image and checkpoint check, or the start and its wait for `/health` | 1,800 s |
| `cache-capture`, `router-start`, `monitoring` | The cache layout capture, the router start and its checks, or the monitoring start | 600 s |
| `fleet-inventory` | Reading the installed fleet and role environment | 60 s |
| `attest-capture` | The attestation capture and publication | 900 s |
| `preflight` | `narwhal-check` | 3,600 s |
| `profile`, `calibrate` | `narwhal-profile`, or the first-token calibration | 7,200 s |
| `trial` | Each load client run, router journal read and the KV ring | 3,600 s |

`spec.timeouts.stages.<stage>` sets the limit of one stage, by its name, as in `fabric-edge`, and `spec.timeouts.defaultSeconds` sets the limit of every stage, in seconds. For example, a checkpoint that takes longer than an hour to hash on an engine host needs:

```yaml
spec:
  timeouts:
    stages:
      discover: 7200
```

The host runs each command under coreutils `timeout`, which sends SIGTERM to the command and every process it started at the limit, and SIGKILL 5 seconds later to a command that ignores SIGTERM. The host's shell then sends SIGKILL to that process group itself, because the uutils `timeout` of Ubuntu 25.10 and later never does. Both count as exceeding the limit. A host without `timeout` fails with `the host lacks the coreutils timeout command`. When the host has not answered 30 seconds after the limit, the workstation kills its `ssh`. The error names the host, the operation, the limit and the host's log, as in `node-2: hash checkpoint files exceeded the 3600s discover time limit; inspect runs/discovery/first-deploy/logs/node-2.log`. A run stage past its limit is recorded as `timeout`.

OpenSSH does not signal a command that has no terminal when its client dies. When you stop `discover` or `run` with Ctrl+C or SIGTERM, or a host does not answer, the workstation opens a second connection to every host whose command was still running, all at once, and stops each command the same way within 30 seconds. Each host command records the process ID of its `timeout` under `~/.cache/narwhal-commands/` on the host while it runs, at mode 0600, and the host's shell uses that record for the SIGKILL at the limit. A host where that directory cannot be created or written refuses every command before it runs, with `cannot create $HOME/.cache/narwhal-commands to record the command; make it writable`. So does a host where the directory is a symbolic link or belongs to another user, and one where other users can write to it, with `$HOME/.cache/narwhal-commands is writable by other users; run chmod go-w on it`. OpenSSH gives up on a connection after 30 seconds. `shell` and `tunnel` run until you leave them.

Each host's log holds the scripts that ran there, their exit status or time limit, and their output, at mode 0600. The log directory is `logs/` in the discovery output, the package directory or the `transfer-measure` or `fabric` output, `logs/` in each stage attempt of `run`, `live/` in the run directory for the checks of `run`, `status` and `down`, or `runs/access-<id>/` for `access`, `plan`, `tunnel`, and `shell` without `--run`. [Where each process logs](../Deploy.md#where-each-process-logs) lists the logs of the engines, sidecars, routers, HAProxy and monitoring that a run leaves running.

## Fabric qualification

`transfer-measure` reads `spec.fabric.workload.promptTokens` and the package. It refuses with exit code `2` before it reaches a host when the input is missing, when no engine of the package measures its handoffs, or when an engine has no other engine with its image, model configuration, accelerator, TP size, GPU visibility variable, runtime settings and transport to decode them. It writes `<out>/<role>/` with `before.prom`, `after.prom` and `transfer.json` for each engine, `transfer-measure.json` with each engine's decode peer, record SHA-256 and payload per handoff, and `logs/`. With `--format json`, the result's `data` holds `out` and the contents of `transfer-measure.json`.

`fabric` reads the [fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) and the package, and refuses with exit code `2` before it reaches a host when an input is missing or invalid, when the groups do not cover every engine role once, when a representative's `--engine-run` or `--transfer-record` is missing, or its `transfer.json` measured another prompt length or does not match the metric snapshots beside it, when a `ucx_rdma` engine names other than one HCA port, or when a `ucx_tcp` engine sends KV through another interface than its fabric interface, `spec.engines.fabricInterface` or its own in `spec.engines.nodes`. It then runs the `fabric-budget` and `fabric-edge` stages of the [stage graph](../Deploy.md#rerunning-after-a-change) and writes each instance's evidence to `<out>/<stage>/<instance>/`, as [Qualify the transfer fabric](../deploy/04-Qualify-Fabric.md) describes:

| Path | Contents |
| --- | --- |
| `fabric-budget/<role>/` | `budget.json` of the group that `<role>` represents, and the sources it was sized from |
| `fabric-edge/<source-host>-to-<destination-host>/<sample>/` | The route, GID, link, sample and evidence files of each directed sample |
| `fabric.json` | The input digests, budgets and every sample's verdicts |
| `logs/<host-id>.log` | The scripts that ran on each host and their output |

Text mode prints one line per stage instance and sample, such as `fabric-edge node-1-to-node-2 engine-1-to-engine-2: measured 96.950 Gbit/s; engine-1 needs 0.016; passed`. A stopped stage writes `narwhal: deploy fabric: <instance>: <cause>`, for example `narwhal: deploy fabric: node-1-to-node-2 engine-1-to-engine-2: the route from 192.0.2.12 to 192.0.2.11 on node-2 leaves through eth1, not NARWHAL_FABRIC_INTERFACE eth0`. With `--format json`, the result's `data` holds `out` and the contents of `fabric.json`.

## Output and exit codes

In text mode, stdout carries progress lines, and a failure writes one stderr line, `narwhal: deploy <subcommand>: <cause>`.

| Outcome | Exit code |
| --- | :--: |
| Success | `0` |
| `plan`'s first-token estimate cannot fit `NARWHAL_TTFT_S`, a remote command fails or exceeds its time limit, a fabric check fails, a fabric sample is below a role's budget, a stage's check rejects it, a host cannot run units for `plan`, `status` finds the last run stopped at a failed or timed-out stage, or another operating-system error | `1` |
| Invalid arguments, inventory, environment, package or discovery inputs, an output that already exists, or a fleet the API server or the controller refuses | `2` |
| `status` finds a recorded process gone or changed, or a route changed | `3` |
| A stage of `run` fails without a verdict or exceeds its time limit, another runner holds the run for `run` or `down`, an apply or `plan`'s dry run meets another field manager's field, or `run` or `down` follows a cluster's fleet past `--timeout` | `4` |
| `run` or `tunnel` stopped with Ctrl+C | `130` |
| `tunnel` stopped with SIGTERM or SIGHUP | `143` or `129` |

With `--target local`, a failed `verify` stage exits `1` and any other failed stage `4`. `plan` exits `1`, and `run` `2`, when the fleet file's settings differ from a fleet that is up. `status` exits `1` while the last run stopped at a failed stage and its processes still run, and `3` for another `degraded` fleet.

With `--format json`, `plan`, `run`, `status`, `down`, `discover`, `access`, `package`, `install`, `transfer-measure`, `cache-groups` and `fabric` print a [versioned command result](../Command-Results.md). A stage of `run` that fails exits with status `failed_gate` and code `1` when its host command exited 1, the command result contract's rejected gate, or its check rejected it. Any other stage failure exits with status `error` and code `4`, and a stage past its time limit with error code `stage_timeout`. The error carries the stage instance, and its `context` holds the host, exit status and log, the run record status and the `recovery` URL. Each missing or malformed input is one `invalid_input` error. A failed or timed-out remote command, or a failed fabric check, exits with code `4`. Its error carries the stage, and its `context` names the host, the operation and the log, or the fabric stage instance and host. A fabric sample below a role's budget exits with code `1` and status `failed_gate`, and its `context` names the instance, the role and both rates. `status` after a run that stopped at a failed or timed-out stage exits with code `1` and status `failed_gate`, with one `failed_gate` error for each such stage that carries the stage instance and, in its `context`, the `recovery` URL. `shell` and `tunnel` are interactive, and refuse `--format json` with exit code `2`.

## Options

`--format` applies to every subcommand except `shell`, `tunnel` and `convert-env`, `--fleet` to every subcommand except `init`, `cache-groups` and `convert-env`, optional for `status` and `down` with `--target kubernetes`, `--config` to every subcommand except `init`, `plan`, `run`, `status`, `down` and `convert-env`, `--target` to `init`, `plan`, `run`, `status`, `down` and `convert-env`, `--model` to `init` and `plan`, `--engine-key`, `--backend`, `--transport`, `--known-hosts` and `--jump` to `init`, `--namespace` to `init`, and to `status` and `down` with `--target kubernetes`, `--secrets` to `convert-env`, `--timeout` to `run` and `down` with `--target kubernetes`, `--delete` to `down` with `--target kubernetes` or `local`, `--template`, `--engine-count`, `--port-base` and `--accelerator` to `init --target local`, `--alongside` to `run --target local`, and `--hosts` to every subcommand except `plan`, `run`, `status`, `down`, `discover`, `cache-groups` and `convert-env`. `--out` applies to `init`, `discover`, `package`, `transfer-measure`, `cache-groups` and `fabric`, `--run` to `plan`, `run`, `status`, `down`, `init --target local`, `install`, `transfer-measure`, `cache-groups`, `fabric` and `shell`, `--until`, `--trial` and `--reuse-from` to `plan` and `run`, `--cache-layout` and `--transfer-record` to `cache-groups`, `--groups` and `--retained` to `fabric`, `--host` to `install`, `--role` to `install`, `shell` and `tunnel`, and `--forward` and `--remote-address` to `tunnel`.

| Option | Default | Description | Valid values |
| --- | --- | --- | --- |
| `--format` | `text` | Output format, either `text` or `json` for [versioned command results](../Command-Results.md). | |
| `--fleet` | Required, except for `status` and `down` with `--target kubernetes`; `fleet.yaml` in the run directory with `--target local` | The fleet file, a NarwhalFleet manifest in YAML, such as `init` or `convert-env` writes. On Kubernetes, `status` and `down` read the fleet from the cluster instead. | A file with `apiVersion` and `kind`, not an `.env` |
| `--config` | `config` | The directory of the files `discover` writes: `hosts.local.json`, `fleet.json`, `engine-launch.local.json` and `deployment.env`. | |
| `--secrets` | None | For `convert-env`, a new file to write the `.env`'s secrets to, at mode 0600. The fleet file names it in `spec.ssh.secretsFile`. | A path that does not exist |
| `--hosts` | `hosts.local.json` in `--config`; required for `init --target ssh`; for `init --target kubernetes`, every Ready, schedulable node with a GPU resource | Host inventory. For `init`, comma-separated: each engine host's SSH destination with `--target ssh`, the nodes to run engines on with `--target kubernetes`. Repeatable. | For `init`, SSH destinations such as `deploy@host-a`, or nodes of the cluster |
| `--known-hosts` | Required for `init --target ssh` | For `init`, the known-hosts file whose keys the hosts must present, written as `spec.ssh.knownHosts`. | An existing file |
| `--jump` | None | For `init --target ssh`, the jump host to reach the hosts through, written as `spec.ssh.jump`. | An SSH destination |
| `--model` | None | The model directory, or its `config.json`, on the workstation, or for `init --target ssh` on the engine hosts. `init` reads the context from it and names the served model after the directory. For `init`, also a `hf://` or `s3://` source, which it writes as `spec.engines.model.fetch.source` and checks as the `model` stage does, reading no configuration from it. `plan` estimates the first-token budget from it; without it, `plan` makes no estimate and says so. | A directory with `config.json`, or a JSON file |
| `--engine-key` | Off | For `init`, also generate an engine API key: `engineKey` in the secrets file on SSH hosts, or the Secret `engine-key-v1`, which `spec.engines.apiKeySecret` names, on Kubernetes. | |
| `--backend` | The launch policy's own | For `init`, the engine backend, such as `sglang`, which it writes as the launch entry `NARWHAL_ENGINE_BACKEND` and derives the context and calibration lengths for. | A backend name |
| `--transport` | None written: `discover` derives the transport | For `init`, how the engines send KV, which it writes as the launch entry `NARWHAL_TRANSFER_TRANSPORT`. With `ucx_tcp` it caps the context at 8,192 tokens. | `ucx_tcp` or `ucx_rdma` |
| `--namespace` | For `init`, a `CHANGE-ME` placeholder; for `status` and `down`, the namespace the run directory follows | For `init`, the namespace the fleet runs in, which the file's `metadata.namespace` and its Secrets name. For `status` and `down` with `--target kubernetes` and no `--fleet`, the namespace whose fleet to follow. | A DNS label |
| `--out` | Required, except for `init --target local` | For `init`, the fleet file to write, with its Secrets file beside it. For `discover`, `package`, `transfer-measure` and `fabric`, a new directory for the discovery output, the package, the handoff measurements or the fabric evidence, created at mode 0700. For `cache-groups`, the directory for `cache-groups.json`, created at mode 0700 when absent. | For `cache-groups`, a directory without `cache-groups.json`; otherwise a path that does not exist |
| `--cache-layout` | None | `ROLE=PATH`: the `cache-layout.json` that `narwhal-engine capture-cache` wrote for the role. Repeatable, once for each engine that captures its cache layout. | An `engine-<n>` role of the launch records |
| `--transfer-record` | None | `ROLE=PATH`: the `transfer.json` that `transfer-measure` wrote for the role, with `before.prom` and `after.prom` beside it. Repeatable, once for each engine whose handoffs are measured. | An `engine-<n>` role of the launch records |
| `--run` | Required for every subcommand that takes it except `shell`, none for `shell`; `runs/dev` with `--target local` | For `plan`, `run`, `status` and `down`, the run directory that holds the run record; `run` creates it at mode 0700, and `run`, `status` and `down` refuse one another user owns or may enter. For the others, the package directory that `package` wrote. `transfer-measure`, `cache-groups` and `fabric` read the engines' packaged launch records from it, and `transfer-measure` and `fabric` their role files. With `--target local`, also for `init`: the run directory that `init` writes `fleet.yaml` and the downloads into. | |
| `--target` | `ssh`; required for `init` | For `init`, `ssh`, the hosts it inspects, `kubernetes`, the cluster whose nodes it reads, or `local`, this workstation. Where `plan`, `run`, `status` and `down` run the fleet: on SSH hosts, on a Kubernetes cluster, whose `NarwhalFleet` they apply and follow, or on this workstation. A run directory keeps the target it started with. For `convert-env`, the target whose fleet to write. | `ssh`, `kubernetes` or `local`; `convert-env` takes `ssh` or `kubernetes` |
| `--timeout` | `86400` for `run`, `900` for `down` | Seconds `run` follows the fleet until it is ready or stalled, or `down` waits for it to stop. The controller keeps working once it passes. | A positive number |
| `--delete` | Off | `down` deletes the `NarwhalFleet` once it has stopped, or with `--target local` the run directory with its downloads and logs. With `--target local`, `down` refuses a directory whose `fleet.yaml` sets no `spec.local` or names another target's fields, and one that no run has prepared and that holds anything besides the `fleet.yaml` and `assets` that `init` wrote and the `lifecycle.lock` a failed first run leaves. It deletes nothing then and names what it found. | |
| `--until` | `monitoring`, `trial` with `--trial`, or `router-start` with `--target kubernetes` | The last stage `plan` decides or `run` runs. | A stage of the [stage table](../Deploy.md#rerunning-after-a-change) up to `trial`, which needs `--trial` |
| `--trial` | None | A `narwhal.capacity-trial` file with the [capacity trial](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial)'s workload, rates and thresholds. Its SHA-256 is the run's `trial` input. | A readable file, on the `ssh` target |
| `--reuse-from` | None | The earlier run whose `profile` and `calibrate` evidence to copy while every input they depend on matches. It is only read. With `--target kubernetes`, it sets the fleet's [`spec.reuseFrom`](../deploy/Kubernetes.md#reusing-an-earlier-fleets-evidence). | A run directory this user owns at mode 0700 other than `--run`, or with `--target kubernetes` a fleet UID from `status.previousRuns` |
| `--release` | `spec.release.version` | For `plan` and `run`, the release whose [release manifest](../deploy/Kubernetes.md#the-release-manifest) to read from its GitHub release over HTTPS. It must equal `spec.release.version`. Excludes `--release-manifest`. | `MAJOR.MINOR.PATCH` |
| `--release-manifest` | None: the GitHub release's | For `plan` and `run`, a copy of `narwhal-release-manifest.json` to read instead, for an air-gapped or pre-release deploy. Its SHA-256 must equal `spec.release.manifestSha256`. | A readable file |
| `--template` | `direct-ernie45-03b-v1.json` | For `init --target local`, the dev template: an installed template's file name, or a template file's path. `init` writes it as `spec.local.template` with its SHA-256. | An installed template, or a `narwhal.dev-template` file |
| `--engine-count` | The template's | For `init --target local`, engines, written as `spec.local.engineCount`. | 2 to 8 |
| `--port-base` | The template's | For `init --target local`, the router's port, written as `spec.local.portBase`. | As the [field](Dev.md#ports) |
| `--accelerator` | `auto` | For `init --target local` and a template whose engines start directly, the engine build to download, written as `spec.local.accelerator`. | `auto`, `none` for the CPU, or a build the template pins |
| `--alongside` | Off | For `run --target local`, starts this fleet while another local fleet is up. Each fleet takes its own memory. | |
| `--groups` | Required | The `cache-groups.json` that `cache-groups` derived from the same package. `fabric` takes each group and its representative from it, and sizes each budget from the cache layout or transfer record the groups were derived from. | A file whose packaged launch digests and geometry-source digests still match |
| `--retained` | None | Earlier `fabric` output whose samples to reuse while their link records hold. | A directory with `fabric.json` |
| `--host` | Every inventory host | Host to install, by inventory ID. Repeatable. Excludes `--role`. | An inventory host ID |
| `--role` | Every inventory host for `install`, required for `shell`, `router` for `tunnel` | For `install`, the role whose host to install, with its colocated roles. Repeatable. Excludes `--host`. For `shell` and `tunnel`, the role whose host to open. | `router` or `engine-<n>` from the inventory |
| `--forward` | Required | `LOCAL_PORT:REMOTE_PORT`. Forwards workstation `127.0.0.1:LOCAL_PORT` to `REMOTE_PORT` on `--remote-address` at the host. Repeatable. | Ports 1 to 65535, a distinct local port per forward |
| `--remote-address` | `127.0.0.1` | Address that the forwarded ports listen on at the host. | An IPv4 or IPv6 address |
