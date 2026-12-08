# Changelog

All notable changes to Narwhal are documented in this file. Releases after 0.52.0 use the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format. Narwhal follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.55.2] - 2026-12-08

### Added

- Request journal rotation and size limit: set `serving.max_journal_bytes` (or `spec.serving.maxJournalBytes` in `NarwhalFleet`, minimum 1 MiB, default 256 MiB) to bound request journal disk usage. When `journal.jsonl` reaches half of the limit, the router rotates it to `journal.jsonl.1` and opens a fresh `journal.jsonl`. On startup, oversized journal files are trimmed to keep their newest rows. `narwhal diagnostics collect --include-request-content`, `narwhal dev ask`, capacity trial reconciliation, and benchmark readers now read both files.
- Router `PodDisruptionBudget` in the Helm chart: the chart creates `<release>-routers` with `maxUnavailable: 1` and `unhealthyPodEvictionPolicy: AlwaysAllow` so one router stays ready during Kubernetes node drains. Set `routers.disruptionBudget.enabled=false` to disable it.
- Default CPU and memory requests on Kubernetes for router and HAProxy containers: router containers request `500m` CPU and `512Mi` memory by default, and HAProxy containers request `100m` CPU and `256Mi` memory. Override them with `spec.routers.requests` and `spec.haproxy.requests`.

### Changed

- **Breaking:** Under predictive admission, prompts that no engine in the fleet can prefill within `slo.ttft_s * (1 + serving.admission_margin)` return HTTP 400 (`invalid_request_error`) without a `retry-after` header. Temporary `prompt` refusals (before prompt sizing completes or while a capable engine is unavailable) still return HTTP 429 with `retry-after: 1`. Shorten the prompt or raise `slo.ttft_s`.
- **Breaking:** Each completion request accepts only one prompt: a string, an array of token IDs, or a single-element array wrapping one of those. When `prompt_embeds` is set, it must contain one prompt and `prompt` must be absent or empty. Empty prompt arrays and multi-prompt requests return HTTP 400.
- **Breaking:** On macOS, `narwhal` measures local process start times in clock ticks since the Unix epoch so system clock adjustments do not hide running local fleet processes. Stop existing local fleets with `narwhal deploy down --target local` before upgrading.
- **Breaking:** `narwhal config validate` and router startup reject engine URLs that do not start with `http://` (and attestation URLs outside `http://` or `https://`), empty engine IDs or model names, and negative `recovery.liveness_every` values.
- **Breaking:** SSH fleet files reject Kubernetes-only fields (`spec.engines.modelVolume`, `nodeCount`, `nodeSelector`, `tolerations`, `apiKeySecret`, `spec.engines.model.fetch.tokenSecret`, `spec.routers`, `spec.controlTokenSecret`, `spec.until`, `spec.stopped`, and `spec.reuseFrom`) and report the corresponding SSH setting.
- **Breaking:** SSH hosts cannot share a home directory. The `discover` stage checks each host's home directory and fails early so hosts do not overwrite each other's role files.
- **Breaking:** Resource and volume quantities in `NarwhalFleet` and Helm values accept `k` (decimal 1000) instead of `K`, matching Kubernetes quantity syntax (`Ki` remains accepted for binary kibibytes).
- When fetching a model on SSH hosts (`spec.engines.model.fetch`), `spec.ssh.modelDir` and per-engine `modelDir` must be at least two levels below `/` (such as `/data/model`) so Docker volume mounts succeed.
- Updated the operate, measure, and troubleshoot guides (`docs/operate/`, `docs/measure/`, `docs/troubleshooting/`), along with `AGENTS.md`, `CONTRIBUTING.md`, `DEVELOPMENT.md`, and `docs/contribute/style-guide.md`.

### Security

- The request journal omits raw engine error messages from `error` and `attempt_failures[].error_message` because engine responses can echo parts of client prompts. Journal entries record only the phase, engine URL, and HTTP status for engine errors.

### Fixed

- Automatic whole-fleet recovery: when every engine is ejected, the router keeps monitoring and retries recovery with 5, 10, 20, 40, and 60-second backoff instead of stopping after one failed attempt. If validating all responding engines together fails, the router validates prefill-decode pairs one at a time, returns the first healthy group to service, and readmits remaining engines individually. On SGLang, the router switches an unpinned engine into a missing role when all engines in one role are lost.
- SGLang role switching and KV transfer recovery: controller-initiated role switches wait up to 45 seconds for pending KV memory releases after aborted transfers instead of ejecting the engine. The router cancels in-flight requests waiting for their first token on unresponsive ejected engines when they block an urgent role change, and refreshes stale KV transfer state on SGLang decode peers before readmitting a prefill engine after a role change (retrying interrupted refreshes).
- Role floors, inference verification, and drift tracking: idle engines switching into a role count toward `min_prefill` and `min_decode`, and the monitoring loop does not spin while decode is below `min_decode`. Inference verification waits until an engine finishes switching roles instead of ejecting it mid-switch. Drift detection compares each engine's latest scored window across staggered windows, exits probation once a prefill engine's last decode stream ends, and averages completed handoffs so idle engines do not skew handoff estimates.
- Engine 4xx forwarding and malformed JSON handling: when an engine rejects an invalid request with HTTP 400, 413, or 422, the router returns that status (`invalid_request_error` or `request_too_large`) with up to 500 characters of sanitized engine error text (replacing engine addresses with `<engine>`) instead of HTTP 502. Malformed JSON bodies with `NaN`, `Infinity`, unpaired surrogates, integers outside 64 bits, or more than 500 nesting levels return HTTP 400. Buffered responses that cannot be serialized to JSON return HTTP 502 instead of HTTP 500 with a `completed` journal row.
- SGLang request and streaming fixes: requests with a single-element `prompt` array succeed. SGLang applies `max_tokens` when `max_completion_tokens` is null or 0, returns HTTP 200 for empty chat completions with a non-`abort` finish reason, cancels open prefill legs when a request is canceled or a drain starts before decode dispatch, and preserves the original prefill error cause when both legs fail.
- Shutdown, connection waiters, and router failover: streaming requests return HTTP 503 if the router shuts down before a retry. Canceling a request waiting for an engine connection wakes the next queued waiter. A standby router stays on standby if a refused takeover releases the lease during renewal, and exits with status 3 if its lease expires during takeover so its supervisor restarts it as standby. `narwhal fleet` commands query all routers concurrently so commands succeed while one router in a pair is unreachable.
- SSH fleet reconciliation and status: `narwhal deploy run` stops removed engines and their sidecars on SSH hosts, cleans up stale temporary `run.json` files after an interrupted first deployment, and stops failed containers without deleting them so `docker logs` stays readable. `narwhal deploy status` adds the `not recorded` state for older deployment records, reports `unreadable` instead of `gone` when Docker is unreachable, and ignores unfinished stage entries for removed engines, hosts, or network paths. `narwhal deploy plan` handles adding or removing engines on SSH hosts without a traceback, and `narwhal deploy plan --model` accounts for `gpusPerEngine` and transport settings on Kubernetes.
- SSH live checks, tunnels, and RoCE discovery: pressing Ctrl+C interrupts active SSH commands during `narwhal deploy run` and `narwhal deploy status`. Printed Prometheus and Grafana tunnel commands use configured listen addresses and ports. `controller.minPrefill` and `controller.minDecode` accept values above 1 up to the fleet size. `discover` selects the RoCE v2 GID matching each engine's fabric address instead of a link-local address.
- Kubernetes controller and model staging: `discover` records engine stops before deleting StatefulSets and preserves that marker across resumes so `NarwhalFleet` status stays accurate. The controller accepts its own lock after a failed run-record write and sends error responses to clients when export Jobs fail. Model downloads set mode `0644` on downloaded files (including files fetched by earlier releases), preserve unreadable `lost+found` directories, strip default `:80`/`:443` ports from S3 `Host` signatures, and record checkpoint status after deleting the staging cache so the next `model` stage skips re-hashing weights.
- Profiling, benchmarking, and test tools: `narwhal-profile` propagates engine HTTP errors across worker processes. `narwhal-check --calibration-base` compares engine process start times and re-measures restarted engines. `benchmark_runner` stops its load client on Ctrl+C and `SIGTERM`. `router_benchmark compare --min-ratio` exits 3 on failed requests, ejections, or drain timeouts and exits 1 if the router stops. `takeover_check` sends requests until the final takeover finishes and exits 1 if any takeover had no requests. Capacity trial reconciliation compares each router in a pair against its own first sample.
- Chart tests, CI, and release workflows: `make chart-e2e` deletes partial downloads on failure and verifies the router `PodDisruptionBudget` during dual-node drains. `chart_live` skips only admission test cases blocked by volume policy and lists them. Release retries reuse and verify existing GitHub release distributions, send large changelogs from a file, isolate per-commit concurrency groups, run `gates` on draft and retargeted PRs, verify dispatched PR checks match the PR head, report exact reasons when GPU live-test acceptance fails, pin Ruff in `.pre-commit-config.yaml`, and include all link-checked files in `MANIFEST.in`.

