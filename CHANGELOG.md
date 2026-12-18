# Changelog

All notable changes to Narwhal are documented in this file. Releases after 0.52.0 use the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format. Narwhal follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

<!-- towncrier release notes start -->

## [0.61.0] - 2026-12-18

### Highlights

- **Next engine builds:** The router accepts, promotes, and withdraws a next engine build through `/narwhal/engine-builds` to replace engines without stopping traffic, pairing prefill and decode engines within one build.
- **Steadier role control:** Fixed-interval steps, exact demand-window cutoffs, and objective-improving departure moves keep role evaluations on schedule and settle phase changes up to about 70 s sooner.
- **Sidecar recovery and decode resilience:** Restarted vLLM sidecars restore their prefix index (2.4 s under load on an 8-GPU B200 fleet), while the router retries SGLang transfer refreshes, prefers fresh decode paths, and lets queued decode legs wait up to 3x their first-token limit.
- **New GitHub organization and registry:** Narwhal moved to `github.com/narwhal-inference/Narwhal` and publishes new container images and the Helm chart to `ghcr.io/narwhal-inference`. Releases signed under the old owner still verify.

### Added

- The router accepts, promotes, and withdraws a next [engine build](https://docs.narwhal-inference.com/concepts/engine-lifecycle/#engine-builds) through `PUT /narwhal/engine-builds`, `POST /narwhal/engine-builds/promote`, and `DELETE /narwhal/engine-builds`. With two builds accepted, it pairs prefill and decode engines within one build, refuses role changes, and joins next-build pairs through `POST /narwhal/engine-builds/pair`.

### Changed

- The repository moved to `github.com/narwhal-inference/Narwhal`. New images and the Helm chart publish to `ghcr.io/narwhal-inference`. Releases signed under the old owner still pass the signature check.

### Fixed

- The router picks a full SGLang decode engine with a fresh handoff path over a free one with a [stale path](https://docs.narwhal-inference.com/concepts/kv-handoff/#stale-handoff-paths). With `serving.queue_capacity` above zero, the decode leg waits for a seat on the fresh engine.
- `narwhal deploy` starts each attestation sidecar with `narwhal-attest --residency-state` to save the [prefix residency index](https://docs.narwhal-inference.com/concepts/prefix-residency/#restart-of-the-sidecar) every 10 seconds. If a sidecar restarts on a running vLLM engine, it reloads the index and replays any missed batches still buffered.
- The role controller schedules each `controller.reactive.step_s` step from the previous step's start unless a monitoring pass runs late. When a pass arrives early, the controller delays only that evaluation by one `controller.monitor_interval_s` and keeps later steps on schedule.
- The role controller counts only arrivals inside each demand window, regardless of when `controller.monitor_interval_s` starts it. Load ratios a few percent below `controller.thresholds.expand` stay below the threshold, and the controller settles phase changes up to about 70 s sooner.
- The router retries an SGLang decode engine's transfer state refresh for up to 45 seconds while the engine holds KV memory for aborted transfers. The engine stays out of placement until the refresh ends, so requests avoid its [stale handoff path](https://docs.narwhal-inference.com/concepts/kv-handoff/#stale-handoff-paths).
- During a leading departure, the role controller allows later moves that leave the losing role above `controller.thresholds.expand` if they lower the projected objective. It checks these moves with the [`mixed_pressure`](https://docs.narwhal-inference.com/concepts/role-control/#rules-that-admit-a-move) rule and records them as `source_shrink`.
- A decode leg queued behind other requests on its engine waits up to three times its [first-token limit](https://docs.narwhal-inference.com/concepts/kv-handoff/#first-token-limit) instead of failing with HTTP 504. It still fails once a leg that started later on that engine gets its first token.

## [0.60.1] - 2026-12-18

### Highlights

- **Longer idle client keep-alive:** The router keeps idle client connections open for 620 s instead of 5 s, so clients such as AIPerf (300 s default) can reuse sockets without dropped requests.
- **Live role floors and urgent prefill recovery:** The role controller counts only live engines against role floors, and can move a decode engine to prefill on a projected `slo.ttft_s` miss during a departure toward decode.

### Fixed

- During a departure toward decode, the role controller can move a decode engine to prefill on a [projected `slo.ttft_s` miss](https://docs.narwhal-inference.com/concepts/role-control/#projected-ttft). The controller still enforces demand-evidence gates, and the departure continues afterward.
- The role controller counts only engines available for placement against [role floors](https://docs.narwhal-inference.com/concepts/role-control/#role-floors) (`controller.min_prefill` and `controller.min_decode`). With an engine ejected, the controller holds a move that would take decode below `controller.min_decode` and records the reason `min_decode blocks the adjacent split`.
- The router keeps idle client connections open for 620 s after a response instead of uvicorn's 5 s default. Clients reusing a connection within 620 s, such as AIPerf (300 s default), reach the router before it closes the socket.

## [0.60.0] - 2026-12-17

### Highlights

- **Engine GPU monitoring:** Prometheus scrapes per-engine GPU utilization, memory, and power from DCGM, and Grafana adds GPU busy and power columns plus a collapsed GPUs row.
- **Opening splits and faster role shifts:** Cold-starting routers move to an opening split (`controller.opening_prefill`), and updated role control completed 20 switches with 0 failed requests on an 8-GPU B200 vLLM fleet.
- **SGLang, TensorRT-LLM, and replay memory:** Narwhal enforces SGLang's attested request limit, fixes TensorRT-LLM one-token and empty-chunk streams, and cuts sidecar replay history from about 52 MiB to 5 MiB (`narwhal deploy run` re-profiles SGLang and reruns `calibrate` on SSH).
- **FP8 KV cache support:** Set `NARWHAL_KV_CACHE_DTYPE` to launch 8-bit KV caches on vLLM, SGLang, and TensorRT-LLM, while `narwhal deploy` refuses mixed backends or dtypes before starting engines.

### Added

- Prometheus scrapes [engine GPU utilization, memory, and power](https://docs.narwhal-inference.com/observe/monitoring/#scrape-the-engine-gpus) from the Data Center GPU Manager (DCGM) exporter via `spec.ssh.monitoring.gpuExporterPort`, `monitoring.gpuMetrics.enabled`, or `--engine-gpu`. Grafana adds GPU busy/power columns and a GPUs row.
- Set [`NARWHAL_KV_CACHE_DTYPE`](https://docs.narwhal-inference.com/reference/configuration/engine-launch/#launch-inputs) in `spec.engines.launch` (default `auto`) for 8-bit KV caches (`fp8` or `fp8_e4m3` on vLLM, `fp8_e4m3` on SGLang, `fp8` on TensorRT-LLM). Discovery rejects `NARWHAL_NODE_<n>_KV_CACHE_DTYPE` overrides and unsupported types, and SSH deploys reject unsupported backends.

### Changed

- `narwhal deploy` refuses mixed backends, model dtypes, or KV cache dtypes before starting engines, and `finalize-fleet` names mismatched sidecar [contract fields](https://docs.narwhal-inference.com/concepts/attestation/#the-engine-contract).
- On single-host SSH fleets over `ucx_tcp`, `narwhal deploy plan` and `run` [price KV transfers](https://docs.narwhal-inference.com/concepts/profiles/#first-token-budget-estimate) from a reused calibration instead of 3 GB/s. The calibration needs at least two lengths reaching the maximum in `spec.calibration.inputTokens`.
- Routers starting without a state handoff move decode engines once to an [opening prefill split](https://docs.narwhal-inference.com/concepts/role-control/#opening-split). Set `controller.opening_prefill` (`spec.controller.openingPrefill`), or leave `0` to derive it from profiles and `slo.tpot_s`.
- On single-host NVLink SSH fleets, `narwhal deploy init` raises `ucx_tcp` contexts to 16,384 tokens (or model context if lower). Other `ucx_tcp` fleets stay at 8,192 tokens.
- `narwhal deploy plan` and `run` price first-token KV elements at 1 byte for FP8 and 2 bytes for `auto` (ignoring `torch_dtype`). Under `auto`, both note 8-bit caches declared in `config.json` or `hf_quant_config.json`.

### Fixed

- `narwhal-profile --limits` skips decode concurrency points whose streams overlap only past the context limit, recording them in `decode_skipped` instead of failing.
- Narwhal sets `buffer_steps` to `1000` in vLLM's `--kv-events-config` and caps the sidecar at [1,000 replay batches](https://docs.narwhal-inference.com/concepts/prefix-residency/#residency-index-of-the-sidecar) (about 5 MiB instead of 52 MiB). Routers that fall behind resynchronize from `GET /v1/residency`.
- On TensorRT-LLM, the router counts empty-text `/v1/completions` stream chunks as output tokens so partial multi-byte first tokens do not hit HTTP 504.
- On TensorRT-LLM, the router serves [one-token requests](https://docs.narwhal-inference.com/concepts/kv-handoff/#sequential-connectors) directly on the prefill engine (`single_leg: true`) instead of returning HTTP 400.
- On SGLang with `NARWHAL_MAX_SEQUENCES` unset, `attest-capture` records [`max_running_requests`](https://docs.narwhal-inference.com/concepts/attestation/#sequence-limit) (even below 256) and fails if SGLang omits it. The router, `narwhal-check`, and `narwhal-profile --limits` enforce it, and the first SSH `narwhal deploy run` re-profiles SGLang and reruns `calibrate`.
- The role controller excludes leftover prefill-engine requests from decode load and allows moves while the losing role stays within `controller.thresholds.expand`. After one confirmation period plus `controller.reactive.step_s`, [later departure moves](https://docs.narwhal-inference.com/concepts/role-control/#confirmations) need one evaluation.
- The scheduler and role controller use identical rounding on Python 3.11 and 3.12+ so placement and role decisions match on threshold ties.

## [0.59.0] - 2026-12-15

### Highlights

- **Zero HTTP 504s and faster first-token delivery under load:** Extending sequential decode timeouts for projected slot waits, flushing streaming first tokens without extra loop turns, and accepting up to 16 uvloop connections per socket per turn cut HTTP 504s to 0 across sustained, decode-heavy, and burst loads on an 8-GPU B200 vLLM fleet (down from 1,187, 245, and 2,005 in 0.58.0) and raised burst attainment from 75.06% to 82.51%.
- **Non-blocking role evaluation:** Caching decode capacity lookups and bucket totals removes 0.2 to 0.4 s event loop stalls during role evaluation, cutting HTTP 429 `router saturated` refusals to 0 (down from 75 to 148 per run) on an 8-engine SGLang fleet running the Azure code trace at 61 requests/s.

### Fixed

- On uvloop, the router accepts up to 16 new connections per listening socket on each event loop turn instead of 1. During traffic bursts, newly opened connections could stall for up to about 6 s before the router read them, outside the journal's `ttft_s` and `first_byte_s`.
- Streaming responses now write HTTP headers and the first token immediately instead of waiting on extra event loop turns. Under sustained overload on eight vLLM engines, median lag from the journal's `first_byte_s` to the first token reaching the client dropped from 0.14 s to 0.02 s.
- Role evaluation caches decode capacity lookups and bucket totals so it stops stalling the router's event loop for 0.2 to 0.4 s under load. On eight SGLang engines running the Azure code trace at 61 requests/s, HTTP 429 `router saturated` refusals dropped from 75 to 148 per run to 0.
- With `serving.admission: predictive` and a sequential connector, the router extends a decode leg's first-token timeout when admission expects the request to wait for a decode slot. The extension covers the projected slot wait and slot headroom (up to the request's TTFT deadline), preventing HTTP 504 timeouts at `engine.first_token_timeout_s` when no retries remain.

## [0.58.0] - 2026-12-11

### Highlights

- **Prefill burst pricing and selective lending:** 16-prompt burst profiling (method version 3) and stricter decode-engine lending cut 256-request burst p90 TTFT to 1.63 to 1.81 s (down from 2.40 to 2.51 s) with zero HTTP 504s on an 8-GPU H100 vLLM fleet (`narwhal deploy run` re-profiles on upgrade).
- **Media validation and image prompt sizing:** Chat `messages` validation rejects untested media and unlisted external URLs with HTTP 400 (only vLLM images are accepted), and estimates image tokens from `data:` URL dimensions refined by engine counts.
- **File-descriptor resilience:** `narwhal-serve` raises its soft open-file limit at startup and isolates `EMFILE`, `ENFILE`, `ENOBUFS`, and `ENOMEM` as `503 local_resource` without ejecting healthy engines, cutting burst-load 503s to 0 (down from 25 to 404) on an 8-GPU H100 vLLM fleet.
- **Signed build provenance:** Each GitHub release attaches `narwhal-inference.intoto.jsonl` for offline verification of the wheel and source distribution with `gh attestation verify`.

### Added

- Journal request rows add `input_len_source` (`prompt`, `engine`, or `estimate`) and `input_estimate`, and `narwhal_media_length_estimates_total` counts estimated media requests. Set `serving.media_min_pixels` and `serving.media_max_pixels` (`spec.serving.mediaMinPixels` and `spec.serving.mediaMaxPixels`) to match your model's image-processor bounds.
- Releases include `narwhal-inference.intoto.jsonl` for verifying wheel and source distributions with `gh attestation verify <file> --repo athrael-soju/Narwhal --bundle narwhal-inference.intoto.jsonl`.
- `narwhal-profile` times 16-prompt bursts to record `ttft_queue_b` and `ttft_queue_c` (profiling method version 3), which the router uses to price prefill queues and role-control demand. `narwhal deploy run` re-profiles on upgrade. Roll back profile stores alongside older routers.

### Changed

- **Breaking:** Chat `messages` validation returns HTTP 400 before contacting an engine for untested media (only vLLM images are accepted), `data:` images over 178,956,970 pixels, parts with `uuid` or unknown `type`, `mm_processor_kwargs`, `media_io_kwargs`, video `data:` URLs, non-WAV/FLAC/Ogg/MP3 inline audio, and URLs outside `spec.serving.mediaDomains` (`serving.media_domains`). Remove `VLLM_MEDIA_CONNECTOR` and `VLLM_MEDIA_URL_ALLOW_REDIRECTS` from `NARWHAL_ENGINE_ENV`.
- With `spec.serving.prefillOnDecode: true` (`serving.prefill_on_decode`), decode engines lend prefill only when they beat prefill engines after decode delay plus 5% of `slo.ttft_s`, a decode slot will be free, and waiting legs keep 20% first-token slack. Decode legs on a lending engine extend `engine.first_token_timeout_s` by remaining lent-prefill time.
- Image prompt sizing estimates tokens from `data:` URL dimensions and refines weights from engine counts. On tokenization timeout (`engine.tokenize_timeout_s`) or transient errors, the router uses the estimate and omits `usage` on non-streaming responses without engine counts.
- Placement checks prefill legs against `slo.ttft_s * (1 + serving.admission_margin)` including wait time, handoff delay, and lent-prefill decode wait (`admission_price.decode_wait_s`), and excludes handoffs overlapping lent prefill from handoff delay tracking.

### Fixed

- `expected_packages` and `runtime.expected_packages` accept matching releases with any local version label (such as `2.13.0+cu130`) for unlabeled pins (`2.13.0`), while labeled pins require an exact match.
- `narwhal deploy` profiles decode engines under concurrent prefill when `spec.serving.prefillOnDecode` is `true`, reruns `profile` when toggled, and clears removed `prefillOnDecode`, `movementMargin`, `maxDecodeFitMape`, and `maxDecodeCvMape` overrides on the next deploy run.
- `narwhal-serve` raises its soft open-file limit toward the hard limit at startup. On descriptor or memory exhaustion, the router returns HTTP 503 (`local_resource`, `Retry-After: 1`), keeps healthy engines in placement, defers checks and role switches (`holds.role_switch` in `GET /narwhal/state`), and retries later.

## [0.57.0] - 2026-12-09

### Highlights

- vLLM engines default to 64 sequences (instead of 8) and enable CUDA graphs for non-GGUF models. On an 8-engine fleet from an unedited `narwhal deploy init` file, SLO attainment reached 100% at 20 requests/s (up from 67.6% to 69.3%) and 93.8% to 97.3% on the sustained load (up from 15.7% to 16.8%).
- Split prefill and decode requests support tool calls on vLLM and SGLang (`--tool-call-parser` on both, plus `--enable-auto-tool-choice` on vLLM) and `json_schema` structured output on TensorRT-LLM (`xgrammar` loads by default).
- `narwhal-check --check-output` checks response content across separate prefill and decode engines, and `narwhal deploy run --trial` runs it after the capacity trial.
- SGLang engines warm up at `temperature: 1.0` during startup so softmax kernels compile before `/health` reports ready, cutting first output on a new SGLang 1.0.0 engine pair from about 15 seconds to 0.1 to 0.16 seconds and avoiding router ejections.

### Added

- `narwhal-check --check-output` verifies response output when prefill and decode run on different engines. `narwhal deploy run --trial` runs this check at the end of the capacity trial.
- Tool calls on vLLM and SGLang. To enable them, add `--tool-call-parser` to `extra_args` on both backends, plus `--enable-auto-tool-choice` on vLLM.
- Structured output on TensorRT-LLM with `json_schema` in `response_format`.

### Changed

- **Breaking:** The router returns HTTP 400 for vLLM chat requests where `include_reasoning` is not `true`, and for TensorRT-LLM chat requests that name a function in `tool_choice`. Remove `include_reasoning` or set it to `true`, or set `tool_choice` to `auto`.
- **Breaking:** TensorRT-LLM engines load `xgrammar` by default. They fail to start if `xgrammar` doesn't support the model's tokenizer, or if the model directory has no tokenizer. For those models, set `NARWHAL_GUIDED_DECODING` to `false` in `spec.engines.launch`.
- The router counts output tokens in SGLang chat responses from the engine's `usage` field.
- vLLM engines accept 64 sequences by default instead of 8, and only GGUF models start with `--enforce-eager`. If your fleet uses the old defaults, its next deployment profiles and calibrates the engines again. To keep the old values, set `NARWHAL_MAX_SEQUENCES` to `8` and `NARWHAL_ENGINE_ARGS` to `["--gpu-memory-utilization", "0.9", "--enforce-eager"]` in `spec.engines.launch`.

### Fixed

- `narwhal-profile` skips a decode concurrency point when its longer retry would not fit in the KV cache, instead of failing with `insufficient complete-cohort intervals`.
- Prometheus fires `NarwhalPoolStarved` only when a fleet has two or more engines, because one engine cannot fill both the prefill and decode pools.
- SGLang engines run a warm-up request at `temperature: 1.0` during startup so they compile their softmax kernels before reporting healthy on `/health`. Otherwise, compiling those kernels on the first request with `temperature` above 0 can stall the engine long enough for the router to eject it.

## [0.56.0] - 2026-12-08

### Added

- Request journal rotation with `serving.max_journal_bytes` (`spec.serving.maxJournalBytes` in `NarwhalFleet`, default 256 MiB, minimum 1 MiB). When `journal.jsonl` reaches half the limit, the router rotates it to `journal.jsonl.1` and trims oversized files on startup.
- Router `PodDisruptionBudget` (`<release>-routers`, `maxUnavailable: 1`) in the Helm chart so one router stays ready during Kubernetes node drains. Disable it with `routers.disruptionBudget.enabled=false`.
- Default Kubernetes CPU and memory requests for router (`500m`, `512Mi`) and HAProxy (`100m`, `256Mi`) containers. Override them with `spec.routers.requests` and `spec.haproxy.requests`.

### Changed

- **Breaking:** Under predictive admission, the router returns HTTP 400 (`invalid_request_error`) without `retry-after` when no engine in the fleet can prefill a prompt within `slo.ttft_s * (1 + serving.admission_margin)`. For temporary prompt refusals, the router still returns HTTP 429. Shorten the prompt or raise `slo.ttft_s`.
- **Breaking:** The router accepts one prompt per completion request, requires `prompt` to be absent or empty when `prompt_embeds` is set, and returns HTTP 400 for empty prompt arrays or multi-prompt requests.
- **Breaking:** On macOS, `narwhal` tracks local processes by clock ticks since the Unix epoch so system clock changes do not hide running fleets. Stop existing local fleets with `narwhal deploy down --target local` before upgrading.
- **Breaking:** `narwhal config validate` and router startup reject non-`http://` engine URLs, empty engine IDs or model names, and negative `recovery.liveness_every` values.
- **Breaking:** `narwhal` rejects Kubernetes-only fields in SSH fleet files and reports the matching SSH setting.
- **Breaking:** SSH hosts cannot share a home directory. The `discover` stage rejects shared home directories so hosts do not overwrite each other's role files.
- **Breaking:** `NarwhalFleet` and Helm values accept `k` instead of `K` for decimal-thousand resource and volume quantities, matching Kubernetes (`Ki` is unchanged).
- When fetching a model on SSH hosts, set `modelDir` at least two levels below `/`, such as `/data/model`.

### Security

- The router omits raw engine error text from request journal entries (`error` and `attempt_failures[].error_message`) so engine responses cannot echo client prompts into logs. The router records only the phase, engine URL, and HTTP status.

### Fixed

- When all engines are ejected, the router retries recovery with 5 to 60-second backoff instead of stopping after one failure, and restores healthy prefill and decode pairs first if full-fleet validation fails. On SGLang, the router switches an unpinned engine into a missing role when all engines in one role are lost.
- On SGLang, the router waits up to 45 seconds for aborted KV transfers to release memory during a role switch and refreshes stale decode peer state before readmitting a prefill engine.
- On SGLang, the router handles single-element `prompt` arrays, applies `max_tokens` when `max_completion_tokens` is null or 0, returns HTTP 200 on empty chat completions, and cancels open prefill legs on client disconnect or drain.
- The router counts idle engines switching roles toward `min_prefill` and `min_decode`, avoids spinning below `min_decode`, waits for role switches to finish before running inference checks, and keeps engines in service during fleet-wide slowdowns.
- When an engine rejects a request with HTTP 400, 413, or 422, the router returns that status with sanitized error text instead of HTTP 502.
- The router returns HTTP 400 for malformed JSON bodies, HTTP 502 for non-JSON buffered responses, and HTTP 503 for streaming retries on router shutdown, and wakes the next queued request when a connection waiter is canceled.
- Standby routers stay on standby after a refused takeover and exit with status 3 if their lease expires mid-takeover so their supervisor restarts them as standby. `narwhal fleet` commands query routers concurrently and succeed while one router in a pair is unreachable.
- On SSH hosts, `narwhal deploy run` stops removed engines and sidecars, cleans up partial `run.json` files after an interrupted first run, keeps failed containers for `docker logs`, and stops active SSH commands on Ctrl+C.
- `narwhal deploy status` reports `not recorded` for older records and `unreadable` when Docker is unreachable, and `narwhal deploy plan` handles added or removed SSH engines without failing.
- On SSH hosts, `discover` selects the RoCE v2 address matching each engine's fabric address. On Kubernetes, `discover` preserves stopped-engine markers across resumes, and the controller recovers its own lock after a failed run-record write and returns errors when export Jobs fail.
- The `model` stage sets `0644` permissions on downloaded weights, skips unreadable `lost+found` directories, strips default ports from S3 `Host` signatures, and skips re-hashing cached weights on later runs.
- `narwhal-profile` propagates engine HTTP errors across child processes, and `narwhal-check --calibration-base` re-measures engines whose process start time changed.

## [0.55.1] - 2026-12-07

### Fixed

- When `narwhal deploy run --target local` cannot find the fabric interface, the error message lists the network interfaces on the host. Set `spec.local.interface` to a listed interface that has one IPv4 address. The default is `eth0`.

## [0.55.0] - 2026-12-07

### Added

- Deployments on SSH hosts reuse measurements from earlier releases when measurement methods are unchanged. Upgrading from 0.54.0 re-measures once, and later upgrades reuse those measurements.

### Changed

- **Breaking:** Configure clients that connect through HAProxy to use HTTP/1.1.
- **Breaking:** On SSH hosts, SGLang 1.0 requires an engine key. Set `engineKey` in the secrets file. On Kubernetes, the controller generates the key when `spec.engines.apiKeySecret` is unset.
- **Breaking:** In `ENGINE_ARGS` for SGLang, replace `--disable-cuda-graph` with `--disable-decode-cuda-graph` or `--disable-prefill-cuda-graph`.
- The tested engine images are SGLang 1.0.0 and TensorRT-LLM 1.4.0rc5. Upgrade fleets that run TensorRT-LLM 1.3.0.
- Calibration defaults to 10 samples per group. If your fleet file sets `spec.calibration.samples`, `narwhal deploy` keeps that value. Set it to 10 for faster calibration.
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
- `narwhal-check --calibrate-first-token` prints the time it spent switching engine roles, measuring prefill, and measuring decode, and records it in the `seconds` field of the calibration file.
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

[Unreleased]: https://github.com/narwhal-inference/Narwhal/compare/v0.61.0...HEAD
[0.61.0]: https://github.com/narwhal-inference/Narwhal/compare/v0.60.1...v0.61.0
[0.60.1]: https://github.com/athrael-soju/Narwhal/compare/v0.60.0...v0.60.1
[0.60.0]: https://github.com/athrael-soju/Narwhal/compare/v0.59.0...v0.60.0
[0.59.0]: https://github.com/athrael-soju/Narwhal/compare/v0.58.0...v0.59.0
[0.58.0]: https://github.com/athrael-soju/Narwhal/compare/v0.57.0...v0.58.0
[0.57.0]: https://github.com/athrael-soju/Narwhal/compare/v0.56.0...v0.57.0
[0.56.0]: https://github.com/athrael-soju/Narwhal/compare/v0.55.1...v0.56.0
[0.55.1]: https://github.com/athrael-soju/Narwhal/compare/v0.55.0...v0.55.1
[0.55.0]: https://github.com/athrael-soju/Narwhal/compare/v0.54.0...v0.55.0
[0.54.0]: https://github.com/athrael-soju/Narwhal/compare/v0.53.1...v0.54.0
[0.53.1]: https://github.com/athrael-soju/Narwhal/compare/v0.53.0...v0.53.1
[0.53.0]: https://github.com/athrael-soju/Narwhal/compare/v0.52.1...v0.53.0
[0.52.1]: https://github.com/athrael-soju/Narwhal/compare/v0.52.0...v0.52.1
