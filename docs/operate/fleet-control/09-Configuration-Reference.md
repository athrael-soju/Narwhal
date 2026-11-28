---
description: Every key in the fleet control service's private configuration, the hook contract, and the environment each hook command receives.
---

# Configuration reference

The fleet control service reads its private configuration from `config/fleet-control.local.json`, or from the file named by `--config` or `NARWHAL_CONTROL_CONFIG`. To create it, follow [Setting up the control service](01-Set-Up-the-Service.md).

The service validates the whole file at startup and reports every problem in one message. It rejects unknown keys at every level. Relative paths resolve against the directory where the service starts.

## Top-level keys

| Key              | Default                  | Meaning                                                                                             |
| ---------------- | ------------------------ | --------------------------------------------------------------------------------------------------- |
| `host`           | `127.0.0.1`              | Listener address. Must be a loopback address or `localhost`                                         |
| `port`           | `8020`                   | Listener port, `1` through `65535`                                                                  |
| `token_env`      | `NARWHAL_CONTROL_TOKEN`  | Environment variable that holds the bearer token                                                    |
| `runs_dir`       | `runs/fleet-control`     | Directory for the action log and session run records                                                |
| `fleet`          | `NARWHAL_FLEET` when set | Absolute path of the baseline fleet configuration file. Required when `NARWHAL_FLEET` is unset      |
| `hooks`          | none; required           | Hook commands by name                                                                               |
| `router`         | see [Router](#router)    | The router or router pair whose state, lifecycle and readiness routes the service calls             |
| `prometheus_url` | absent                   | Prometheus base URL, `http` or `https`, that the service asks for firing alerts                     |
| `load`           | absent                   | AIPerf settings and the workload library. Without it, load-job routes refuse requests or are absent |
| `console`        | absent                   | Grafana settings for the console. Without it, the console shows no charts or dashboard links        |

The bearer token in `token_env` must be at least 32 characters long, without leading or trailing whitespace.

## Hooks

Each entry under `hooks` names one command. An action whose hook is missing, for example after a misspelled hook name, reports `no '<name>' hook is configured`. Each entry has these keys:

| Key         | Default | Meaning                                                                                |
| ----------- | ------- | -------------------------------------------------------------------------------------- |
| `argv`      | none    | Command and arguments, a non-empty list of non-empty strings                           |
| `timeout_s` | `900`   | Seconds before the service stops the command, a finite number above `0`                |

The service runs these hooks:

| Hook             | Runs for                              | Must                                                                                        |
| ---------------- | ------------------------------------- | ------------------------------------------------------------------------------------------- |
| `engine_pause`   | Engine pause                          | Pause the engine named by `NARWHAL_CONTROL_ENGINE`                                          |
| `engine_resume`  | Engine resume, restoring the baseline | Resume that engine                                                                          |
| `engine_stop`    | Engine stop                           | Stop that engine. The reference engine hook does not, so this needs a hook of your own, for engines whose sidecars do not serve the attestation contract |
| `engine_start`   | Engine start, restoring the baseline  | Start that engine. As for `engine_stop`, the reference engine hook does not                 |
| `router_restart` | Overlay, restoring the baseline       | Restart the router with the fleet configuration at `NARWHAL_CONTROL_FLEET`. On a pair, restart both routers, the standby first, each with a copy of that file on its host |
| `cold_restart`   | Cold restart                          | Restart every engine and the router with the fleet configuration at `NARWHAL_CONTROL_FLEET`. On a pair, restart both routers |

### Hook execution

A hook succeeds when it exits `0` within its timeout. The service runs each hook in its own process group with standard input closed, and writes the hook's standard output and standard error to a log in the session directory. At the timeout, the service sends SIGTERM to the process group, then SIGKILL 5 seconds later.

Each hook inherits the service's environment, minus the bearer token variable, plus these variables:

| Variable                     | Set for                          | Value                                                                      |
| ---------------------------- | -------------------------------- | -------------------------------------------------------------------------- |
| `NARWHAL_CONTROL_SESSION`    | Every hook                       | Session ID                                                                 |
| `NARWHAL_CONTROL_RUN_DIR`    | Every hook                       | Absolute path of the session directory                                     |
| `NARWHAL_CONTROL_BASELINE`   | Every hook                       | Absolute path of the session's copy of the baseline fleet configuration    |
| `NARWHAL_CONTROL_ACTION`     | Engine hooks                     | `pause`, `resume`, `stop` or `start`                                       |
| `NARWHAL_CONTROL_ENGINE`     | Engine hooks                     | Engine ID                                                                  |
| `NARWHAL_CONTROL_ENGINE_URL` | Engine hooks                     | The engine's `url` from the router's membership. For an engine that restore brings back, or a router that lacks the membership route, the service uses the baseline entry's `url`. Empty when unset |
| `NARWHAL_CONTROL_FLEET`      | `router_restart`, `cold_restart` | Absolute path of the fleet configuration the restarted processes must load |

Hooks run in the service's working directory, so relative paths in `argv` resolve against it.

At startup the service checks each hook's command and refuses to start, with exit status `2`, when:

- the executable does not exist: a path with `/` is resolved from the working directory, and a bare name from `PATH`
- a `python -m <module>` hook names a module that the hook's interpreter, run from the working directory, cannot find with `importlib.util.find_spec`
- a hook names a module of `tools.fleet_control`, which moved to `narwhal.fleet_control`, as [Upgrading from 0.13](01-Set-Up-the-Service.md#upgrading-from-013) describes

### Reference engine hook

`src/narwhal/fleet_control/engine_hook.py` pauses and resumes the engine containers that `narwhal-engine` launches, for every engine backend that runs in a container, and refuses native launches. Use it for `engine_pause` and `engine_resume`, and pass the hook name without `engine_` as the action:

```json
"engine_pause": {
  "argv": [".venv/bin/python", "-m", "narwhal.fleet_control.engine_hook",
           "--launch-dirs", "config/fleet-control.launch-dirs.json", "pause"],
  "timeout_s": 60
}
```

The hook does not stop or start an engine. A container that Docker starts again has a new start time, so its attestation sidecar answers HTTP 503 `engine process changed` and `narwhal-engine` will not attest it again. Bring a stopped engine back with `narwhal deploy run`, which relaunches it from a fresh, attested launch and readmits it, as [On a fleet that `narwhal deploy` runs](../03-Restart-Engines.md#on-a-fleet-that-narwhal-deploy-runs) describes. The hook refuses `stop` and `start` with exit status `2`, and the service refuses at startup an `engine_stop` or `engine_start` hook that runs it with either action.

`--launch-dirs` names a JSON file that maps each engine ID to the absolute path of its launch directory:

```json
{
  "n1": "/srv/narwhal/runs/engine-launch-20260101T000000Z-1",
  "n2": "/srv/narwhal/runs/engine-launch-20260101T000000Z-2"
}
```

The hook reads the container ID that `narwhal-engine start` writes to `container.id` in the launch directory, then runs `docker pause` or `docker unpause` on that container. Keep each engine's launch directory in place while the engine runs.

The hook exits `2` before it runs Docker when it refuses the request, for example when the engine has no entry in the map or the launch is native. Any later failure exits `1`. The hook prints the reason to stderr.

## Router

| Key                        | Default                 | Meaning                                                                                                                                   |
| -------------------------- | ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `router.url`               | `http://127.0.0.1:8000` | Base URL, `http` or `https`, of a single router. AIPerf load jobs also send their requests here unless `router.load_url` is set           |
| `router.urls`              | absent                  | For a [router pair](../01-Start-Routers.md#starting-a-router-pair), in place of `router.url`: the distinct base URL of each router, at its own address. One URL names a single router |
| `router.load_url`          | `router.url`, or the first of `router.urls` | Base URL that AIPerf load jobs send their requests to. Required with `router.urls` of two or more routers and a `load` section: set it to the load balancer |
| `router.timeout_s`         | `600`                   | Seconds, finite and above `0`. Limit for lifecycle calls, for the readiness wait after a restart or restore, and for an engine's return to service after start or resume |
| `router.journal`           | absent                  | Absolute path of the router's request journal on this host. The file need not exist at startup                                            |
| `router.journals`          | absent                  | For a router pair, in place of `router.journal`: the absolute journal path of each router, as this host reads it, two or more distinct paths |
| `router.journal_max_bytes` | `268435456` (256 MiB)   | Largest journal extract copied for one session or load job, a positive number of bytes                                                    |

The service calls each router at its own address. The load balancer that `narwhal deploy` starts forwards only the completion, model, health, readiness and target routes, and answers HTTP 404 for the state, membership and lifecycle routes, so `router.url` and `router.urls` must not name it.

Engine state and membership reads use the shorter of 10 seconds and `router.timeout_s`. A router that does not control the fleet, such as the standby of a pair, answers these reads with HTTP 503. The service then asks the next router in `router.urls`, and keeps asking the router that answered. While a router still answers HTTP 503, as both routers of a pair do during a takeover and as a router does while it shuts down, the service repeats the round every 0.5 seconds within that time. The reads of one step share that time: the membership and state reads before an engine action, the two reads of `GET /api/engines`, and the reads of each poll while a leave or a start or resume waits, which also stop at the end of that wait.

With a pair, the service reads `GET /narwhal/state` again just before each drain, readmission, join or removal, and sends the call to the router that answered. It sends each call to one router only. If control moves after that read, the router refuses the call with HTTP 503, and the action fails with the router's reason. Run it again once the takeover ends.

Set `router.journal` to the path the router writes: the value of `narwhal-serve --journal`, or by default `journal.jsonl` beside `profiles.path`. Sessions and load jobs record a [journal extract](11-Run-Record.md#journal-extracts) only when `router.journal` or `router.journals` is set.

For a router pair, each router writes its own journal, and after a takeover the new active router's rows go to its journal. List both journals in `router.journals` so that each extract holds the rows of both routers. [Router pair values](01-Set-Up-the-Service.md#router-pair-values) gives the values for a pair that `narwhal deploy` started:

```json
"router": {
  "urls": ["http://router-a:8000", "http://router-b:8000"],
  "load_url": "http://load-balancer:8080",
  "journals": ["/path/to/router-a/journal.jsonl", "/path/to/router-b/journal.jsonl"]
}
```

## Load

Add a `load` section to run AIPerf load jobs from the service and the console. Without it, the service serves neither `GET /api/workloads` nor `GET /api/jobs/current/live`, and `POST /api/jobs` answers HTTP 501 with `no load-job runner is configured`.

Three keys are required, each a non-empty string:

| Key              | Meaning                                |
| ---------------- | -------------------------------------- |
| `load.aiperf`    | AIPerf executable                      |
| `load.model`     | Served model name that AIPerf requests |
| `load.tokenizer` | Tokenizer name or path for AIPerf      |

`load.workloads` is also required. It is the workload library, an object with at least one named workload. [Workloads](#workloads) describes each entry.

These keys are optional:

| Key                   | Default | Meaning                                                                                    |
| --------------------- | ------- | ------------------------------------------------------------------------------------------ |
| `load.endpoint_type`  | `chat`  | `chat` or `completions`. `completions` rejects the workloads that [Workloads](#workloads) lists |
| `load.streaming`      | `true`  | Whether AIPerf streams responses                                                           |
| `load.goodput`        | `{}`    | AIPerf metric tag mapped to its goodput threshold, a number above 0                        |
| `load.grace_period_s` | none    | Seconds AIPerf waits for in-flight responses after a timed job ends, zero or greater       |
| `load.extra_args`     | `[]`    | Further arguments appended to the AIPerf command, each a non-empty string. `--extra-inputs` conflicts with a workload that sets `ignore_eos` |

### Workloads

Workload names use letters, digits, `.`, `_` and `-`, up to 64 characters. Each workload has a `kind`:

| Kind                | Requests                                                                                                              |
| ------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `synthetic`         | AIPerf generates prompts with one input and output length distribution                                                |
| `mixed`             | AIPerf generates prompts in several sizes, each with a share of the requests                                          |
| `multi_turn`        | AIPerf generates conversations. Each turn resends the conversation so far                                             |
| `public_dataset`    | AIPerf sends recorded chat prompts from a public dataset                                                              |
| `timestamped_trace` | AIPerf replays a `mooncake_trace` JSONL file at its recorded timestamps                                               |
| `prefix_trace`      | AIPerf replays a `mooncake_trace` JSONL file whose records share prompt prefixes through `hash_ids`, paced by the job |

Every kind accepts these keys:

| Key              | Default           | Meaning                                                                                                                                                                         |
| ---------------- | ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `label`          | the workload name | Text in the console's workload list, at most 60 characters                                                                                                                      |
| `description`    | none              | Text in the console hint, at most 300 characters. Without it, the hint summarizes the workload's settings                                                                       |
| `ignore_eos`     | `false`           | When `true`, each request sets `ignore_eos`, and the engine generates the full requested output length                                                                          |
| `cache_bust`     | none              | Adds a marker unique to each session at `system_prefix`, `system_suffix`, `first_turn_prefix` or `first_turn_suffix`. A prefix marker stops prefix-cache reuse between sessions |
| `cancel_percent` | none              | Percentage of requests that the client cancels, above 0 and at most 100                                                                                                         |
| `cancel_after_s` | `0`               | Seconds after sending at which the client cancels a request. Requires `cancel_percent`                                                                                          |

The other keys depend on the kind:

| Key                    | Kinds                               | Default  | Meaning                                                         |
| ---------------------- | ----------------------------------- | -------- | --------------------------------------------------------------- |
| `isl`                  | `synthetic`, `multi_turn`           | required | Mean input tokens of each request or turn                       |
| `osl`                  | `synthetic`, `multi_turn`           | required | Mean output tokens requested by each request or turn            |
| `isl_stddev`           | `synthetic`, `multi_turn`           | `0`      | Standard deviation of the input tokens                          |
| `osl_stddev`           | `synthetic`, `multi_turn`           | `0`      | Standard deviation of the output tokens                         |
| `mix`                  | `mixed`                             | required | Request sizes, described below                                  |
| `turns`                | `multi_turn`                        | required | Mean turns per conversation, an integer of at least 2           |
| `turns_stddev`         | `multi_turn`                        | `0`      | Standard deviation of the turns per conversation                |
| `turn_delay_s`         | `multi_turn`                        | `0`      | Mean seconds between turns                                      |
| `turn_delay_stddev_s`  | `multi_turn`                        | `0`      | Standard deviation of the seconds between turns                 |
| `dataset`              | `public_dataset`                    | required | `sharegpt`                                                      |
| `file`                 | `timestamped_trace`, `prefix_trace` | required | Path of a `mooncake_trace` JSONL file                           |
| `block_size`           | `timestamped_trace`, `prefix_trace` | none     | Tokens each hash ID stands for. Required for `prefix_trace`     |
| `system_prompt_tokens` | `synthetic`, `mixed`, `multi_turn`  | none     | Length of one system prompt that every request shares           |
| `prefix_prompts`       | `synthetic`, `mixed`, `multi_turn`  | none     | Number of shared prefixes. Each request starts with one of them |
| `prefix_tokens`        | `synthetic`, `mixed`, `multi_turn`  | none     | Length of each shared prefix                                    |

Each `mix` entry holds:

| Key          | Default  | Meaning                                        |
| ------------ | -------- | ---------------------------------------------- |
| `isl`        | required | Mean input tokens                              |
| `osl`        | required | Mean output tokens requested                   |
| `isl_stddev` | `0`      | Standard deviation of the input tokens         |
| `osl_stddev` | `0`      | Standard deviation of the output tokens        |
| `percent`    | required | Share of the requests, above 0 and at most 100 |

The service checks these rules when it starts:

- The `percent` values of a `mix` add up to 100.
- `prefix_prompts` and `prefix_tokens` appear together.
- A workload sets `system_prompt_tokens` or `prefix_prompts`, but not both.
- With `load.endpoint_type` set to `completions`, the library holds no `multi_turn` or `public_dataset` workload and no workload that sets `system_prompt_tokens` or `cache_bust`.
- When a workload sets `ignore_eos`, `load.extra_args` leaves out `--extra-inputs`.

Each input and output length must fit the served model's context length.

AIPerf downloads the ShareGPT dataset from Hugging Face on the first `public_dataset` job and keeps it in `.cache/aiperf/` under the service's working directory. Later jobs reuse that copy.

`aiperf synthesize agentic-code` writes a `mooncake_trace` file of coding-agent sessions. Use it as a `prefix_trace` workload with `block_size` 512.

Set each job's inputs to suit its workload kind, as in [Start a job](06-Load-Jobs.md#start-a-job).

## Console

| Key                        | Default          | Meaning                                                                                                                                             |
| -------------------------- | ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `console.grafana_url`      | none; required   | Grafana base URL as the operator's browser reaches it, or a path such as `/` for Grafana on the console's origin. No credentials, query or fragment |
| `console.dashboard_uid`    | `narwhal-router` | Dashboard UID for embedded panels and dashboard links                                                                                               |
| `console.panels`           | none             | Non-empty list of distinct panel IDs that the standalone console embeds, in display order                                                           |
| `console.from`             | `now-15m`        | Panel time range start, `now` or `now-<n><unit>` with unit `s`, `m`, `h`, `d`, `w`, `M` or `y`                                                      |
| `console.refresh`          | `5s`             | Panel refresh interval, `<n><unit>` with unit `s`, `m`, `h` or `d`                                                                                  |
| `console.embed_in_grafana` | `false`          | Whether pages from the `console.grafana_url` origin and the console's own origin may [frame the console](03-Grafana-Dashboard.md#framing-boundary)  |
| `console.auto_connect`     | `false`          | Whether the console page carries the token and [connects on load](02-Open-the-Console.md#connecting-automatically)                                  |
| `console.trusted_hosts`    | none             | Host names or IPv4 addresses, besides loopback, for which the console page carries the token. Requires `console.auto_connect`                       |

`console.grafana_url` is Grafana's address as your workstation browser sees it, such as `http://127.0.0.1:13000`. When one proxy serves Grafana and the console, set it to `/`.

The example configuration embeds the **Requests**, **Latency**, **Time to first token**, **Time per output token**, **Engine role history** and **Fleet events** panels of the [shipped dashboard](../../observability/05-Dashboard.md). If those panels show as empty frames, follow [Charts in the standalone console are empty frames](08-Troubleshooting.md#charts-in-the-standalone-console-are-empty-frames).

## Environment variables

| Variable                      | Read by                     | Meaning                                                                                                                          |
| ----------------------------- | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `NARWHAL_CONTROL_CONFIG`      | The service                 | Configuration file when `--config` is not given                                                                                  |
| `NARWHAL_FLEET`               | The service                 | Absolute path of the baseline fleet configuration file when `fleet` is unset                                                     |
| `NARWHAL_CONTROL_TOKEN`       | The service, the monitoring stack | Bearer token. The service reads the variable that `token_env` names; the stack always reads `NARWHAL_CONTROL_TOKEN`. `narwhal deploy` puts it in the router role file |
| `NARWHAL_CONTROL_CONSOLE_URL` | The monitoring stack        | Console address that the dashboard's **Fleet control** link opens, when it differs from `http://127.0.0.1:18020/console`         |
| `NARWHAL_CONTROL_METRICS_URL` | The monitoring stack        | Control service address as Prometheus reaches it, for the [dashboard annotations](03-Grafana-Dashboard.md#dashboard-annotations) |
| `NARWHAL_FLEET_NAME`          | The service                 | The `fleet` label the monitoring stack gives this fleet, by default `default`. The service counts only this fleet's alerts |