## [0.55.1] - 2026-12-07

### Fixed

- When `narwhal deploy run --target local` cannot find the fabric interface, the error message lists the network interfaces on the host. Set `spec.local.interface` to a listed interface that has one IPv4 address. The default is `eth0`.

## [0.55.0] - 2026-12-07

### Added

- Deployments on Secure Shell (SSH) hosts can reuse measurements from an earlier release.

### Changed

- **Breaking:** Configure clients that connect through HAProxy to use HTTP/1.1.
- **Breaking:** SGLang 1.0 requires an engine key. Set `engineKey` in the SSH secrets file or `spec.engines.apiKeySecret` on Kubernetes.
- **Breaking:** In `ENGINE_ARGS` for SGLang, replace `--disable-cuda-graph` with `--disable-decode-cuda-graph` or `--disable-prefill-cuda-graph`.
- The tested engine images are SGLang 1.0.0 and TensorRT-LLM 1.4.0rc5. Upgrade fleets that run TensorRT-LLM 1.3.0.
- Calibration takes 10 samples per group instead of 100.
- SGLang profiling takes one measurement per decode point instead of three.

### Fixed

- Fixed HTTP 429 errors caused by the router overestimating TTFT.
- SGLang streams complete when a token and its text arrive separately.
- First-token estimates are more accurate for hybrid, sliding-window and compressed models. The result of `narwhal deploy plan` can change for these models.

### Security

- **Breaking:** Before you deploy this release on SSH hosts, update your scripts to read role files from `runs/deployment/env/`.
- The first deployment on SSH hosts restarts the routers. A fleet with one router is offline during the restart.
- Router, witness and sidecar containers on SSH hosts have access to fewer credentials.

## [0.54.0] - 2026-12-05

### Added

- `spec.ssh.loadBalancer.tls.bind` sets the address and port of the HAProxy TLS listener, such as `0.0.0.0:8443`, independently of `tls.url`. `tls.url` then gives only the certificate's hostname and the origin that clients use.
- `narwhal-profile` prints the duration of each measurement phase and records it in the `seconds` field of each engine's evidence in `profiles.samples.json`.
- `narwhal-calibrate` prints the time it spent switching engine roles, measuring prefill and measuring decode, and records it in the `seconds` field of the calibration file.
- Documentation URLs from before the rewrite redirect to the current page, or to the nearest related page where a page has no direct successor.
- `spec.profiles.maxDecodeFitMape` and `spec.profiles.maxDecodeCvMape` set the decode fit and cross-validation error limits of the `profile` stage. They correspond to `profiles.max_decode_fit_mape` and `profiles.max_decode_cv_mape` in the fleet file. `maxDecodeFitMape` must not exceed `spec.controller.reactive.movementMargin`, so a fit limit above the default 0.05 requires raising the margin as well.

### Changed

- The tested vLLM image is `vllm/vllm-openai:v0.34.0`. NIXL handshakes between v0.34.0 and v0.30.0 engines fail, so upgrade every engine of a fleet together. `ENGINE_ARGS` accepts `--no-enable-extensible-kv-cache`.
- When `narwhal-profile` retries a rejected decode fit, it repeats only the decode sweep and the prefill-share measurement. It reuses the cold- and cached-prefill samples while the engine's process generation is unchanged.
- `narwhal deploy transfer-measure`, `cache-groups` and `fabric` read the host inventory and the launch configuration from the run's recorded `discover` attempt and do not accept `--config` or `--hosts`. Remove both options from scripts that call these commands.

### Fixed

