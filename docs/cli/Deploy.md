---
description: Subcommands, options, host-key checks, time limits and exit codes of narwhal deploy on SSH hosts and Kubernetes.
---

# `narwhal deploy`

`narwhal deploy` [deploys a fleet](../Deploy.md) to SSH hosts. `run` runs every stage from host access to a ready router pair behind HAProxy with the monitoring stack running, and with `--trial` the capacity trial after it, and resumes at the stage that failed. Every subcommand but `init` and `cache-groups` reads the fleet from the [NarwhalFleet](../deploy/NarwhalFleet.md) file that `--fleet` names, `narwhal-fleet.yaml` by default. `init` writes that file from the SSH hosts, as [Writing the fleet with init](#writing-the-fleet-with-init) describes. Run each subcommand from the directory that holds the file, since relative paths in it are relative to that directory:

```bash
narwhal deploy init --hosts deploy@<host-a>,deploy@<host-b> --known-hosts ssh.known_hosts \
  --model /srv/models/<model> --engine-key
narwhal deploy plan
narwhal deploy run
narwhal deploy run --trial capacity-trial.json
narwhal deploy run --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
narwhal deploy status
narwhal deploy down
```

`plan`, `run`, `status` and `down` keep the run in `.narwhal/runs/<fleet name>`, after `spec.ssh.monitoring.fleetName`, unless `--run` names another directory. A Kubernetes fleet needs no `init`: the controller derives the nodes and generates the Secrets, so start from a [reference layout](../deploy/getting-started/Kubernetes.md#writing-the-fleet) and check it with `plan`:

```bash
narwhal deploy plan --target kubernetes
```

With `--target kubernetes`, `plan`, `run`, `status` and `down` work on the namespace's `NarwhalFleet` instead: the fleet controller in the cluster runs the graph, and the workstation applies the same file, follows its status and copies the evidence back, as [On a Kubernetes cluster](#on-a-kubernetes-cluster) describes and [Applying the fleet](../deploy/Kubernetes.md#applying-the-fleet) walks through. With `--target local`, `init`, `plan`, `run`, `status` and `down` run a development fleet on this workstation from a dev template, with `--run` defaulting to `runs/dev` and `--fleet` to the `fleet.yaml` that `init` writes there, as [`narwhal dev`](Dev.md#running-the-fleet) describes. The other subcommands work on SSH hosts only.

## The fleet file

`--fleet` takes a NarwhalFleet manifest in YAML or JSON. On SSH hosts it needs `spec.ssh`, which names the hosts, the routers and a secrets file, and `spec.release`, the release whose images the hosts run. `narwhal deploy` refuses a secrets file that is not a regular file you own, or that other users can read or write: keep it at mode 0600. The [NarwhalFleet reference](../deploy/NarwhalFleet.md) lists every field, the target that reads it and its default.

`narwhal deploy` reads no `.env` and no deployment variable from the environment. This is a breaking change from 0.13.0:

- A `--fleet` that holds `NAME=value` lines is refused with exit code `2` and error code `invalid_input`. The first error names `init`, which writes a fleet file from the hosts, and each further error names one variable and the field that replaces it, such as `NARWHAL_TTFT_S is retired: set spec.slo.ttftS`.
- `plan` and `run` refuse, the same way, an environment that still sets a deployment variable. Unset them before you run either.
- The environment keeps only what the workstation itself uses: `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBECTL` and `NARWHAL_KUBERNETES_STATE_CLAIM` for reaching a cluster, `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS` and `NARWHAL_STAGE_KILL_GRACE_SECONDS` for the stage runner, and the `NARWHAL_TRIAL_` variables of the measurement pages.

The other subcommands run one stage, or one gate's stages, alone: discovery, the access check, SGLang handoff measurement, the cache-equivalence groups and fabric qualification. They also open role shells and port tunnels. `transfer-measure`, `cache-groups`, `fabric` and `shell --run` work from a run directory whose `roles` stage passed, which holds every host's role files:

```bash
narwhal deploy discover --fleet narwhal-fleet.yaml --out runs/discovery/first-fleet
narwhal deploy access --fleet narwhal-fleet.yaml
narwhal deploy transfer-measure --fleet narwhal-fleet.yaml --run .narwhal/runs/first-fleet \
  --out runs/transfer-measure/first-fleet
narwhal deploy cache-groups --run .narwhal/runs/first-fleet --out runs/cache-groups/first-fleet \
  --cache-layout engine-1=runs/cache-layouts/engine-1.json --cache-layout engine-2=runs/cache-layouts/engine-2.json
narwhal deploy fabric --fleet narwhal-fleet.yaml --run .narwhal/runs/first-fleet \
  --groups runs/cache-groups/first-fleet/cache-groups.json --out runs/fabric/first-fleet
narwhal deploy shell --fleet narwhal-fleet.yaml --run .narwhal/runs/first-fleet --role router
narwhal deploy tunnel --forward 19090:9090 --forward 13000:3000
```

`discover`, `access` and `shell` without `--run` read the files `discover` writes from the directory `--config` names, `config` by default: `hosts.local.json`, `fleet.json` and `engine-launch.local.json`, and the variables `discover` derived from `deployment.env` there, so you no longer source it. `tunnel` without `--hosts` reads the hosts from the run directory's record instead, `.narwhal/runs/<fleet name>` by default, when it holds one.

| Subcommand | Operation | Procedure |
| --- | --- | --- |
| `init` | Pulls the release's host image on each SSH host and inspects the host from it, reads the model's `config.json` and checkpoint digest there, or fetches a `hf://` or `s3://` model once, and writes a commented `NarwhalFleet` that `plan` accepts as written, with each value's source, and a new router token, and engine key with `--engine-key`, in the secrets file beside it. Prints each value, and no secret. | [Writing the fleet with init](#writing-the-fleet-with-init) |
| `plan` | Checks every input and the `--trial` file, then [each host](#what-plan-checks-on-each-host): its Docker daemon, the fleet's ports and listen addresses, the checkpoint directory, the engine image and the GPUs. It then prints each stage instance up to `--until` with whether `run` would run it, and why. Runs no stage and pulls no image. | [Running the stage graph](#running-the-stage-graph) |
| `run` | On SSH hosts with no fleet file, writes it from `--hosts`, `--known-hosts` and `--model`, as `init` does. Checks each host as `plan` does, then runs every stage up to `--until`, skipping each stage whose recorded result still holds, and stops at the first stage that fails. | [Running the stage graph](#running-the-stage-graph) |
| `status` | Prints each stage's state, attempt and evidence directory from the run record, with the recovery section of a failed stage, and the SLO targets in the routers' fleet with their origin, then checks each engine, sidecar, router and fabric route the run recorded. | [Running the stage graph](#running-the-stage-graph) |
| `down` | Stops the monitoring containers, HAProxy, the routers, the witness, the sidecars and the engine containers the run started, in that order. A recorded monitoring or HAProxy container goes whether it runs or not, so one that exited or restarted is not left behind. `down` then removes what a start left without a record, running or not: on each host, every container named `narwhal-<run-id>-<name>` whose `io.narwhal.run` label holds the run ID, the monitoring containers that Compose started from the run's deployment directory, once the run has reached `monitoring`, and every other engine container that a launch directory of the run started, found by the launch directory's ownership label. So `down` also stops a router, sidecar, load balancer, monitoring stack or engine whose start failed or was interrupted before the run recorded it. A recorded process whose host the fleet file no longer names is looked for on every host of the fleet, which finds it on a renamed host, and is reported as not found when none holds it. | [Running the stage graph](#running-the-stage-graph) |
| `discover` | Logs in to every host of `spec.ssh.hosts` that an engine, router or load balancer runs on, inspects the GPUs, the engine image and the checkpoint on each engine host, checks each checkpoint against `spec.engines.model.treeSha256`, and writes the host inventory, launch records, fleet and `deployment.env`. | [Running discovery and access checks](../deploy/01-Discover.md#running-discovery-and-access-checks) |
| `access` | Checks the inventory, then logs in once to each host and records its `hostname` output. Prints each host ID with its roles. | [Running discovery and access checks](../deploy/01-Discover.md#running-discovery-and-access-checks) |
| `transfer-measure` | Measures eight KV handoffs from every engine whose backend sizes its fabric budget from them, on SGLang, to the next engine role with the same launch inputs, and writes each engine's `transfer.json`. | [Measuring KV handoffs](../deploy/04-Qualify-Fabric.md#measuring-kv-handoffs) |
| `cache-groups` | Groups the engine roles of the launch records in `engine-launch.local.json` under `--config`, by their discovered image and model configuration, their allocation, runtime and transport, and each engine's captured cache layout or measured KV handoff, and writes `cache-groups.json`. Prints each group's ID, representative and roles. | [Deriving cache-equivalence groups](../deploy/03-Validate-Engines.md#deriving-cache-equivalence-groups) |
| `fabric` | Sizes each cache group's KV budget, then checks the tools, routes, test port and RDMA GID entries of every directed edge between engine hosts and measures it with `iperf3` or `ib_write_bw`, or reuses a retained sample whose link record is unchanged, against the budget of every source role. | [Qualify the transfer fabric](../deploy/04-Qualify-Fabric.md) |
| `shell` | Opens an interactive login shell on a role's host. With `--run`, the shell runs in the host image instead, in the run's deployment directory with the role environment loaded. | [Opening a role shell](../deploy/02-Install.md#opening-a-role-shell) |
| `tunnel` | Forwards workstation loopback ports to a role's host, which the run directory's record names, or `--hosts` or the inventory in `--config` when no run recorded one, until you press Ctrl+C or send it SIGTERM or SIGHUP, which close its forwards. | [Tunnelling router, Prometheus, and Grafana to the workstation](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) |

`access` and `shell` read the inventory that discovery writes, `tunnel` the one `--hosts` names, and `transfer-measure`, `fabric`, `shell --run` and `tunnel` without `--hosts` the inventory of the run directory's `discover`. `plan`, `run`, `status` and `down` derive the hosts from `spec.ssh.hosts` and the hosts the engines and routers name, as `discover` does. [Host inventory and SSH trust](../configuration/04-Deployment-Inputs.md#host-inventory-and-ssh-trust) describes it.

## Running the stage graph

`run` keeps a [run record](../telemetry/06-Deployment-Runs.md), `run.json`, in the directory `--run` names, and writes each stage attempt to `stages/<stage>/<instance>/attempt-<n>/` beside it. On a host, the attempt works in `runs/deploy/<run-id>/stages/<stage>/<instance>/attempt-<n>/` under the deployment directory, and its files come back to the workstation attempt. The [stage table](../Deploy.md#rerunning-after-a-change) lists what reruns each stage.

### A first run

On SSH hosts with no fleet file yet, `run` takes the options of `init` and does the whole deployment:

```bash
narwhal deploy run --hosts deploy@<host-a>,deploy@<host-b> --known-hosts ssh.known_hosts --model /srv/models/<model> --engine-key
```

It writes `narwhal-fleet.yaml` and its secrets file as [`init`](#writing-the-fleet-with-init) does, makes the host checks of `plan`, and runs the stages. In a terminal it names the step under way while it pulls the host image, inspects the hosts and hashes the checkpoint, then prints the fleet in a few lines: its hosts and GPUs, the engines and how they send KV, the model, the engine image, the router's address and where the secrets are. Each value's source is a comment in the file. Outside a terminal it prints every value with its source, as `init` does.

`--gpus-per-engine N` gives each engine `N` GPUs: every host runs as many engines as its GPUs hold, and the fleet names each one in `spec.engines.nodes`. `N` must divide each host's GPUs, since the engines of a host share its GPUs equally.

With a fleet file present, `run` deploys it as written and refuses these options with exit code `2`. A later `narwhal deploy run` with no options resumes or redeploys the fleet.

`init` and `run` warn when the router's address is a public one, which `init` takes from the default route of engine 1's host. Set `spec.ssh.router.url` to an address of another interface to serve there. `plan` and later runs note it too.

Before its first stage, `run` makes [the checks `plan` makes on each host](#what-plan-checks-on-each-host) and the first-token estimate. It stops there with exit code `1` on a problem, so a run that skipped `plan` does not fail minutes in.

`plan` and `run` check every input before they reach a host, and exit with code `2` naming the field of each one that is missing or malformed: the discovery, fabric and release inputs and the [deployment run inputs](../configuration/04-Deployment-Inputs.md#deployment-run-inputs). `plan` then [checks each host](#what-plan-checks-on-each-host), and exits with code `1` naming each host that fails a check and what to change. It estimates from the model's `config.json`, the one `--model` names or else the one on engine 1's host, whether preflight's first-token budget can fit `spec.slo.ttftS`, as [Estimating the budget before the run](../deploy/06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) describes. For a fleet that leaves the engines' GPUs or transport to `discover`, it prices the topology that its inspection of the engine hosts derives. A fleet that names them all is estimated from a `--model` copy before any host is reached. `plan` exits with code `1` and status `failed_gate` when the budget cannot fit, naming the term that does not fit and the longest calibration length that would, and the error's `context` holds the terms. A close estimate prints a warning, and every estimate is in the result's `data.estimate`, with the GPUs and transport it priced in `gpus` and `transport`. It reads the run record without writing it and checks the recorded processes and routes read-only. A stage after one that would rerun shows `runs after <stage>, whose output changed` when that stage's files would change, and `runs after <stage> if <fact> changes` when that stage's new result decides, as a new engine or container identity does. A container that Docker restarted is planned as if its check passes, since that check writes evidence on the host, and `plan` prints a `Note:` line naming the stage that reruns if it fails.

### What plan checks on each host

`plan` reads each host once over SSH, changes nothing there, and starts no GPU work.

| Check | The stage that would fail |
| --- | --- |
| The SSH user reaches a rootful Docker daemon that neither runs rootless nor remaps user namespaces | Every stage that starts a container |
| Nothing else listens on a port the fleet will listen on: the router, the engines, their KV side channels and attestation sidecars, the load balancer, the witness, and Prometheus, Grafana and its image renderer on the primary router's host | The stage that starts the listener, `monitoring` last |
| No two of the fleet's own processes on a host listen on one port | The stage that starts the second |
| Nothing listens on `spec.fabric.testPort` on a fleet with two or more engine hosts | `fabric-edge` |
| The host holds the address in `spec.ssh.router.url`, `spec.ssh.standby.url`, `spec.ssh.loadBalancer.url`, `spec.ssh.monitoring.prometheusListenAddress` and `spec.ssh.monitoring.grafanaBindAddress`, or resolves the name there to an address it holds | `router-start`, `load-balancer` or `monitoring` |
| The checkpoint directory exists and holds a file, unless `spec.engines.model.fetch` stages it | `discover` |
| The engine image is on the host, unless it is the release's tested image, which `images` pulls | `discover` |
| The release pins the Prometheus, Grafana and renderer images this Narwhal's monitoring stack runs | `images` |
| The release's host image inspects the engine host's GPUs, interfaces and HCA ports, with the GPUs passed to the container, and `discover` accepts the layout | `discover` |

A port passes when a container this run recorded for that process publishes it, or the process that listens runs in that container, as on a fleet that already serves. A port the fleet file moved onto another process's listener does not pass. For any other holder, `plan` names the process that `ss` shows, or the container that publishes the port or whose command or environment names it, and otherwise lists the host's other host-network containers, since the SSH user cannot see the processes of other users.

An address problem lists the addresses the host holds:

```text
narwhal: deploy plan: node-1: the router will listen on 192.0.2.9, an address this host does not hold; it holds 127.0.0.1, 192.0.2.1, so set spec.ssh.router.url to one of them
```

`plan` pulls no image, so it makes the last check only on an engine host that already holds the release's host image, as after `init`. Before that it prints `Note: plan did not check that Docker passes each engine host's GPUs to a container, or the layout discover derives`, with the host that lacks the image. A host without `ip`, `hostname` or `getent` is not judged on its addresses.

With `--reuse-from`, `plan` and `run` compare `profile` and `calibrate` with an earlier run directory, as [Reusing profiles and calibration](../Deploy.md#reusing-profiles-and-calibration) describes. `run` copies a stage whose digests all match and prints `profile: reuses run <id>'s evidence`, also when a later pass of the same run found the copy holding; its JSON result lists each compared stage under `data.reuse` with `run_id`, `reused`, `mismatches` and `pending`. With `--target kubernetes`, the controller compares and copies, and `run` prints the same line for each stage the fleet's run record names as copied once the fleet is ready, and lists them under `data.reused`. `plan` adds the same comparison to each stage row as `reuse`, and prints `reuse of run <id> blocked:` with every mismatch. `status` prints `reused from run <id>` for a copied stage and gives `reused_from` in its row. An earlier run directory that is missing, holds no run record or salt, belongs to another user or lets other users in, or is the `--run` directory itself is refused with exit code `2`.

Each stage runs on its hosts:

| Stage | What `run` does |
| --- | --- |
| `access` | Logs in to the host and keeps its `hostname` output. |
| `model` | With `spec.engines.model.fetch` set, fetches the checkpoint on the workstation and stages it in `spec.ssh.modelDir` on each engine host, as [Fetching the checkpoint](../deploy/01-Discover.md#fetching-the-checkpoint) describes. |
| `discover` | Runs discovery into the attempt and writes `hosts.local.json`, `fleet.json`, `engine-launch.local.json`, `engine-launch.sources.json` and `deployment.env` to its `config/`. Later stages read these instead of your `config/`. |
| `images` | Pulls and checks the release images each host runs, writes every host's role files from the discovered files, and copies each host's into its deployment directory, as [Pulling the release images](../deploy/02-Install.md#pulling-the-release-images) describes. Every later host command runs in the host image. |
| `engine-inspect`, `engine-prepare`, `engine-check`, `engine-probe`, `cache-capture` | Runs `narwhal-engine inspect-host`, `prepare`, `check`, `probe` or `capture-cache` for the engine. `engine-prepare` writes a new launch directory in its attempt. Before `engine-inspect` runs again, the run stops its own sidecar and engine container of that role, whose ports the inspection checks. |
| `engine-start` | Removes the container of the engine's previous start, running or not, including one Docker started again in place, then runs `narwhal-engine start --ready-seconds --replace-unrecorded` with the stage limit less 60 seconds. A container that fails to answer is removed after its logs are kept. A launch directory starts one recorded engine: when `engine-start` reruns on a directory whose container the run recorded, it stops nothing, `engine-prepare` writes a fresh directory and the run continues from there. An interrupted start recorded nothing, so the next run starts again from the same directory once the container it left is removed. |
| `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Measures the engine's KV handoffs, derives the groups and qualifies each edge as the matching subcommand does. `fabric-edge` reuses the previous attempt's sample while its link record holds. |
| `fleet-inventory` | Checks that the fleet `images` copied to the router host names every engine of the inventory and that its role environment defines every `${...}` reference of the fleet. |
| `attest-capture`, `sidecar-verify`, `finalize-fleet` | Captures and publishes the engine's attestation, verifies its sidecar, and writes the attested `engine_contract` into the router's fleet. |
| `sidecar-start` | Starts the attestation sidecar as a supervised container of the run, in place of the previous attempt's container, and waits for its attestation URL to answer HTTP 200. |
| `profile`, `calibrate`, `preflight` | Runs `narwhal-profile` or `narwhal-check --calibrate-first-token` once on the primary router's host, or `narwhal-check` on each router host, with the fleet that `fleet-limits` or the stage before it wrote. |
| `router-start` | Starts each router of the pair as a supervised container, the primary first, and measures the router overhead, as [Starting the router pair](../deploy/07-Serve-and-Measure.md#starting-the-router-pair) describes. |
| `load-balancer`, `monitoring` | Starts HAProxy from `deploy/ha/haproxy.cfg` on the load balancer's host, or the monitoring stack on the primary router's host, as [Serve and measure](../deploy/07-Serve-and-Measure.md#starting-the-load-balancer) describes. |
| `trial` | With `--trial`, runs the load client from the workstation through SSH forwards, reconciles each rate with the router journals and counters, checks the engine, request, token, role and pool-load series in Prometheus and runs the KV ring, as [Running the initial capacity trial](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial) describes. |
| `fleet-limits` | Writes the SLO, `engine.first_token_timeout_s` as the calibrated candidate plus `spec.firstTokenMarginS`, the calibration path, and the `spec.controller`, `spec.serving` and `spec.recovery` settings into the router's fleet. |

When `router-start` reruns only because an engine restarted, and the router still runs on an unchanged fleet with the router pair settings it started with, it keeps the router. The router that holds the lease waits up to 120 seconds for the router to serve each restarted engine again. The router finds the new process itself, as [Detect process replacement](../operate/03-Restart-Engines.md#detect-process-replacement) describes, and its recovery returns the engine to placement. An engine the router holds `blocked` or `drained` is readmitted with its own `POST /narwhal/lifecycle/readmit`. An engine counts as back once it is `active`, accepts new requests, and the router's accepted process start differs from the one it held before the restart. A refused readmission, or an active whole-wave restart, fails the stage with the router's reason.

`run` and `status` check each recorded engine, sidecar, router, witness, HAProxy and monitoring container and fabric route first. A container that Docker restarted after its process failed, or that you restarted with `docker restart`, has a new identity. When its sidecar verification or router health check passes, the run records the new identity in place and reruns only the stages after it. When the check fails, its stage reruns. `status` takes the run's lock to record it. It exits with code `1` while the last run stopped at a failed or timed-out stage, and otherwise with code `3` when a recorded process is gone or changed, or a route changed. While another runner holds the run, `status` reads the record and each process without running the check, records nothing, reports a restarted container as `restarted, not checked`, and sets `locked` in its JSON data. `run` and `down` exit with code `4` instead.

Once `fleet-limits` has passed, `status` prints the SLO targets it wrote into the routers' fleet, such as `slo: ttft 2.871s, tpot 0.0275s, derived`, and gives them as `slo` in its JSON data, with `origin` set to `configured` when `spec.slo` sets them or `derived` when `fleet-limits` [derived them](../deploy/06-Profile-and-Preflight.md#deriving-the-targets). `slo` is `null` before `fleet-limits` passes.

A stage whose container no longer exists, as after `down`, says so once, as `sidecar-start: a container it started is gone`, and runs again. A container that exited is named with its state, and `docker logs` holds its output.

A failed stage prints its cause, its recovery section and its evidence directory:

```text
narwhal: deploy run: engine-check[engine-1] failed: node-1: check the engine-1 launch exited 1: ...
Recovery: https://athrael-soju.github.io/Narwhal/deploy/03-Validate-Engines/#preparing-checking-and-starting-each-engine
Evidence: .narwhal/runs/first-fleet/stages/engine-check/engine-1/attempt-1
```

Fix the cause and run `run` again. It resumes at the failed stage. `down` stops a container only when the run recorded it or its name and labels carry the run ID, so it never stops a process another run started.

### In a terminal

On SSH hosts, when standard output is a terminal, `run` draws the run as one view and redraws it as stages start and pass:

```text
⠙⢦⣄                               Narwhal  deploy  first-fleet  run 7539debc
  ⠙⢿⢰⣄                            release 0.14.0  ·  node-1
    ⠘⢿⡼⣶⡀⡀     ⢀⣀⣀⣀⣀               8 engines   ucx_tcp
       ⢿⡇⣿⣆⣄ ⣴⣿⠿⠛⠛⠛⠻⢿⣷⣤⡀          served-model · context 8192
        ⠁⠻⣿⣿⣷⣌⢀⡀     ⠈⠻⣿⣆         router  not started
          ⠈⠘⣿⣿⣿⣿  ⣿⡷   ⠘⣿⣧⣄⡀
     ⢀⡀     ⠈⡙⠋⠁        ⢹⣿⣿⣿⣦⡀    ━━━━━━━━━━╸                    7 of 23 stages  3:20
  ⢀⣀⣀⣿⣿⡆     ⢸⣆         ⢸⣿⣿⣿⣿⣷
  ⠹⣿⣿⣿⣿⠇     ⣼⡟      ⢠⣷⡀⣸⣿⠇
    ⠉⠙⣷⣀ ⠠⠤⠴⠟⠋     ⢀⣰⣿⣿⣷⣿⠏
      ⠈⠻⣷⣤⣀⣀   ⢀⣀⣤⣴⣿⣿⣿⣿⠟⠁
         ⠉⠛⠿⢿⣿⣿⣿⣿⣿⡿⠿⠟⠋⠁

✓ 1 Discover                 ran 2 stages                                        1:07
✓ 2 Install                  ran 2 stages                                        0:07
⠹ 3 Validate engines         3 of 7 stages                                       2:04
  ✓ engine-inspect   ▇▇▇▇▇▇▇▇ 8/8                                                0:13
  ✓ engine-prepare   ▇▇▇▇▇▇▇▇ 8/8                                                0:10
  ✓ engine-check     ▇▇▇▇▇▇▇▇ 8/8                                                0:51
  ⠹ engine-start     ▇▇▇▇▇▄▄▄ 5/8 engine-6, engine-7, engine-8                   0:48
  · engine-probe     ▁▁▁▁▁▁▁▁ 0/8
  · cache-capture    ▁▁▁▁▁▁▁▁ 0/8
  · cache-groups
· 4 Qualify fabric
· 5 Attest
· 6 Profile and preflight
· 7 Serve and measure
images: node-1 holds engine-vllm, grafana, grafana-image-renderer, narwhal-host, prometheus …

▸ node-1: wait for the engine's health endpoint (engine-start)
```

The heading names the fleet, its release, hosts, engines, model and context, and the router's address once `router-start` has passed. The bar under it covers every stage of the run; a running stage counts by the share of its instances that are settled. The logo needs 38 rows and 96 columns. A shorter or narrower terminal gets a smaller one, and one under 30 rows or 80 columns gets the heading's text alone.

Each of the seven gates takes one line: `holds` while its recorded results hold, or how many of its stages and instances ran and how long they took. The gate that is running lists its stages. A stage that runs once for each engine or host shows a block for each instance: low while it waits, pulsing while it runs, full once it holds or has passed, and red where it stopped. A stage of more than 16 instances shows a bar. The line also counts the settled instances, names those running now, and gives its time so far, with `of ~1:15` when the run record holds earlier attempts to estimate from. A stage that waits to run again gives the reason, such as `sidecar_identity[*] is gone` after `down`, and an instance that runs again after a failed or interrupted attempt shows its attempt, as `engine-4 retry 3`.

What a stage reports, such as the measured router overhead, appears below the table. Lines that differ only in their numbers, as each engine's do, appear once with a count. The last line is the host command that just started. A line a stage prints shows there too until the next one, and stays in the stage's log.

When the run ends, a summary replaces the table and stays in the scrollback: the gates, what the stages reported, and a panel with the router's address, the monitoring addresses, the SLO targets, how many stage instances ran and how many held, and the run directory, then the commands that come next:

```text
✓ 1 Discover               ran 2 stages                                     0:28
✓ 2 Install                ran 2 stages                                     0:46
✓ 3 Validate engines       ran 7 stages, 49 instances                       1:53
✓ 4 Qualify fabric         ran 1 stage                                      0:02
✓ 5 Attest                 ran 5 stages, 26 instances                       0:24
✓ 6 Profile and preflight  ran 4 stages                                     3:52
✓ 7 Serve and measure      ran 2 stages                                     1:05
router-start: median router overhead 0.0012s over 5 rounds of 64 requests
(0.0011s, 0.0011s, 0.0012s, 0.0013s, 0.0012s), within 0.05s
╭──────────────────────────────────────────────────────────────────────────────────╮
│                                                                                  │
│   ⠙⢦⣄                               first-fleet is serving                       │
│     ⠙⢿⢰⣄                                                                         │
│       ⠘⢿⡼⣶⡀⡀     ⢀⣀⣀⣀⣀              Router      http://192.0.2.10:8000           │
│          ⢿⡇⣿⣆⣄ ⣴⣿⠿⠛⠛⠛⠻⢿⣷⣤⡀          Prometheus  http://127.0.0.1:9090            │
│           ⠁⠻⣿⣿⣷⣌⢀⡀     ⠈⠻⣿⣆         Grafana     http://127.0.0.1:3000            │
│             ⠈⠘⣿⣿⣿⣿  ⣿⡷   ⠘⣿⣧⣄⡀      SLO         ttft 1.079306s, tpot 0.013965s,  │
│        ⢀⡀     ⠈⡙⠋⠁        ⢹⣿⣿⣿⣦⡀                derived                          │
│     ⢀⣀⣀⣿⣿⡆     ⢸⣆         ⢸⣿⣿⣿⣿⣷    Ran         86 stage instances in 8:30;      │
│     ⠹⣿⣿⣿⣿⠇     ⣼⡟      ⢠⣷⡀⣸⣿⠇                   0 held                           │
│       ⠉⠙⣷⣀ ⠠⠤⠴⠟⠋     ⢀⣰⣿⣿⣷⣿⠏        Run         /srv/fleet/.narwhal/runs/        │
│         ⠈⠻⣷⣤⣀⣀   ⢀⣀⣤⣴⣿⣿⣿⣿⠟⠁                     first-fleet                      │
│            ⠉⠛⠿⢿⣿⣿⣿⣿⣿⡿⠿⠟⠋⠁                                                        │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯
Next  narwhal deploy status
      narwhal fleet status
      narwhal deploy tunnel --forward 19090:9090 --forward 13000:3000
```

A run that stops at a stage opens that stage's gate and puts the cause in a panel, with any other instance that failed. The host log, the evidence directory, the recovery section and the command that resumes follow, each on a line of its own:

```text
✓ 1 Discover                  holds
✓ 2 Install                   holds
✗ 3 Validate engines          3 of 7 stages                                 1:25
  ✓ engine-inspect        8/8 holds
  ✓ engine-prepare        8/8                                               0:04
  ✓ engine-check          8/8                                               0:06
  ✗ engine-start          7/8 failed: engine-4                              1:15
· 4 Qualify fabric
· 5 Attest
· 6 Profile and preflight
· 7 Serve and measure
╭─ engine-start[engine-4] failed ────────────────────────╮
│ node-1: blocked at remove the earlier engine container │
╰────────────────────────────────────────────────────────╯
Log      /srv/fleet/.narwhal/runs/first-fleet/stages/engine-start/engine-4/attempt-2/logs/node-1.log
Evidence /srv/fleet/.narwhal/runs/first-fleet/stages/engine-start/engine-4/attempt-2
Recovery https://athrael-soju.github.io/Narwhal/deploy/03-Validate-Engines/#preparing-checking-and-starting-each-engine
Resume   narwhal deploy run
```

Ctrl+C ends the table the same way, with the cancelled instances and the command that resumes.

`plan` prints one line for each stage under its gate, with how many of its instances run and why. `status` prints the record at once, since the record is on the workstation: one line for each gate whose stages all passed, and the stages of a gate where one did not, with each such instance in full. It then checks what the run started on the hosts and shows each kind of check as a row of blocks, one for each engine, host or router, that fill as the answers come back, with the host command under way beneath them. It ends with those rows as found, a red block for each check that does not hold, the count, such as `44 of 44 live checks hold`, and each check that needs a look. `down` names each process as it stops it, then prints one line for each host, such as `node-1: stopped monitoring, the router, 8 sidecars and 8 engines`.

Each command prints the plain lines of the sections above when standard output is a pipe or a file, with `--format json`, and with `TERM=dumb`. `narwhal deploy run | cat` gives them in a terminal. `NO_COLOR` keeps the table and drops its colours. The JSON result is the same either way. `--target kubernetes` and `--target local` print plain lines.

A stage marked concurrent in the [stage table](../Deploy.md#rerunning-after-a-change), such as `engine-start`, runs its instances at once, up to `--concurrency` (8 by default). `transfer-measure`, `fabric-budget`, `fabric-edge`, `preflight` and `router-start` run one instance at a time, and `--concurrency 1` runs every stage that way. Outside a terminal, each instance's progress lines print together, in instance order, as each one finishes. The run record, `plan` and `status` list the instances in the same order.

When an instance of a concurrent stage fails, the instances already running finish and keep their evidence, and no other instance of the stage starts. `run` reports the first failed instance in instance order, as above, and adds `Also failed:` with the others; the JSON result lists them in `data.also_failed`. The next `run` reruns only the instances that did not pass. Ctrl+C stops the host commands of every running instance, and the record keeps each one `cancelled`.

`run`, `plan` and `status` also check the recorded engines, sidecars, launch directories and images of a concurrent stage's instances at once, up to the same limit.

Only container engines run on SSH hosts. `down` keeps the monitoring volumes, the deployment directories on the hosts and the run directory.

`run --trial` takes the stages to `trial`, and `plan --trial` decides them. Without `--trial`, `run` stops at `monitoring` and leaves a recorded trial as it is. `--trial` needs the default SSH target, and `--until trial` needs `--trial`; both refusals exit with code `2`.

## Writing the fleet with init

`init` logs in to each host `--hosts` names, through `--jump` when given, and accepts only the host keys in `--known-hosts`. Each host must accept a key or the SSH agent, since `init` asks for no password. It first reads the release manifest: that of the installed Narwhal's release, from its GitHub release, or the file `--release-manifest` names. It refuses a manifest of another release, since the workstation and the hosts run one release.

On each host, over SSH, it pulls the release's `narwhal-host` image and checks its ID against the manifest, creates `~/narwhal/runs`, and reads the SSH user's home. In a container of that image, with the `--model` directory mounted read-only and the host's GPUs, it lists the GPUs with `nvidia-smi` or `rocminfo`, the interfaces and default route with `ip`, the HCA ports from `/sys/class/infiniband`, and reads `config.json` in the `--model` directory. Then it hashes the checkpoint there. It refuses a host that holds no `config.json` there, or whose checkpoint differs from the first host's, naming the first file that differs.

A `--model` of `hf://<owner>/<name>` or `s3://<bucket>/<prefix>` is fetched instead, once, on the workstation, into the cache the `model` stage reads, `runs/models`: that gives the tree digest and `config.json`. A Hub source is pinned to the commit `main` names. `--model-token-env NAME` names the workstation variable that holds a private source's token.

`init` writes no engine topology: `discover` derives the engines, their GPUs, ports, fabric interface, HCA port and transport from the hosts on every run, as [Engine topology](../configuration/04-Deployment-Inputs.md#engine-topology) describes. `init` applies the same derivation to check the hosts, and prints the topology `discover` will derive. It refuses a host with too few GPUs for its engines, and with `--transport ucx_rdma` a host with no ACTIVE HCA port with a verbs device. It derives:

| Value | From |
| --- | --- |
| `spec.release` | The manifest's version and SHA-256 |
| `engines.image` | The manifest's tested engine image for the backend, `--backend` or vLLM |
| `engines.model.name` | The `--model` directory's name, or the last segment of its source |
| `engines.model.treeSha256` | The tree digest every host's checkpoint shares, or that of the fetched tree |
| `engines.model.fetch` | A `--model` source, with a Hub source's commit in `revision` |
| `spec.ssh.hosts` | Each `--hosts` destination, named `node-1`, `node-2` and so on as discovery names them, with `engines: false` on each host whose inspection finds no GPU device node. `init` refuses hosts that all lack one, a host whose GPUs it cannot read, and a host without GPUs that takes no role: leave it out of `--hosts` |
| `spec.ssh.router.url` | Port 8000 at the address of the default route's interface on engine 1's host. The fleet runs one router there |
| `spec.ssh.standby`, `spec.ssh.loadBalancer`, `spec.ssh.lease.witnessHost` | With `--router-pair`, a standby router at port 8000 on a host besides the primary's, and HAProxy at port 8080 and the witness on a third, the first host without GPUs where one is listed, each at its default route's address. Without it, none: the fleet runs one router, with no failover |
| `spec.ssh.modelDir`, `spec.ssh.runDir` | The `--model` directory, or `~/narwhal/models/<name>` for a source, and `~/narwhal/runs`, below the SSH user's home. When the homes differ, `spec.ssh.engines` gives each engine its own host's |
| `spec.ssh.monitoring.fleetName` | `--name`, `first-fleet` by default, which also names the run directory |
| `NARWHAL_TRANSFER_TRANSPORT` in `engines.launch` | `--transport` only |
| `NARWHAL_CONTEXT_LENGTH` in `engines.launch` | The model's `max_position_embeddings`, at most 16,384, the longest context the launch discovers, and at most 8,192 over `ucx_tcp`: the transport `--transport` names, or the one `discover` would derive |
| `calibration.inputTokens` | 256, half the context, and the longest input that leaves two output tokens within the live context, which SGLang reports six tokens short |
| `profiling.prefillLens`, `profiling.decodeInputLens` | The starting lengths of Getting started below the context |

`spec.ssh.knownHosts` and `spec.ssh.jump` are the options given. `init` writes no SLO targets: `fleet-limits` derives them from the measured fleet, as [Deriving the targets](../deploy/06-Profile-and-Preflight.md#deriving-the-targets) describes. The engines take the default ports. The secrets file holds `routerToken`, `engineKey` with `--engine-key`, and `modelToken` with `--model-token-env`.

`init` writes the fleet at `--out`, `narwhal-fleet.yaml` by default, and the secrets file beside it, named after it with `-secrets` added, such as `narwhal-fleet-secrets.yaml`, both at mode 0600. It refuses with code `2` when either file exists, or when `--out`'s directory does not, and writes neither. It prints each value with its source, and never a secret. With `--format json`, `data.values` lists them, and `data.secrets` names the file.

`plan --target kubernetes --fleet FILE` checks the fleet in `FILE` instead of building one from the environment. It refuses with code `2` naming each field the controller would refuse. Of the environment it reads only `NARWHAL_KUBERNETES_NAMESPACE`, `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBECTL` and `NARWHAL_KUBERNETES_STATE_CLAIM`, and it refuses a fleet whose metadata names another namespace or another name than `fleet`.

## On a Kubernetes cluster

With `--target kubernetes`, the subcommands apply the file `--fleet` names as the namespace's `NarwhalFleet`, named `fleet`, in the namespace its `metadata.namespace` gives. `run` sets `spec.until` from `--until` and `spec.stopped` to false, and applies every other field as written. The controller ignores `spec.ssh`, so one file can serve both targets, and `plan` notes it. A missing or malformed field exits with code `2` before the cluster is touched.

- `run` applies the fleet server-side as the field manager `narwhal-cli`, without forcing a conflict, then follows its status until it is `Ready`, `Stalled` or `--timeout` passes. It prints each stage's progress as it changes, such as `engine-check: running (1/2 passed)`, and copies the evidence each time a stage instance passes. A read of the fleet that the API server does not answer is tried again for up to 5 minutes, within `--timeout`, since the controller carries on meanwhile. When the fleet was stalled on a failed stage and the inputs did not change, `run` sets a new `narwhal.example.com/requested-at` annotation so the controller runs the stage again.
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

This identity cannot run `kubectl port-forward`, which the [Kubernetes walkthrough](../deploy/getting-started/Kubernetes.md#applying-and-following-the-fleet) uses to reach Grafana, Prometheus and HAProxy: it fails with `cannot get resource "services"`. Open the forwards with another kubeconfig, or bind a Role such as this one to whoever opens them, as above:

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

`kubectl port-forward svc/<service>` gets the Service, lists its pods and opens the forward to one of them. The Role reads no Secret. A forward skips the NetworkPolicy, and the kubelet connects it to the port on the pod's loopback address, so it reaches whatever a pod in the namespace serves there. The routers listen only on the pod's own address, so a forward to a router pod is refused with `connect: connection refused`. An engine pod runs on its node's host network, so a forward to it reaches what listens on the node's loopback address, including services of the node that are not Narwhal's. Keep this Role apart from the workstation's, and give it only to people who may reach those.

## Host keys and time limits

Every connection checks the host's key against `spec.ssh.knownHosts` alone, with OpenSSH `StrictHostKeyChecking=yes`, before it authenticates, whatever your SSH config sets. `narwhal deploy` never adds or replaces a key in that file. A host whose key is missing from the file or differs from it fails with `<host-id>: blocked at <operation>: the host key differs from the spec.ssh.knownHosts file or is missing from it`. [Known-hosts handling](../configuration/04-Deployment-Inputs.md#known-hosts-handling) lists the options that override your SSH config, and [Jump host](../configuration/04-Deployment-Inputs.md#jump-host) how to reach the hosts through one.

Key authentication runs with OpenSSH `BatchMode=yes`, so a key that needs a passphrase fails instead of prompting. Add it to your SSH agent first. `shell` can prompt. Password authentication passes the password to OpenSSH through a private askpass helper and a FIFO, never a file. Every connection needs OpenSSH 8.5 or later.

Each remote command runs under the time limit of its stage:

| Stage | Remote commands | Limit |
| --- | --- | --- |
| `access` | The login check of `discover` and `access` | 60 s |
| `model` | Each engine host's check, copy and hash of the checkpoint, and each live read of its file status | 21,600 s |
| `discover` | GPU and image inspection, checkpoint hashing | 3,600 s |
| `images` | Docker access, image pulls and checks, and the role files' transfer | 1,800 s |
| `transfer-measure` | Each engine's handoff measurement | 900 s |
| `fabric-budget` | Copying each representative's budget sources | 300 s |
| `fabric-edge` | Each tool, route, GID and port check, and each server start, client run and server stop | 300 s |
| `engine-inspect`, `engine-prepare`, `engine-probe`, `fleet-limits`, `sidecar-start`, `sidecar-verify`, `finalize-fleet`, `load-balancer`, `down` | Each host step of the stage | 300 s |
| `engine-check`, `engine-start` | The image and checkpoint check, or the start and its wait for `/health` | 1,800 s |
| `cache-capture`, `router-start`, `monitoring` | The cache layout capture, the router start and its checks, or the monitoring start | 600 s |
| `fleet-inventory` | Reading the copied fleet and role environment | 60 s |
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

Each host command opens its own SSH connection. sshd counts a connection against its `MaxStartups` until it has logged in, and with OpenSSH's default of 10 it starts dropping new connections once 10 are logging in. Across one `narwhal deploy` command, at most 8 connections log in at once, however many host commands run. Through a jump host each command opens two connections, so 4 commands log in at once.

A connection that fails before its command starts ran nothing on the host, so the workstation tries it again after 1, 2, 4 and 8 seconds, as long as the retry starts within 30 seconds of the first attempt. A refused host key or login is not retried. The host's log lists each retry, and after the last one the error names the failure, as in `node-2: blocked at hash checkpoint files: the SSH connection failed before the command started, on each of 5 attempts: Connection closed by 192.0.2.10 port 22; inspect runs/discovery/first-deploy/logs/node-2.log`. A connection lost after its command started fails the command without a retry, because the command may have changed the host.

OpenSSH does not signal a command that has no terminal when its client dies. When you stop `discover` or `run` with Ctrl+C or SIGTERM, or a host does not answer, the workstation opens a second connection to every host whose command was still running, all at once, and stops each command the same way within 30 seconds. Each host command records the process ID of its `timeout` under `~/.cache/narwhal-commands/` on the host while it runs, at mode 0600, and the host's shell uses that record for the SIGKILL at the limit. A host where that directory cannot be created or written refuses every command before it runs, with `cannot create $HOME/.cache/narwhal-commands to record the command; make it writable`. So does a host where the directory is a symbolic link or belongs to another user, and one where other users can write to it, with `$HOME/.cache/narwhal-commands is writable by other users; run chmod go-w on it`. OpenSSH gives up on a connection after 30 seconds. `shell` and `tunnel` run until you leave them.

Each host's log holds the scripts that ran there, their exit status or time limit, and their output, at mode 0600. The log directory is `logs/` in the discovery output or the `transfer-measure` or `fabric` output, `logs/` in each stage attempt of `run`, `live/` in the run directory for the checks of `run`, `status` and `down`, with `live/<instance>/` for those of each host's images and each engine's launch directory, engine and sidecar, or `runs/access-<id>/` for `access`, `plan`, `tunnel`, and `shell` without `--run`. [Where each process logs](../Deploy.md#where-each-process-logs) lists the logs of the engines, sidecars, routers, HAProxy and monitoring that a run leaves running.

## Fabric qualification

`transfer-measure` reads `spec.fabric.workload.promptTokens` and the role files of the run directory. It refuses with exit code `2` before it reaches a host when the input is missing, when no engine of the run measures its handoffs, or when an engine has no other engine with its image, model configuration, accelerator, TP size, GPU visibility variable, runtime settings and transport to decode them. It writes `<out>/<role>/` with `before.prom`, `after.prom` and `transfer.json` for each engine, `transfer-measure.json` with each engine's decode peer, record SHA-256 and payload per handoff, and `logs/`. With `--format json`, the result's `data` holds `out` and the contents of `transfer-measure.json`.

`fabric` reads the [fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) and the role files of the run directory, and refuses with exit code `2` before it reaches a host when an input is missing or invalid, when the groups do not cover every engine role once, when a representative's `--engine-run` or `--transfer-record` is missing, or its `transfer.json` measured another prompt length or does not match the metric snapshots beside it, when a `ucx_rdma` engine names other than one HCA port, or when a `ucx_tcp` engine sends KV through another interface than its fabric interface, `spec.engines.fabricInterface` or its own in `spec.engines.nodes`. It then runs the `fabric-budget` and `fabric-edge` stages of the [stage graph](../Deploy.md#rerunning-after-a-change) and writes each instance's evidence to `<out>/<stage>/<instance>/`, as [Qualify the transfer fabric](../deploy/04-Qualify-Fabric.md) describes:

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
| Invalid arguments, inventory, environment, release or discovery inputs, a run directory whose `roles` stage has not passed, an output that already exists, or a fleet the API server or the controller refuses | `2` |
| `status` finds a recorded process gone or changed, or a route changed | `3` |
| A stage of `run` fails without a verdict or exceeds its time limit, another runner holds the run for `run` or `down`, an apply or `plan`'s dry run meets another field manager's field, or `run` or `down` follows a cluster's fleet past `--timeout` | `4` |
| `run` or `tunnel` stopped with Ctrl+C | `130` |
| `tunnel` stopped with SIGTERM or SIGHUP | `143` or `129` |

With `--target local`, a failed `verify` stage exits `1` and any other failed stage `4`. `plan` exits `1`, and `run` `2`, when the fleet file's settings differ from a fleet that is up. `status` exits `1` while the last run stopped at a failed stage and its processes still run, and `3` for another `degraded` fleet.

With `--format json`, `plan`, `run`, `status`, `down`, `discover`, `access`, `transfer-measure`, `cache-groups` and `fabric` print a [versioned command result](../Command-Results.md). A stage of `run` that fails exits with status `failed_gate` and code `1` when its host command exited 1, the command result contract's rejected gate, or its check rejected it. Any other stage failure exits with status `error` and code `4`, and a stage past its time limit with error code `stage_timeout`. The error carries the stage instance, and its `context` holds the host, exit status and log, the run record status and the `recovery` URL. Each missing or malformed input is one `invalid_input` error. A failed or timed-out remote command, or a failed fabric check, exits with code `4`. Its error carries the stage, and its `context` names the host, the operation and the log, or the fabric stage instance and host. A fabric sample below a role's budget exits with code `1` and status `failed_gate`, and its `context` names the instance, the role and both rates. `status` after a run that stopped at a failed or timed-out stage exits with code `1` and status `failed_gate`, with one `failed_gate` error for each such stage that carries the stage instance and, in its `context`, the `recovery` URL. `shell` and `tunnel` are interactive, and refuse `--format json` with exit code `2`.

## Options

`--format` applies to every subcommand except `shell` and `tunnel`, `--fleet` to every subcommand except `init` and `cache-groups`, optional for `status` and `down` with `--target kubernetes`, `--config` to every subcommand except `init`, `plan`, `run`, `status` and `down`, `--target` to `init`, `plan`, `run`, `status` and `down`, `--model` to `init` and `plan`, `--engine-key`, `--backend`, `--transport`, `--known-hosts`, `--jump`, `--name`, `--router-pair` and `--model-token-env` to `init`, `--release` and `--release-manifest` to `init`, `plan` and `run`, `--namespace` to `status` and `down` with `--target kubernetes`, `--timeout` to `run` and `down` with `--target kubernetes`, `--delete` to `down` with `--target kubernetes` or `local`, `--template`, `--engine-count`, `--port-base` and `--accelerator` to `init --target local`, `--alongside` to `run --target local`, and `--hosts` to every subcommand except `plan`, `run`, `status`, `down`, `discover` and `cache-groups`. `--out` applies to `init`, `discover`, `transfer-measure`, `cache-groups` and `fabric`, `--run` to `plan`, `run`, `status`, `down`, `init --target local`, `transfer-measure`, `cache-groups`, `fabric`, `shell` and `tunnel`, `--until`, `--trial`, `--reuse-from` and `--concurrency` to `plan` and `run`, `--cache-layout` and `--transfer-record` to `cache-groups`, `--groups` and `--retained` to `fabric`, `--role` to `shell` and `tunnel`, and `--forward` and `--remote-address` to `tunnel`.

| Option | Default | Description | Valid values |
| --- | --- | --- | --- |
| `--format` | `text` | Output format, either `text` or `json` for [versioned command results](../Command-Results.md). | |
| `--fleet` | `narwhal-fleet.yaml`, except for `status` and `down` with `--target kubernetes`, and for `tunnel` where that file does not exist; `fleet.yaml` in the run directory with `--target local` | The fleet file, a NarwhalFleet manifest in YAML, such as `init` writes. On Kubernetes, `status` and `down` read the fleet from the cluster instead. | A file with `apiVersion` and `kind`, not an `.env` |
| `--config` | `config` | The directory of the files `discover` writes: `hosts.local.json`, `fleet.json`, `engine-launch.local.json` and `deployment.env`. | |
| `--hosts` | `hosts.local.json` in `--config`, or for `tunnel` the inventory of the run directory's record when it holds one; required for `init --target ssh` and a first `run` | Host inventory. For `init` and a first `run`, comma-separated: each engine host's SSH destination. Repeatable. | For `init`, SSH destinations such as `deploy@host-a` |
| `--known-hosts` | Required for `init --target ssh` and a first `run` | For `init` and a first `run`, the known-hosts file whose keys the hosts must present, written as `spec.ssh.knownHosts`. | An existing file |
| `--jump` | None | For `init --target ssh` and a first `run`, the jump host to reach the hosts through, written as `spec.ssh.jump`. | An SSH destination |
| `--name` | `first-fleet` | For `init --target ssh` and a first `run`, the fleet's name, written as `spec.ssh.monitoring.fleetName`: the fleet label of its series, and the name of its run directory under `.narwhal/runs`. | Lowercase letters, digits, `.`, `_` and `-`, at most 63, starting with a letter or digit |
| `--router-pair` | Off | For `init --target ssh` and a first `run`, a router pair: the standby router on a host besides the primary's, and HAProxy and the witness that grants the pair's lease on a third, the first host without GPUs where one is listed, so the fleet survives the loss of any one host. Refused with fewer than three hosts; write `spec.ssh.standby`, `spec.ssh.loadBalancer` and `spec.ssh.lease` by hand to place them yourself. | |
| `--model-token-env` | None | For `init --target ssh` and a first `run` and a private `hf://` or `s3://` source, the workstation variable that holds the source's token. `init` fetches with it and writes it to the secrets file as `modelToken`. | A set variable's name |
| `--model` | Required for `init --target ssh` and a first `run`; for `plan` on SSH hosts, the `config.json` in `spec.ssh.modelDir` on engine 1's host | For `init --target ssh` and a first `run`, the checkpoint directory every engine host holds, at one absolute path, or its `config.json`, from which `init` reads the context and the tree digest and names the served model; or a `hf://` or `s3://` source, which `init` fetches once into the workstation cache and writes as `spec.engines.model.fetch`. For `plan`, the model directory, or its `config.json`, on the workstation, which `plan` estimates the first-token budget from. | For `init` and a first `run`, an absolute path without `:` or `,`, or a source; for `plan`, a directory with `config.json`, or a JSON file |
| `--engine-key` | Off | For `init` and a first `run`, also generate an engine API key, `engineKey` in the secrets file. | |
| `--backend` | The launch policy's own | For `init` and a first `run`, the engine backend, such as `sglang`, which it writes as the launch entry `NARWHAL_ENGINE_BACKEND` and derives the context and calibration lengths for. | A backend name |
| `--transport` | None written: `discover` derives the transport | For `init` and a first `run`, how the engines send KV, which it writes as the launch entry `NARWHAL_TRANSFER_TRANSPORT`. With `ucx_tcp` it caps the context at 8,192 tokens. | `ucx_tcp` or `ucx_rdma` |
| `--gpus-per-engine` | `discover` derives the engines: two on one host, one on each of several, each with an equal share of its host's GPUs | For `init --target ssh` and a first `run`, how many GPUs each engine takes. Every host then runs as many engines as its GPUs hold, and the fleet names each one in `spec.engines.nodes`, the first engine of every host before any second one. A value that does not divide a host's GPUs is refused, since the engines of a host share its GPUs equally, as is one that leaves the fleet fewer than two engines. | A whole number of at least 1 |
| `--namespace` | The namespace the run directory follows | For `status` and `down` with `--target kubernetes` and no `--fleet`, the namespace whose fleet to follow. | A DNS label |
| `--out` | `narwhal-fleet.yaml` for `init --target ssh`; required for `discover`, `transfer-measure`, `fabric` and `cache-groups` | For `init`, the fleet file to write, with its secrets file beside it. For `discover`, `transfer-measure` and `fabric`, a new directory for the discovery output, the handoff measurements or the fabric evidence, created at mode 0700. For `cache-groups`, the directory for `cache-groups.json`, created at mode 0700 when absent. | For `cache-groups`, a directory without `cache-groups.json`; otherwise a path that does not exist |
| `--cache-layout` | None | `ROLE=PATH`: the `cache-layout.json` that `narwhal-engine capture-cache` wrote for the role. Repeatable, once for each engine that captures its cache layout. | An `engine-<n>` role of the launch records |
| `--transfer-record` | None | `ROLE=PATH`: the `transfer.json` that `transfer-measure` wrote for the role, with `before.prom` and `after.prom` beside it. Repeatable, once for each engine whose handoffs are measured. | An `engine-<n>` role of the launch records |
| `--run` | `.narwhal/runs/` and the fleet's `spec.ssh.monitoring.fleetName` on SSH hosts or its `metadata.namespace` on Kubernetes; for `shell` and `tunnel` only where that directory holds a run record; required for `cache-groups`; `runs/dev` with `--target local` | For `plan`, `run`, `status` and `down`, the run directory that holds the run record; `run` creates it at mode 0700, and `run`, `status` and `down` refuse one another user owns or may enter. For the others, a run directory whose `roles` stage passed. `transfer-measure`, `cache-groups` and `fabric` read the engines' launch records from the role files that stage wrote, and `transfer-measure`, `fabric`, `shell` and `tunnel` the host inventory and the deployment directory from its record. `shell` with `--run` opens the shell in the host image. With `--target local`, also for `init`: the run directory that `init` writes `fleet.yaml` and the downloads into. | |
| `--target` | `ssh` | For `init`, `ssh`, the hosts it inspects, or `local`, this workstation. Where `plan`, `run`, `status` and `down` run the fleet: on SSH hosts, on a Kubernetes cluster, whose `NarwhalFleet` they apply and follow, or on this workstation. A run directory keeps the target it started with. | `ssh`, `kubernetes` or `local`; `init` takes `ssh` or `local` |
| `--timeout` | `86400` for `run`, `900` for `down` | Seconds `run` follows the fleet until it is ready or stalled, or `down` waits for it to stop. The controller keeps working once it passes. | A positive number |
| `--delete` | Off | `down` deletes the `NarwhalFleet` once it has stopped, or with `--target local` the run directory with its downloads and logs. With `--target local`, `down` refuses a directory whose `fleet.yaml` sets no `spec.local` or names another target's fields, and one that no run has prepared and that holds anything besides the `fleet.yaml` and `assets` that `init` wrote and the `lifecycle.lock` a failed first run leaves. It deletes nothing then and names what it found. | |
| `--until` | `monitoring`, `trial` with `--trial`, or `router-start` with `--target kubernetes` | The last stage `plan` decides or `run` runs. | A stage of the [stage table](../Deploy.md#rerunning-after-a-change) up to `trial`, which needs `--trial` |
| `--trial` | None | A `narwhal.capacity-trial` file with the [capacity trial](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial)'s workload, rates and thresholds. Its SHA-256 is the run's `trial` input. | A readable file, on the `ssh` target |
| `--concurrency` | `8` | On SSH hosts, how many instances of a concurrent stage, and how many of their live checks, run at once. `1` runs every stage instance in turn. Whatever the value, at most 8 SSH connections log in at once, as [Host keys and time limits](#host-keys-and-time-limits) describes. The local and Kubernetes targets run one instance at a time and refuse it with exit code `2`. | A whole number of at least 1 |
| `--reuse-from` | None | The earlier run whose `profile` and `calibrate` evidence to copy while every input they depend on matches. It is only read. With `--target kubernetes`, it sets the fleet's [`spec.reuseFrom`](../deploy/Kubernetes.md#reusing-an-earlier-fleets-evidence). | A run directory this user owns at mode 0700 other than `--run`, or with `--target kubernetes` a fleet UID from `status.previousRuns` |
| `--release` | This Narwhal's version for `init`, `spec.release.version` for `plan` and `run` | The release whose [release manifest](../deploy/Kubernetes.md#the-release-manifest) to read from its GitHub release over HTTPS. For `init` it must be this Narwhal's release, and for `plan` and `run` equal `spec.release.version`. Excludes `--release-manifest`. | `MAJOR.MINOR.PATCH` |
| `--release-manifest` | None: the GitHub release's | For `init`, `plan` and `run`, a copy of `narwhal-release-manifest.json` to read instead, for an air-gapped or pre-release deploy. For `init` it must be this Narwhal's release, and for `plan` and `run` its SHA-256 must equal `spec.release.manifestSha256`. | A readable file |
| `--template` | `direct-ernie45-03b-v1.json` | For `init --target local`, the dev template: an installed template's file name, or a template file's path. `init` writes it as `spec.local.template` with its SHA-256. | An installed template, or a `narwhal.dev-template` file |
| `--engine-count` | The template's | For `init --target local`, engines, written as `spec.local.engineCount`. | 2 to 8 |
| `--port-base` | The template's | For `init --target local`, the router's port, written as `spec.local.portBase`. | As the [field](Dev.md#ports) |
| `--accelerator` | `auto` | For `init --target local` and a template whose engines start directly, the engine build to download, written as `spec.local.accelerator`. | `auto`, `none` for the CPU, or a build the template pins |
| `--alongside` | Off | For `run --target local`, starts this fleet while another local fleet is up. Each fleet takes its own memory. | |
| `--groups` | Required | The `cache-groups.json` that `cache-groups` derived from the same run directory. `fabric` takes each group and its representative from it, and sizes each budget from the cache layout or transfer record the groups were derived from. | A file whose launch record digests and geometry-source digests still match |
| `--retained` | None | Earlier `fabric` output whose samples to reuse while their link records hold. | A directory with `fabric.json` |
| `--role` | Required for `shell`, `router` for `tunnel` | The role whose host to open. | `router` or `engine-<n>` from the inventory |
| `--forward` | Required | `LOCAL_PORT:REMOTE_PORT`. Forwards workstation `127.0.0.1:LOCAL_PORT` to `REMOTE_PORT` on `--remote-address` at the host. Repeatable. | Ports 1 to 65535, a distinct local port per forward |
| `--remote-address` | `127.0.0.1` | Address that the forwarded ports listen on at the host. | An IPv4 or IPv6 address |