- A decode stream that ends without a token names the finish reason the engine sent, such as an SGLang abort and its message. The error said only that the stream ended before any token arrived.
- `discover` rejects an engine image without `/bin/sh` or `cat`, which the credential loader requires. Such an image passed the checks and failed when the engine started.
- The default prefill sweep of `narwhal-profile` starts at 1024 tokens, matching the list that `narwhal deploy init` writes. The 256- and 700-token points of the earlier default failed the prefill fit.
- The decode probe's `insufficient complete-cohort intervals` error recommends `--limits` when no interval had every stream of a cohort decoding, as happens when a concurrency point exceeds the engine's `max_num_seqs`.
- SSH cleanup continues when the process group cannot be signalled because it no longer exists or permission is denied.
- `narwhal-profile --limits` reports the fleet engines missing from the limits file, the entries that are not fleet engines and the engines without a positive limit. A file with extra entries produced the error for a missing engine.
- `narwhal deploy status` and `down` with `--target kubernetes` default to `narwhal-fleet.yaml` in the current directory when neither `--fleet` nor `--run` is given, as their help states. They failed with `--run: name the run directory that holds the run record`.
- `narwhal deploy plan --target kubernetes` reports the stages after `access` as `runs: release changed` when `spec.release.version` differs from the release of the last pass. It reported every stage as held, although `run` reran them.
- During a takeover, a completion request that arrives while the new primary verifies the identity of its engines waits for the check, for up to `engine.health_timeout_s`, instead of receiving HTTP 503 `not_ready` immediately. Through the endpoint picker, each takeover refused one request this way.
- The validation error for a prohibited `spec.engines.modelVolume.hostPath` identifies the system directory that contains the path. `deploy/helm-chart.md` lists the prohibited directories.
- `narwhal deploy shell`, `transfer-measure` and `fabric` resolve the hosts from the recorded run. With a run record and no `--hosts`, they failed on `config/hosts.local.json`, a relative path that only `discover` resolves.
- The router writes its log and its request journal from background threads. A write that blocked on a busy disk or a full pipe stalled the event loop for over a second, and the saturation check refused the requests that arrived meanwhile with HTTP 429 `router saturated`. On a loaded workstation, this made `narwhal dev demo` fail intermittently.
- `narwhal deploy init` and the `discover` stage reject SSH hosts that report the same GPU UUID, as containers that share one machine's GPUs do, when engines on both hosts would use that GPU. Each host was assigned an engine on it.
- The router-pair note of `narwhal deploy plan` lists the hosts whose loss would leave fewer than two engines, matching the fleet file comment that `init` writes. It listed every host except the load balancer's as survivable.
- The Kubernetes controller creates the Job that prunes a run's work tree with a create request. It used server-side apply, which its Role does not permit, so work trees stayed on the state volume.
- After a decode leg misses its first-token deadline, the scheduler excludes that engine from new decode legs while one of its legs still awaits a first token and another decode engine is eligible. After a takeover, this limits placement on engines that are still decoding the former primary's streams.
- `narwhal deploy run --trial` supports TensorRT-LLM fleets. The load client reads the fleet's backend from `--backend`, omits the request fields that TensorRT-LLM rejects, builds prompts from a fixed token ID pool and counts one output token for each streamed choice.
- The router replenishes the shared retry pool once per request: when the first output starts streaming or when a buffered response completes. A new primary gets credits as long outputs begin, reducing early `shared_budget` failures after takeover.
- A primary that shuts down and releases its lease does not reclaim it when a renewal in flight fails. The reclaim raised the lease epoch beyond the standby's handoff and blocked the takeover until the standby's cold start.
- The `trial` stage on SSH hosts passes the deployment's router control token to the load client, which refused to run without it.
- `narwhal-profile` measures engines on dedicated devices in separate processes. Reading every engine's token streams on one event loop delayed the reads under load, which shortened the measured decode intervals by up to 11% and failed decode fits.

### Security

- On SSH hosts, the `roles` stage removes the credential files, including `attestation.key`, of the roles a host no longer runs. Stopping a process that moved to another host removes its credential directory.

## [0.53.1] - 2026-12-04

### Changed

- Messages and documentation use American English spelling. The changed messages are `not yet synchronized`, `synchronize the hosts' clocks`, `resynchronize from the residency snapshot` and `is not a normalized absolute path`. The `ssh-hosts` page section is now `#synchronize-the-clocks`. No field, option or metric name changes.

### Fixed

- Attestation verification accepts engine and attestation URLs that the fleet file configures with an upper-case scheme or an empty query string. The router refuses a join when a member has the same normalized URL.
- On the local target, `run` reports the shared library that the engine binary cannot load, such as `libgomp.so.1` on a minimal container image. The local fleet prerequisites list the system dependencies of the CPU build.

### Security

- A container exits with status 1 before it starts its application when a required credential file is missing or empty. Before this change, a container on an SSH host started without the credential, and a pod started with an empty Secret value.

## [0.53.0] - 2026-12-04

### Added

- The local target runs on Apple silicon macOS with Metal. Both dev templates pin a llama.cpp macOS arm64 build.

### Changed

- The release images ship updated Python dependencies, including FastAPI 0.165.0, Starlette 1.10.0 and uvicorn 0.55.0.

## [0.52.1] - 2026-12-04

### Fixed

- The router and the attestation sidecar failed every request when installed with OpenTelemetry API 1.46.0. FastAPI's built-in telemetry is now off.

## [0.52.0](https://github.com/athrael-soju/Narwhal/compare/v0.50.0...v0.52.0) (2026-12-04)

Security hardening, improved deployment reliability and router failover.

### Breaking changes

- Existing fleets require redeployment.
- Router inspection and monitoring endpoints require authentication.
- Engine credentials are now file-based.
- Legacy deployment commands and configurations have been removed.

### Security

- Cryptographically signed engine attestations.
- Protection against stale router commands.
- TLS support for SSH deployments.

### Added

- NVLink support for SGLang KV transfers.
- Resumable engine calibration.

### Fixed

- Router failover and lease renewal handling.
- Deployment recovery and profiling reliability.
- Engine placement under first-token deadline violations.

### Known issues

- Request failures during router failover under heavy decode workloads ([#912](https://github.com/athrael-soju/Narwhal/issues/912)).

See the [upgrade guide](https://athrael-soju.github.io/Narwhal/operate/upgrade/) before upgrading.

## [0.50.0](https://github.com/athrael-soju/Narwhal/compare/v0.13.0...v0.50.0) (2026-12-01)

Adds `narwhal deploy`, which takes SSH hosts, a Kubernetes cluster or a workstation from a fleet file to a serving fleet, and `narwhal fleet` to operate it. Replaces `tools/deployment/`, the `.env` deployment variables, the fleet control service and the `narwhal dev` lifecycle subcommands. See [Upgrading from 0.13.0](#upgrading-from-0130).

### Deployment

A `NarwhalFleet` file describes the fleet on every target. Secrets go in `narwhal-fleet-secrets.yaml`.

- `narwhal deploy init` discovers the hosts over SSH and writes both files. `--router-pair` adds a standby router, HAProxy and a witness on a third host. `--interface` sets the serving interface.
- `narwhal deploy plan` reports what a later stage would refuse without changing the hosts: port conflicts, UCX port ranges, the checkpoint directory, GPU passthrough, the first-token budget, router–witness clock skew and malformed addresses.
- `narwhal deploy run` runs the stages: discover, install, validate engines, qualify fabric, attest, profile and preflight, serve and measure. An interrupted run resumes at its stage. After a fleet file edit, it reruns only the affected stages.
- `status`, `down` and `tunnel` inspect, stop and forward to a deployed fleet.
- Hosts need Docker and a GPU runtime, not Python.
- `--target local` runs a fleet on one Linux or WSL2 workstation, for `narwhal dev ask`, `watch` and `demo`.

### Kubernetes

The `narwhal` Helm chart (`oci://ghcr.io/athrael-soju/charts/narwhal`) installs the `NarwhalFleet` CRD, a controller, RBAC, an admission policy, ServiceMonitors and optionally Prometheus and Grafana.

- The controller runs the stages as Jobs from `kubectl apply` or `narwhal deploy --target kubernetes`, pins each engine pod to its measured node and reports progress in the fleet's status.
- The admission policy requires images pinned by digest.
- `spec.engines.tolerations` and `spec.engines.gpusPerEngine` support tainted GPU pools and multi-GPU engines.
- Traffic enters through HAProxy, a Gateway API `HTTPRoute` or an `InferencePool`.
- The API, `narwhal-inference.com/v1alpha1`, is experimental. Requires Kubernetes 1.35 or later.

### Operating a fleet

- `narwhal fleet status`, `drain`, `readmit` and `reset` on every target.
- `narwhal fleet watch` shows engine roles, load, TTFT and TPOT at p50 and p95, throughput and role switches live, for fleets on SSH hosts.
- In a router pair, the standby takes over through the witness's lease. A router that loses its lease fences itself (`/health` 503, exit 3) and restarts as standby. The handoff is signed.
- An engine that refuses a connection leaves placement until it attests again.

### Security

- A cosign-signed `narwhal-release-manifest.json` pins every image by digest. Images carry SBOMs and SLSA provenance. On SSH hosts, `narwhal deploy` verifies the manifest before contacting a host.
- The router, sidecar, `narwhal-check` and `narwhal-profile` check the engine's process identity on each new connection and send the engine key only to the attested process.
- The router token and engine key need at least 32 random bytes. Kubernetes refuses a weak engine key before any stage.
- Engine and container output is redacted.
- Anonymous Grafana access is loopback only.

### Monitoring

- Every fleet runs Prometheus and Grafana. Engines that require the key for `/metrics` are scraped through their sidecar.
- The dashboard leads with SLO attainment, router state and per-engine load.
- Metrics contract version 4. New alerts: `NarwhalNoRouterReady`, `NarwhalWatchdog`.

### Upgrading from 0.13.0

1. Install 0.50.0 and [cosign](https://docs.sigstore.dev/cosign/system_config/installation/) v3.
2. Run `narwhal deploy init` against your hosts. `plan` and `run` refuse `.env` and the `NARWHAL_*` deployment variables, and name the fleet file field that replaces each.
3. Run `narwhal deploy plan`, then `narwhal deploy run`.

The handoff format changed: stop both routers of a 0.13.0 pair before starting 0.50.0. [Upgrading a fleet](https://athrael-soju.github.io/Narwhal/operate/upgrade/#upgrade-manually-started-routers) covers fleets deployed by hand. #529 and #675 list each breaking change with its upgrade step.

### ⚠ Breaking changes

- Removed: `tools/deployment/`, `tools/measurement/load_trial.py`, the fleet control service and its console, the `.env` file and the `NARWHAL_*` deployment variables.
- `narwhal dev setup`, `init`, `up`, `verify`, `status` and `down` are replaced by `narwhal deploy --target local`. `--instance` is now `--run`, and results report `data.run`.
- `init`, `plan` and `run` on SSH hosts need `cosign` and the manifest's signature bundle, or `--skip-signature-check`.
- Hosts need rootful Docker. Unknown SSH host keys are refused.
- The router requires `NARWHAL_ROUTER_TOKEN`. Handoff format version 2. `/health` returns 503 when fenced. Control bodies over 64 KiB get 413. Drain returns 409 without a complete engine contract.
- `launch.json` adds `served_model_name`: prepare 0.13.0 launch directories again. `ucx_rdma` refuses `transfer.gpu_tls: cuda`.
- Keyed engines are scraped through their sidecar, so their `instance` label is the sidecar's address.
- `narwhal_slo_seconds` adds an `origin` label. Grafana's admin password is random.
- `plan` refuses more inputs. Deploy errors name the subcommand. A refused `down --delete` exits 2. An unreachable host reports `failed_gate`.

### Known limitations

- The Kubernetes operator is experimental. A new release redeploys from the `images` stage, with no rolling upgrade.
- After a host reboot, engines stay down until `narwhal deploy run` runs again.
- `plan` does not check free disk space or GPU memory.
- The router pair, the witness and engine restarts under load are not yet qualified live on this release (#677).

## [0.13.0](https://github.com/athrael-soju/Narwhal/compare/v0.12.0...v0.13.0) (2026-11-26)


### Features

* **dev:** `narwhal dev demo` starts the fleet when it is not up, then sends long replies and long prompts for 30 seconds each while the live view shows the engines change roles, and reports the requests, role switches and final split. ([#480](https://github.com/athrael-soju/Narwhal/issues/480)) ([3afd653](https://github.com/athrael-soju/Narwhal/commit/3afd6536cf587ef07288e8a34af730fe14a6f05b))
* **dev:** `narwhal dev watch` draws each engine's role history across the terminal's width with a mark at each role switch, shows the Narwhal logo when the terminal is tall enough, and names the role controller's last decision and its reason. The `--once` frame gains a `controller` field. ([#476](https://github.com/athrael-soju/Narwhal/issues/476)) ([6c92325](https://github.com/athrael-soju/Narwhal/commit/6c923253dd93c7be3435d88a140eb4a5445b9d4d))


### Fixes

* **dev:** `narwhal dev ask` with one prompt decodes greedily unless the template sets a temperature, so the same prompt gets the same reply. ([#480](https://github.com/athrael-soju/Narwhal/issues/480)) ([3afd653](https://github.com/athrael-soju/Narwhal/commit/3afd6536cf587ef07288e8a34af730fe14a6f05b))
* **dev:** `narwhal dev` sizes llama.cpp engine threads by a container's CPU quota, so engines under `docker run --cpus` or a Kubernetes CPU limit no longer oversubscribe it. ([#479](https://github.com/athrael-soju/Narwhal/issues/479)) ([c5c64a0](https://github.com/athrael-soju/Narwhal/commit/c5c64a031e181bcf37ca455f127b2368c1f2711d))


### Documentation

* The README opens with a recording of `narwhal dev`, an "Open in GitHub Codespaces" button and the evaluation's results. The repository's dev container runs `make setup`, so a codespace runs `narwhal dev` on the CPU without installing anything. ([#477](https://github.com/athrael-soju/Narwhal/issues/477)) ([32b33c3](https://github.com/athrael-soju/Narwhal/commit/32b33c357cf75274ac60125c6dc32bdf531d05a5))
* The README's recording and "Trying it" commands go step by step: `up`, `ask`, then `demo`. ([#480](https://github.com/athrael-soju/Narwhal/issues/480)) ([3afd653](https://github.com/athrael-soju/Narwhal/commit/3afd6536cf587ef07288e8a34af730fe14a6f05b))

## [0.12.0](https://github.com/athrael-soju/Narwhal/compare/v0.11.0...v0.12.0) (2026-11-26)


### ⚠ BREAKING CHANGES

* **serving:** A client that matched type `standby` during a hold on the lease holder now receives `not_ready`.
* **lifecycle:** The router refuses an engine whose model files differ from the rest of the fleet. Engines from earlier releases do not report their model files, so they cannot share a fleet with 0.12.0 engines. Upgrading therefore takes the whole fleet out of service at once (docs/operate/04-Upgrade-and-Validate.md, "Upgrading to model file digests").
* **profiling:** SGLang `narwhal-profile --only` sweeps require `--router-url`, or `--no-router` when no router serves the engines.
* **serving:** A router without the lease answers `GET /narwhal/engines`, `/lifecycle`, `/state`, `/handoff` and `/targets` with HTTP 503 instead of its own snapshot. A request with `X-Narwhal-Diagnostic: true` still gets a standby's state and lifecycle.
* **observability:** Metrics contract 3: each `/metrics` counter covers one router process and restarts at 0 when that process restarts, including on `--resume`. Deployment totals stay in `/narwhal/state`. `make observe` for a router pair requires `NARWHAL_TARGETS_URL`.

### Features

* **calibration:** `narwhal-check --calibrate-first-token --pairs-with MEMBER --router-url URL` calibrates a joining engine one member at a time while the other members serve clients. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **deployment:** The deploy path can deploy a vLLM fleet from a GGUF model file. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **dev:** `narwhal dev init --gpus` runs each engine on its own GPU, so a dev fleet can join and remove engines. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **fleet-control:** Join and Leave actions. Restore baseline returns engines that left and removes engines that joined. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **lifecycle:** A drain with `restart: false` holds a running engine out of placement and readmits the same process. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **lifecycle:** Join, readmission, `finalize-fleet` and preflight refuse an engine whose model files differ from the fleet's. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **observability:** Request outcomes draws not-ready refusals as `rejected (not ready)`, apart from `rejected (capacity)`. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **observability:** The router exports the membership generation and join and leave outcomes. The dashboard marks membership changes and keeps a departed engine's history. `make observe` scrapes both routers of a pair. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **profiling:** `narwhal-profile --copy-from MEMBER --only NEW` gives a new engine the measured profile of a member without a sweep, when the engine's launch, model files and KV capacity match the member's. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **serving:** A lease holder that is not ready answers HTTP 503 with type and code `not_ready` and the cause in `reason`. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **serving:** The router adds and removes engines while it runs, through `GET`, `POST` and `DELETE /narwhal/engines`. A joining engine receives work only after it passes the contract, profile, calibration and readmission checks. A leaving engine drains before the router removes it. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **sglang:** On SGLang 0.5.23 and later, engines launch with the overlap scheduler and FlashInfer decode attention. ([#440](https://github.com/athrael-soju/Narwhal/issues/440)) ([5af93bc](https://github.com/athrael-soju/Narwhal/commit/5af93bcab9d76e7d2b54acb7610ed319e18a816f))


### Fixes

* **calibration:** First-token calibration asks for at least two output tokens per request, so it completes at the longest input length. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **dev:** `narwhal dev init` reads the interface address without the `ip` command, so the TensorRT-LLM container no longer needs `iproute2`. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **ha:** A lease holder stopped with SIGTERM keeps serving for `--shutdown-drain` seconds, 0.5 by default, after its readiness fails, so HAProxy no longer returns 502 during a takeover. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **ha:** The shipped HAProxy configuration holds requests through a router takeover instead of returning 503, also when the stopped router restarts at once as standby. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* **profiling:** An SGLang profiling sweep refuses to run until the router confirms that the peer it switches is out of service. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))


### Documentation

* **deploy:** Fabric qualification shows how to send KV between engines of one host over their HCAs. ([#475](https://github.com/athrael-soju/Narwhal/issues/475)) ([0b29dfc](https://github.com/athrael-soju/Narwhal/commit/0b29dfc4c897fe9ce3e7526f6836ae21425b1a8a))
* **membership:** New pages for the engine membership HTTP API and for joining and removing engines. ([#454](https://github.com/athrael-soju/Narwhal/issues/454)) ([b9712fe](https://github.com/athrael-soju/Narwhal/commit/b9712fe55fb6c70029c0485c05e9ce973338e952))
* The `narwhal dev` command reference is linked from the dev pages and `narwhal dev --help`. ([#443](https://github.com/athrael-soju/Narwhal/issues/443)) ([c9ff72f](https://github.com/athrael-soju/Narwhal/commit/c9ff72f55a188d98a641af9f82d76fba45b1a375))

## [0.11.0](https://github.com/athrael-soju/Narwhal/compare/v0.10.0...v0.11.0) (2026-11-22)


### Features

* **observability:** show the NVIDIA logo mark for TensorRT-LLM engines ([#437](https://github.com/athrael-soju/Narwhal/issues/437)) ([40e2c33](https://github.com/athrael-soju/Narwhal/commit/40e2c338165a0104b6b22ae013a2c5a219025a5b))
* TensorRT-LLM engine backend (milestone 25) ([#425](https://github.com/athrael-soju/Narwhal/issues/425)) ([28cba69](https://github.com/athrael-soju/Narwhal/commit/28cba69218e642a275fff8d9baf2973a57c1dd29))


### Fixes

* **serving:** release the router lease when shutdown starts ([#436](https://github.com/athrael-soju/Narwhal/issues/436)) ([8980147](https://github.com/athrael-soju/Narwhal/commit/898014736318f1e415548a2d4e02b082adef87b8))
* SGLang role-switch transfers, profiler role restore and decode spread ([#434](https://github.com/athrael-soju/Narwhal/issues/434)) ([8ae03b0](https://github.com/athrael-soju/Narwhal/commit/8ae03b0bd678ee4ac4e128c313593abbc5d046a6))


### Documentation

* name TensorRT-LLM on the llama.cpp page and the shutting-down router state ([#439](https://github.com/athrael-soju/Narwhal/issues/439)) ([d7566f0](https://github.com/athrael-soju/Narwhal/commit/d7566f0e81125f03db2cc669f4201208285d3845))
* **operate:** name the readmission error a stopped sidecar causes in the whole-wave drill ([#432](https://github.com/athrael-soju/Narwhal/issues/432)) ([bce4af3](https://github.com/athrael-soju/Narwhal/commit/bce4af3800d6468a242b784b210af8d1e1d75153))
* pre-release sweep of the operator and reference pages ([#438](https://github.com/athrael-soju/Narwhal/issues/438)) ([40a15c1](https://github.com/athrael-soju/Narwhal/commit/40a15c106a33207d22858edc0cb9b845e37419ee))

## [0.10.0](https://github.com/athrael-soju/Narwhal/compare/v0.9.0...v0.10.0) (2026-11-21)


### Features

* `controller.reactive.decode_recovery` schedules an early evaluation of a move to decode after a `slot_wait` refusal ([5b8d174](https://github.com/athrael-soju/Narwhal/commit/5b8d1746b9218078506ec92173f88233d0bf56ee))
* `serving.prefill_on_decode` lets placement borrow a decode-role engine for a prefill leg when every prefill-role engine misses the TTFT budget, and the journal records `prefill_role` ([5b8d174](https://github.com/athrael-soju/Narwhal/commit/5b8d1746b9218078506ec92173f88233d0bf56ee))
* `tools/measurement/trace_convert.py` writes public timestamped traces as `mooncake_trace` files ([5b8d174](https://github.com/athrael-soju/Narwhal/commit/5b8d1746b9218078506ec92173f88233d0bf56ee))
* a queued request whose decode-slot wait would pass its TTFT budget is refused with reason `slot_wait`, and the journal's admission price records the wait ([2bbe619](https://github.com/athrael-soju/Narwhal/commit/2bbe619378151473650d90b68c29387321f4e3b6))
* decode profiles reach each engine's sequence limit, and preflight warns when a profile stops short of it ([2bbe619](https://github.com/athrael-soju/Narwhal/commit/2bbe619378151473650d90b68c29387321f4e3b6))


### Fixes

* a concurrent decode leg holds its decode seat from placement until its prefill completes plus its decode time, and refused or queued decode work counts as decode demand ([2bbe619](https://github.com/athrael-soju/Narwhal/commit/2bbe619378151473650d90b68c29387321f4e3b6))
* **observability:** recreate Prometheus when make observe stages a new config ([#428](https://github.com/athrael-soju/Narwhal/issues/428)) ([9b649f8](https://github.com/athrael-soju/Narwhal/commit/9b649f883063f70c5a1b5f2f8ad8650b8d604533))
* role control sees a decode shortfall on the confirmation span as well as the window, and prices arriving prefill work by each prompt's share of a batch ([2bbe619](https://github.com/athrael-soju/Narwhal/commit/2bbe619378151473650d90b68c29387321f4e3b6))

## [0.9.0](https://github.com/athrael-soju/Narwhal/compare/v0.8.0...v0.9.0) (2026-11-14)


### Features

* `narwhal dev ask` sends prompts through the fleet and reports latency, throughput and the engines that served each request ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))
* `narwhal dev up` sets up and starts a llama.cpp fleet on one Linux or WSL2 workstation, on an NVIDIA GPU or the CPU alone, and `narwhal dev down --remove` stops it and deletes its files ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))
* `narwhal dev watch` shows each engine's role and load, latency, throughput and role switches in a live terminal view ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))
* llama.cpp engine backend: prefill and decode run on separate llama-server processes, each request's KV cache moves between them through slot files, and the router switches engine roles under load ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))
* the small vLLM and SGLang dev templates state GPU memory in MiB and run on GPUs with about 8 GiB and 10 GiB free ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))


### Fixes

* a native engine's identity holds when the host clock is corrected, as under WSL2 ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))


### Documentation

* quick start, live view and llama.cpp engine pages ([7de19ff](https://github.com/athrael-soju/Narwhal/commit/7de19ffdf82df0e2e12c602f92ff918426704cbb))

## [0.8.0](https://github.com/athrael-soju/Narwhal/compare/v0.7.0...v0.8.0) (2026-10-20)


### Features

* operator visibility and setup ([#384](https://github.com/athrael-soju/Narwhal/issues/384)) ([3261c0d](https://github.com/athrael-soju/Narwhal/commit/3261c0db09242499ab57ec75108a4ddf8f00737e))
* reuse still-valid calibrations and profiles ([#373](https://github.com/athrael-soju/Narwhal/issues/373)) ([0181298](https://github.com/athrael-soju/Narwhal/commit/0181298dae294b8eb9ffddd500a4e516564bb023))
* take prefill capacity back on load surges and fix decode pressure and seat placement ([#364](https://github.com/athrael-soju/Narwhal/issues/364)) ([d4ee7b0](https://github.com/athrael-soju/Narwhal/commit/d4ee7b0d0443fb7ecca4f2ff4348983056535aaa))


### Fixes

* ship characterization golden records in the sdist ([#371](https://github.com/athrael-soju/Narwhal/issues/371)) ([5a0ae2e](https://github.com/athrael-soju/Narwhal/commit/5a0ae2e95f4dbb0479f22b8b301c2c68741c2a9a))
* ship docs walkthroughs in the sdist and widen stage test budgets ([#369](https://github.com/athrael-soju/Narwhal/issues/369)) ([4c08716](https://github.com/athrael-soju/Narwhal/commit/4c087164d10f8e39add958c9ac79e48d7ed3aad9))

## [0.7.0](https://github.com/athrael-soju/Narwhal/compare/v0.6.0...v0.7.0) (2026-10-12)


### Features

* SGLang engine backend and engine-neutral backend interfaces ([#336](https://github.com/athrael-soju/Narwhal/issues/336)) ([c7ccf28](https://github.com/athrael-soju/Narwhal/commit/c7ccf2852f207e00b94c1acea2a30ff42307e7e9))


### Documentation

* fit fleet walkthrough to viewport ([#330](https://github.com/athrael-soju/Narwhal/issues/330)) ([0457952](https://github.com/athrael-soju/Narwhal/commit/0457952c34c956489b475b89394417d6bdcae130))
* replace dashboard screenshots with a walkthrough ([#333](https://github.com/athrael-soju/Narwhal/issues/333)) ([055f547](https://github.com/athrael-soju/Narwhal/commit/055f547fc565c7c807fac9669985cb5ff27e24b5))
* trim duplicated documentation ([#325](https://github.com/athrael-soju/Narwhal/issues/325)) ([cdeadb8](https://github.com/athrael-soju/Narwhal/commit/cdeadb8ebc9ca38126e5d3e88426680b02b7e438))

## [0.6.0](https://github.com/athrael-soju/Narwhal/compare/v0.5.0...v0.6.0) (2026-10-10)


### Features

* fleet control service ([#301](https://github.com/athrael-soju/Narwhal/issues/301)) ([f1f1164](https://github.com/athrael-soju/Narwhal/commit/f1f116473b9ff4c9e92a6a3bfbd23c699dfaf6a6))
* qualified admission, queueing and retries ([#312](https://github.com/athrael-soju/Narwhal/issues/312)) ([05df12f](https://github.com/athrael-soju/Narwhal/commit/05df12f02ed113a2d661a2d8571fdb56557aa347))
* redesign the fleet control console as a standalone page linked from Grafana ([#313](https://github.com/athrael-soju/Narwhal/issues/313)) ([4d7be2e](https://github.com/athrael-soju/Narwhal/commit/4d7be2e32c6523c4a9b6ab10470fcd017b5053d7))


### Documentation

* align the docs index with the README ([#284](https://github.com/athrael-soju/Narwhal/issues/284)) ([00a288e](https://github.com/athrael-soju/Narwhal/commit/00a288e901062182c7aa1cd6e14dc34111b29233))
* remove the Recognition page ([#311](https://github.com/athrael-soju/Narwhal/issues/311)) ([690ad5e](https://github.com/athrael-soju/Narwhal/commit/690ad5ee9adf0ff3e642726770793b58566b7cd8))

## [0.5.0](https://github.com/athrael-soju/Narwhal/compare/v0.4.1...v0.5.0) (2026-10-05)


### ⚠ BREAKING CHANGES

* engine-role environments drop NARWHAL_ENGINE_LAUNCHER and NARWHAL_ENGINE_LAUNCHER_SHA256; run engine actions with narwhal-engine. The attestation contract tool runs as python -m narwhal.deployment.attestation_contract.cli.
* concurrent first-token calibration with measured and reused reporting ([#242](https://github.com/athrael-soju/Narwhal/issues/242))

* split oversized modules by concern ([#252](https://github.com/athrael-soju/Narwhal/issues/252)) ([e29cadc](https://github.com/athrael-soju/Narwhal/commit/e29cadc484cdc09a81eb4522361771acb8f735e3)), closes [#239](https://github.com/athrael-soju/Narwhal/issues/239)


### Features

* colour dashboard series by meaning ([#270](https://github.com/athrael-soju/Narwhal/issues/270)) ([9212382](https://github.com/athrael-soju/Narwhal/commit/9212382d703c3d6590f8bc5a1ad06cfe9c671ba2))
* concurrent first-token calibration with measured and reused reporting ([#242](https://github.com/athrael-soju/Narwhal/issues/242)) ([683b83b](https://github.com/athrael-soju/Narwhal/commit/683b83baaf29e0cb41207f415b57fc92ae488964))
* enhance reactive policy to manage unsettled evaluations and departure leads ([#251](https://github.com/athrael-soju/Narwhal/issues/251)) ([4712899](https://github.com/athrael-soju/Narwhal/commit/47128997188aada12829831c81e360af2f605eb2))
* faster role changes and slot-aware decode admission ([#234](https://github.com/athrael-soju/Narwhal/issues/234)) ([55f7854](https://github.com/athrael-soju/Narwhal/commit/55f78541ca2766e7969641be5ddd8051ad2eedea))
* make AIPerf 0.13.0 the documented benchmark client ([#280](https://github.com/athrael-soju/Narwhal/issues/280)) ([cadcc87](https://github.com/athrael-soju/Narwhal/commit/cadcc8730cc341069d54b556f1432d7951ddc161)), closes [#271](https://github.com/athrael-soju/Narwhal/issues/271)
* router data-plane throughput ([#267](https://github.com/athrael-soju/Narwhal/issues/267)) ([1be680b](https://github.com/athrael-soju/Narwhal/commit/1be680bc4bf357afcbb5f40a77f3c9b6d2ad521d))


### Fixes

* check idle engine connections with poll() ([#281](https://github.com/athrael-soju/Narwhal/issues/281)) ([714adb7](https://github.com/athrael-soju/Narwhal/commit/714adb74a4c9c689ab2bc1ec4e375cdc09777f6a))
* keep a departure leading through one evaluation below the margin ([#250](https://github.com/athrael-soju/Narwhal/issues/250)) ([551fa2f](https://github.com/athrael-soju/Narwhal/commit/551fa2f0070f80a8ca6087dc491d2b08b1692e33))
* pin Narwhal dev to vLLM 0.30.0 ([#269](https://github.com/athrael-soju/Narwhal/issues/269)) ([25f5383](https://github.com/athrael-soju/Narwhal/commit/25f5383cb6f57059e96b0ea63a1c83ae6db99771))
* use one red across the dashboard ([#279](https://github.com/athrael-soju/Narwhal/issues/279)) ([37b5f5b](https://github.com/athrael-soju/Narwhal/commit/37b5f5b6f9f1cc53669fbbbeaa693d1cae84eba8))


### Documentation

* document resetting engine prefix caches ([#283](https://github.com/athrael-soju/Narwhal/issues/283)) ([01cc58d](https://github.com/athrael-soju/Narwhal/commit/01cc58d9f64817d069e63ccfa52bde2ec933489d))

## [0.4.1](https://github.com/athrael-soju/Narwhal/compare/v0.4.0...v0.4.1) (2026-10-02)


* release 0.4.1 ([#237](https://github.com/athrael-soju/Narwhal/issues/237)) ([977a251](https://github.com/athrael-soju/Narwhal/commit/977a2519c801f39526266855d6d7be9ac24c8ef7))


### Features

* give dashboard series one colour palette ([#235](https://github.com/athrael-soju/Narwhal/issues/235)) ([c160ad5](https://github.com/athrael-soju/Narwhal/commit/c160ad56f4ba9df3fbba6084855b468450e930f5))

## [0.4.0](https://github.com/athrael-soju/Narwhal/compare/v0.3.2...v0.4.0) (2026-10-01)


### Features

* cache-aware placement ([#227](https://github.com/athrael-soju/Narwhal/issues/227)) ([d256647](https://github.com/athrael-soju/Narwhal/commit/d256647a116ade0a1a26f3e0980df184a42a4313))

## [0.3.2](https://github.com/athrael-soju/Narwhal/compare/v0.3.1...v0.3.2) (2026-09-30)


### Documentation

* add Google Search Console verification file ([#225](https://github.com/athrael-soju/Narwhal/issues/225)) ([ded08a8](https://github.com/athrael-soju/Narwhal/commit/ded08a869919c198614f45a0fd8e556ad0ee6455))
* define milestone delivery and deployment privacy rules ([#202](https://github.com/athrael-soju/Narwhal/issues/202)) ([6255337](https://github.com/athrael-soju/Narwhal/commit/6255337074aaab68fe9fa2c34da12810e3696c4f))
* Refresh ([#223](https://github.com/athrael-soju/Narwhal/issues/223)) ([f71a178](https://github.com/athrael-soju/Narwhal/commit/f71a178c2d3f303de198e33bd0ec4de2384881b5))
* refresh README introduction and link benchmark write-up ([#217](https://github.com/athrael-soju/Narwhal/issues/217)) ([c10c3ae](https://github.com/athrael-soju/Narwhal/commit/c10c3ae1cb9e781dcbafd11cbb3af9210d843e9b))
* split Narwhal dev guide into numbered pages ([#222](https://github.com/athrael-soju/Narwhal/issues/222)) ([5f2d3fa](https://github.com/athrael-soju/Narwhal/commit/5f2d3fa4a1d98db1bd541e12e756981032a51e02))
* tighten contributor and issue-form prose ([#210](https://github.com/athrael-soju/Narwhal/issues/210)) ([8d85ed8](https://github.com/athrael-soju/Narwhal/commit/8d85ed83f6c8559d8e5f46e25111bcfafdbd7f73))

## [0.3.1](https://github.com/athrael-soju/Narwhal/compare/v0.3.0...v0.3.1) (2026-09-27)


### Fixes

* calibrate and enforce fleet timeout budgets ([#158](https://github.com/athrael-soju/Narwhal/issues/158)) ([0629f01](https://github.com/athrael-soju/Narwhal/commit/0629f0150e022c4c8d83a6c9c06e057c491f4e71))
* enforce generation-bound engine readmission and document lifecycle drills ([#161](https://github.com/athrael-soju/Narwhal/issues/161)) ([03d3ac1](https://github.com/athrael-soju/Narwhal/commit/03d3ac1c062f7d2cd5269861c77b32dd04e31460))


### Documentation

* **agent:** define operator contract and plugin boundaries ([#140](https://github.com/athrael-soju/Narwhal/issues/140)) ([b142e6a](https://github.com/athrael-soju/Narwhal/commit/b142e6ab663382a6f8106c7cc05b1b125952c200))
* clarify cancellation in deployment attainment ([#139](https://github.com/athrael-soju/Narwhal/issues/139)) ([2215401](https://github.com/athrael-soju/Narwhal/commit/2215401bb045f23f93c4ea3a3b44008f0d5d0e5a))
* remove repeated guidance and clarify benchmark scope ([27b573c](https://github.com/athrael-soju/Narwhal/commit/27b573cb034d35eae31e546c8e59135c1752ac74))

## [0.3.0](https://github.com/athrael-soju/Narwhal/compare/v0.2.1...v0.3.0) (2026-09-25)


### Features

* add four-engine WSL2 development mode ([8c5b980](https://github.com/athrael-soju/Narwhal/commit/8c5b98051ce83cfebd80149b26694842a0cbfea9))
* **cli:** add offline inspection, diagnostics and bounded lifecycle ([9df3904](https://github.com/athrael-soju/Narwhal/commit/9df390467a7494f104f2b423a75d5a95c41c0938)), closes [#122](https://github.com/athrael-soju/Narwhal/issues/122) [#123](https://github.com/athrael-soju/Narwhal/issues/123) [#124](https://github.com/athrael-soju/Narwhal/issues/124) [#125](https://github.com/athrael-soju/Narwhal/issues/125) [#126](https://github.com/athrael-soju/Narwhal/issues/126)
* **docs:** add selectable dark mode ([1c87cae](https://github.com/athrael-soju/Narwhal/commit/1c87cae8d62eb8925ff6ca1d2cd7910c234d6b86))
* link Grafana icon to Narwhal repository ([ea1d6df](https://github.com/athrael-soju/Narwhal/commit/ea1d6dfc4c5f2057310273920015d90e70bfd045))
* reproducible benchmark runs ([#55](https://github.com/athrael-soju/Narwhal/issues/55)) ([671bf35](https://github.com/athrael-soju/Narwhal/commit/671bf35bcdc2f549deff60fa29305fa11da4f179))


### Fixes

* bind profiles to live engine generations ([4ea5be0](https://github.com/athrael-soju/Narwhal/commit/4ea5be0d9ba0162052785118ce4ea9aed0a23ea7))
* **ci:** remove release build pip cache ([#77](https://github.com/athrael-soju/Narwhal/issues/77)) ([28fe2e0](https://github.com/athrael-soju/Narwhal/commit/28fe2e072b5eb1639336572d23deeada7d4ab09f))
* **ci:** validate release SHA before candidate checkout ([1976ef8](https://github.com/athrael-soju/Narwhal/commit/1976ef89089580fc40e1db4fe31ad1670bf0a7b7))
* **cli:** enforce launch checks and consistent command output ([49133c9](https://github.com/athrael-soju/Narwhal/commit/49133c9eed696de2f8d5cfc1a4b7e80ba9aa493d))
* include documentation commits in releases ([d6e84bc](https://github.com/athrael-soju/Narwhal/commit/d6e84bc32745793cd9e42f7a3e0dae48eabcc3e3))
* **serving:** hide upstream exception details from clients ([#75](https://github.com/athrael-soju/Narwhal/issues/75)) ([15482c8](https://github.com/athrael-soju/Narwhal/commit/15482c8c4450dcec28f3cf7977e317e5606783d3))


### Documentation

* clarify runbooks and align validation guidance ([#104](https://github.com/athrael-soju/Narwhal/issues/104)) ([9cfe74b](https://github.com/athrael-soju/Narwhal/commit/9cfe74bf4ca8126e7c93599a47e5ccbc596e2052))
* document issue labels and fix bug template ([d8c37a5](https://github.com/athrael-soju/Narwhal/commit/d8c37a59e8eaad9d75335fe07af3a70170803673))
* hide page edit action ([04ed085](https://github.com/athrael-soju/Narwhal/commit/04ed085dc5cb9b368c35e306b7a51104d512d340))
* refresh README installation and references ([1612192](https://github.com/athrael-soju/Narwhal/commit/1612192043f239b92ca5a28417b014e30ca2bc6c))
* remove obsolete CPU tooling references ([#52](https://github.com/athrael-soju/Narwhal/issues/52)) ([b836a91](https://github.com/athrael-soju/Narwhal/commit/b836a910f6d51d7d0064a74f23987f75e9a313b1))
* simplify fleet deployment runbook ([#92](https://github.com/athrael-soju/Narwhal/issues/92)) ([bd93aaf](https://github.com/athrael-soju/Narwhal/commit/bd93aaf43d4f0bf9f6cc1abc04dfb397701d53c8))

## [0.2.1](https://github.com/athrael-soju/Narwhal/compare/v0.2.0...v0.2.1) (2026-09-23)


### Features

* publish Narwhal distributions to PyPI ([a328d00](https://github.com/athrael-soju/Narwhal/commit/a328d00af8909220ee8c1319a9d4bf873b93da9d))

## [0.2.0](https://github.com/athrael-soju/Narwhal/compare/v0.1.0...v0.2.0) (2026-09-23)


### Features

* make first fleet deployment reproducible ([14f27f0](https://github.com/athrael-soju/Narwhal/commit/14f27f03ef9d7909afad31da18ce1fb2c4da835e))


### Fixes

* **ci:** give deployment bundle tests Git history ([33c2f9f](https://github.com/athrael-soju/Narwhal/commit/33c2f9fe6e8a220d0e04bfe4dbeb7d54c3bc875f))

## 0.1.0 (2026-09-20)

Narwhal's initial public release routes LLM inference across prefill and decode engines and changes their roles while model weights remain loaded.

### Serving and admission

- OpenAI-compatible completion and chat endpoints with streaming, input validation, and vLLM engine support.
- Profile-based request placement with predictive admission and bounded queueing.
- Optional transient retries restart the complete prefill/decode attempt before visible output. One deadline and a shared retry budget bound every original request.
- Deployment-owned engine credentials authenticate serving, profiling, preflight and lifecycle probes.
- Client cancellation releases capacity and bypasses the engine-failure counters. First-token deadlines remain active through metadata-only stream frames.
- Engine health monitoring, quarantine, ejection, and recovery of the configured prefill and decode floors.

### Fleet control

- One reactive controller moves engines between prefill and decode roles. Each decision scores the current split and its adjacent alternatives. Role pinning and minimum pool sizes constrain those changes.
- Decode capacity estimates account for active sequences and resident KV tokens. Profile coverage, demand evidence, resident work, and consolidation safety constrain role changes.
- Warm-standby control-plane handoff preserves router state across takeover.

### Deployment and validation

- Generic vLLM/NIXL `kv_both` fleet support binds one model, hardware shape and KV layout through fleet configuration, engine attestations and measured profiles. Operators own image selection and process launch.
- Kubernetes, Ansible, Terraform or site automation provisions hosts, distributes artifacts, configures routes and launches engines; Narwhal validates the running engine and KV-transfer contracts.
- Preflight checks cover engine health, process-bound compatibility, generation, profiles, SLOs, and the transfer fabric.
- Fleet schema 1 groups controller, serving, engine I/O, recovery and profile policy under
  their runtime owners. Ingress owns client identity and content capture; Narwhal owns one
  global admission budget and retains timings, identifiers, placements and outcomes.
- Profile and configuration validation reject invalid types, non-finite values, incomplete measured domains, and mismatched engine sets.
- Deployments record source identity and file digests.

### Measurement and operations

- Profiling measures per-engine prefill and decode curves; correctness canaries track exact output across live controller events.
- Per-request journals, controller state, Prometheus metrics, a Grafana dashboard, and
  engine-down alerts. One startup command derives router and engine scrape targets from the
  deployed fleet, then verifies target health and populated dashboard queries.

### Deployment qualification

- Collect per-engine profiles, live runtime evidence, exact-output canaries and deployment load results before serving client traffic.
- Validate prefix caching and speculative decoding against the selected model, engine build and KV layout before enabling them. Prefix caching requires exact-replay and continuation checks. Use whole-wave restart policy when the engine build shares peer registrations across the fleet.

See the configuration reference for defaults and the measurement guide for deployment requirements.

[Unreleased]: https://github.com/athrael-soju/Narwhal/compare/v0.55.2...HEAD
[0.55.2]: https://github.com/athrael-soju/Narwhal/compare/v0.55.1...v0.55.2
[0.55.1]: https://github.com/athrael-soju/Narwhal/compare/v0.55.0...v0.55.1
[0.55.0]: https://github.com/athrael-soju/Narwhal/compare/v0.54.0...v0.55.0
[0.54.0]: https://github.com/athrael-soju/Narwhal/compare/v0.53.1...v0.54.0
[0.53.1]: https://github.com/athrael-soju/Narwhal/compare/v0.53.0...v0.53.1
[0.53.0]: https://github.com/athrael-soju/Narwhal/compare/v0.52.1...v0.53.0
[0.52.1]: https://github.com/athrael-soju/Narwhal/compare/v0.52.0...v0.52.1
