"""Hand-written parts of the command-line reference pages."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    """Hand-written parts of one command and the parser that fills the rest.

    `parser` names a function that returns the parser, as module:function. `subcommand` is the
    path from that parser to the command. `only` limits the command to those subcommands. `intro`
    follows the heading of the command on a page of several commands. `rules` pairs a subcommand,
    or "" for the command itself, with the rules that its parser cannot show.
    """

    name: str
    parser: str
    subcommand: tuple[str, ...] = ()
    only: tuple[str, ...] = ()
    intro: str = ""
    rules: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Page:
    """Hand-written parts of one reference page and the commands on it.

    `sections` pairs a heading with the Markdown of a hand-written section that follows the
    generated ones.
    """

    path: str
    title: str
    description: str
    intro: str
    commands: tuple[Command, ...]
    sections: tuple[tuple[str, str], ...] = ()


def command_page(
    path: str,
    command: Command,
    *,
    description: str,
    intro: str,
    sections: tuple[tuple[str, str], ...] = (),
) -> Page:
    """Page of one command, with the command as its title."""
    return Page(path, f"`{command.name}`", description, intro, (command,), sections)


def _list(*rules: str) -> str:
    return "\n".join(f"- {rule}" for rule in rules)


ROOT_PARSER = "narwhal.command:build_parser"
MANUAL = "[Running a router over existing engines](../../deploy/manual.md)"
MONITORING = "[Setting up monitoring](../../observe/monitoring.md)"
BACKENDS = "[Engine backends](../backends.md)"
SSH_ONLY = "`{name}` applies to SSH hosts only."
POD_EVIDENCE = "A Kubernetes plan requires `--pod-evidence`, and every other plan rejects it."
FLEET_TARGETS = (
    "With `--target ssh`, `{name}` needs `--fleet` or `--router`, `--run` needs `--fleet`, and "
    "`--namespace` is rejected. With `--target kubernetes`, `{name}` needs `--fleet`, "
    "`--namespace` or `--run`, `--router` is rejected, and `--namespace` must equal the "
    "`metadata.namespace` of `--fleet` when both are given."
)
ROUTER_ORIGINS = (
    "Router origins are distinct. A router pair requires `--targets-url`, and `--targets-url` "
    "must not name a router."
)

GATE_ROWS = (
    (
        "reach",
        "`/health` of each engine answers HTTP 200. The later gates run on the engines that "
        "answer.",
    ),
    (
        "calibration",
        "The first-token calibration evidence of the fleet is valid. A fleet with no evidence "
        "gets a warning.",
    ),
    (
        "contract",
        "Each live engine runs the engine version of `engine_contract`, and its attestation "
        "matches the contract. Without a contract, the live engines must run one version.",
    ),
    (
        "profile",
        "Each configured engine has a valid profile, and the profile store holds no row of an "
        "engine that is not configured.",
    ),
    (
        "profile generation",
        "The generation of each profile equals the generation that its live engine attests.",
    ),
    ("model", "`/v1/models` of each live engine lists the model of the fleet."),
    (
        "pace",
        "A timed prefill on each live engine takes at most 1.5 times the fleet median, when "
        "three or more engines answer, and at most 1.5 times the time that its own profile "
        "predicts.",
    ),
    (
        "tokenize",
        "The tokenize route of each live engine returns an exact token count. The gate is "
        "skipped when `engine.tokenize` is off or the dialect has no such route.",
    ),
    ("hca", "Each engine with a KV peer on the same host publishes readable HCA counters."),
    ("produce", "A prefill probe on each live engine returns handoff parameters."),
    (
        "consume",
        "Each probed engine pair moves the KV cache, and the consumer decodes tokens. A pair on "
        "one host must also send bytes through the HCA of the producer.",
    ),
    (
        "slo",
        "Each profiled engine meets the TPOT target at its measured bounds, and the TTFT target "
        "is not below its single-token prefill time.",
    ),
    (
        "directed evidence",
        "Every eligible pair passed, and no engine process, fleet file or profile store changed "
        "during the run. Runs with `--evidence-out` only.",
    ),
)
GATES = "\n\n".join(
    (
        "`narwhal-check` takes no gate name as an argument. It runs the gates in this order and "
        "restores the engine roles afterwards:",
        "\n".join(
            ["| Gate | Checks |", "| --- | --- |"]
            + [f"| `{name}` | {checks} |" for name, checks in GATE_ROWS]
        ),
        "`--no-kv` skips `hca`, `produce` and `consume`. A failure of `contract`, "
        "`profile generation`, `model` or `pace` skips them too. Each check prints `ok`, `FAIL`, "
        "`SKIP` or `WARN`.",
    )
)

PAGES: tuple[Page, ...] = (
    command_page(
        "reference/cli/narwhal.md",
        Command(
            "narwhal",
            ROOT_PARSER,
            only=("config", "diagnostics"),
            rules=(
                ("", "`--format` is accepted before or after the subcommand."),
                (
                    "diagnostics collect",
                    "`--router` is an absolute `http` or `https` URL without credentials, a query "
                    "or a fragment, and its port is from 1 to 65535. `--instance` and `--run` "
                    "exclude each other. `--source-timeout` and `--timeout` are finite and "
                    "positive. `--max-source-bytes` is at least 1. `--out` must not exist.",
                ),
            ),
        ),
        description=(
            "Root options of narwhal and every option of narwhal config and narwhal "
            "diagnostics, with types and defaults."
        ),
        intro=(
            "`narwhal` deploys a fleet, acts on a deployed fleet, exercises a fleet on this "
            "workstation, validates router fleet files and collects diagnostics. This page is the "
            "option reference of the root options, `narwhal config` and `narwhal diagnostics`. "
            "For the other subcommands, see [`narwhal deploy`](deploy.md), "
            "[`narwhal fleet`](fleet.md) and [`narwhal dev`](dev.md). For the tasks, see "
            "[Deploying to SSH hosts](../../deploy/ssh.md) and "
            "[Collecting diagnostics](../../operate/diagnostics.md)."
        ),
    ),
    command_page(
        "reference/cli/deploy.md",
        Command(
            "narwhal deploy",
            ROOT_PARSER,
            subcommand=("deploy",),
            rules=(
                (
                    "init",
                    "With `--target ssh`:\n\n"
                    + _list(
                        "`init` needs `--hosts`, `--known-hosts` and `--model`, and rejects "
                        "`--run`, `--template`, `--engine-count`, `--port-base` and "
                        "`--accelerator`.",
                        "`--known-hosts` names an existing file.",
                        "`--out` and its secrets file must not exist, and their directory must "
                        "exist.",
                        "`--name` holds lowercase letters, digits, `.`, `_` or `-`, starts with a "
                        "letter or digit and has at most 63 characters.",
                        "`--router-pair` needs three or more hosts.",
                        "`--skip-signature-check` needs `--release-manifest`.",
                        "The variable that `--model-token-env` names is set and not empty.",
                        "`--gpus-per-engine` is at least 1.",
                    )
                    + "\n\nWith `--target local`:\n\n"
                    + _list(
                        "`init` takes `--run`, `--template`, `--engine-count`, `--port-base`, "
                        "`--accelerator` and `--model`, ignores `--name` and rejects every other "
                        "option except `--format`.",
                        "`--engine-count` is from 2 to 8, and `--port-base` is from 1 to 65535.",
                        "When the run directory already holds a fleet file, `init` keeps the "
                        "file if its `spec.local` equals the options, and rejects the options "
                        "otherwise.",
                    ),
                ),
                (
                    "plan",
                    _list(
                        "With `--target ssh` or `--target kubernetes`, the fleet file must exist.",
                        "`--trial`, `--concurrency` and `--skip-signature-check` apply with "
                        "`--target ssh` only.",
                        "`--skip-signature-check` needs `--release-manifest`.",
                        "`--until trial` needs `--trial`.",
                        "`--concurrency` is at least 1.",
                        "With `--target ssh`, `--reuse-from` names a directory other than the run "
                        "directory, owned by the user, with no access for other users.",
                        "With `--target local`, `plan` rejects `--model`, `--release`, "
                        "`--release-manifest`, `--skip-signature-check`, `--until`, `--trial`, "
                        "`--concurrency` and `--reuse-from`.",
                    ),
                ),
                (
                    "run",
                    _list(
                        "The rules of `plan` apply.",
                        "`--alongside` applies with `--target local` only.",
                        "`--timeout` applies with `--target kubernetes` only and is positive.",
                        "The options of a first run apply with `--target ssh` only: `--hosts`, "
                        "`--known-hosts`, `--jump`, `--model`, `--engine-key`, `--backend`, "
                        "`--transport`, `--name`, `--router-pair`, `--model-token-env`, "
                        "`--gpus-per-engine` and `--interface`.",
                        "`run` rejects the options of a first run when the fleet file exists. "
                        "When any of them is given, `run` needs `--hosts`, `--known-hosts` and "
                        "`--model`, and the `init` rules for `--target ssh` apply to them.",
                    ),
                ),
                (
                    "status",
                    _list(
                        "With `--target ssh`, the fleet file must exist, and `--namespace` is "
                        "rejected.",
                        "With `--target kubernetes` and no `--fleet`, `status` needs `--run`, and "
                        "it needs `--namespace` when the run directory follows no fleet.",
                        "`--namespace` must equal the `metadata.namespace` of `--fleet` when both "
                        "are given.",
                        "With `--target local`, `status` reads only `--run` and rejects "
                        "`--namespace`.",
                    ),
                ),
                (
                    "down",
                    _list(
                        "The rules of `status` apply.",
                        "`--concurrency` applies with `--target ssh` only and is at least 1.",
                        "`--timeout` applies with `--target kubernetes` only and is positive.",
                        "`--delete` applies with `--target kubernetes` and `--target local`.",
                        "With `--target local`, `--delete` refuses a run directory whose fleet "
                        "file is not a local fleet. It also refuses a run directory with no "
                        "started fleet that holds a file that `init` did not write.",
                    ),
                ),
                (
                    "discover",
                    SSH_ONLY.format(name="discover")
                    + " `--out` must not exist, and `--config` must not hold the generated files.",
                ),
                ("access", SSH_ONLY.format(name="access")),
                (
                    "transfer-measure",
                    SSH_ONLY.format(name="transfer-measure") + " `--out` must not exist.",
                ),
                (
                    "cache-groups",
                    SSH_ONLY.format(name="cache-groups")
                    + " `ROLE` is `engine-<n>`. Each role takes at most one `--cache-layout` and "
                    "one `--transfer-record`.",
                ),
                (
                    "fabric",
                    SSH_ONLY.format(name="fabric")
                    + " `--out` must not exist. `--retained` names a directory that holds "
                    "`fabric.json`.",
                ),
                (
                    "shell",
                    SSH_ONLY.format(name="shell")
                    + " `--role` names a role of the host inventory. `shell` rejects "
                    "`--format json`.",
                ),
                (
                    "tunnel",
                    SSH_ONLY.format(name="tunnel")
                    + " `--role` names a role of the host inventory. Each port of `--forward` is "
                    "from 1 to 65535, and each `--forward` takes a distinct local port. `tunnel` "
                    "rejects `--format json`.",
                ),
            ),
        ),
        description=(
            "Every subcommand and option of narwhal deploy, with types, defaults and the targets "
            "each option applies to."
        ),
        intro=(
            "`narwhal deploy` deploys a fleet to SSH hosts, a Kubernetes cluster or this "
            "workstation, with 12 subcommands: `init`, `plan`, `run`, `status`, `down`, "
            "`discover`, `access`, `transfer-measure`, `cache-groups`, `fabric`, `shell` and "
            "`tunnel`. This page is the option reference. For the tasks, see "
            "[Deploying to SSH hosts](../../deploy/ssh.md), "
            "[Deploying to Kubernetes](../../deploy/kubernetes.md) and "
            "[Running a local fleet](../../deploy/local.md)."
        ),
    ),
    command_page(
        "reference/cli/fleet.md",
        Command(
            "narwhal fleet",
            ROOT_PARSER,
            subcommand=("fleet",),
            rules=(
                (
                    "status",
                    FLEET_TARGETS.format(name="status")
                    + " On SSH hosts, `status` compares the fleet with the fleet file only when a "
                    "run directory is set. `--timeout` is positive.",
                ),
                (
                    "drain",
                    "The target rules of `status` apply. `--deadline` is positive and at most "
                    "86400. `--wait` is rejected with `--target kubernetes`. `--timeout` is "
                    "positive.",
                ),
                ("readmit", "The target rules of `status` apply. `--timeout` is positive."),
                (
                    "reset",
                    "The target rules of `status` apply. With `--target ssh`, `reset` needs a "
                    "run directory, from `--run` or the default. `--timeout` is positive.",
                ),
                (
                    "watch",
                    "`watch` rejects `--target kubernetes`. It needs `--fleet` or `--router`, and "
                    "`--run` needs `--fleet`. `--interval` is positive.",
                ),
            ),
        ),
        description="Every command and option of narwhal fleet, with types and defaults.",
        intro=(
            "`narwhal fleet` acts on a deployed fleet at the router that holds the lease, with "
            "five commands: `status`, `drain`, `readmit`, `reset` and `watch`. This page is the "
            "option reference. For the tasks, see [Checking fleet state](../../operate/state.md) "
            "and [Draining and readmitting engines](../../operate/drain.md)."
        ),
    ),
    command_page(
        "reference/cli/dev.md",
        Command(
            "narwhal dev",
            ROOT_PARSER,
            subcommand=("dev",),
            rules=(
                (
                    "ask",
                    "`ask` needs a prompt or `--repeat`. `--repeat`, `--concurrency` and "
                    "`--max-tokens` are positive.",
                ),
                ("watch", "`--interval` is positive."),
                (
                    "demo",
                    "`--concurrency`, `--phase-seconds` and `--interval` are positive. `demo` "
                    "rejects `--model-name`, `--accelerator`, `--engine-count` and `--port-base` "
                    "when the run directory already holds a fleet file.",
                ),
            ),
        ),
        description="Every command and option of narwhal dev, with types and defaults.",
        intro=(
            "`narwhal dev` exercises a fleet that `narwhal deploy run --target local` runs on "
            "this workstation, with three commands: `ask`, `watch` and `demo`. This page is the "
            "option reference. For a first run, see "
            "[Local quick start](../../get-started/local-quick-start.md)."
        ),
    ),
    command_page(
        "reference/cli/narwhal-serve.md",
        Command(
            "narwhal-serve",
            "narwhal.cli:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "`--port` is from 0 to 65535.",
                        "`--max-concurrent` is at least 1 and at most the `max_connections` of "
                        "the fleet file.",
                        "`--graceful-timeout` and `--shutdown-drain` are zero or greater.",
                        "`--standby-probe-interval` and `--standby-max-handoff-age` are positive. "
                        "`--standby-takeover-after` is at least 1.",
                        "`--lease-path`, `--kubernetes-lease` and `--lease-url` exclude each "
                        "other.",
                        "`--lease-witness` requires `--lease-path`.",
                        "`--standby-of` requires `--lease-path`, `--kubernetes-lease` or "
                        "`--lease-url`.",
                        "`--first-start-primary` requires `--standby-of`.",
                        "`--lease-renew-interval` is positive. `--lease-safety-margin` is zero or "
                        "greater.",
                        "`--lease-ttl` exceeds `--lease-renew-interval` plus "
                        "`--lease-safety-margin`.",
                        "With `--kubernetes-lease`, the name is a DNS subdomain name, "
                        "`--lease-ttl` is a whole number of seconds and `--lease-safety-margin` "
                        "is positive.",
                        "With `--lease-url`, the URL is `http://HOST:PORT` with no path, and "
                        "`--lease-safety-margin` is positive.",
                        "The router reads its control token from `NARWHAL_ROUTER_TOKEN`.",
                    ),
                ),
            ),
        ),
        description=(
            "Every option of narwhal-serve, with types and defaults: listener, journal, standby, "
            "lease and resume."
        ),
        intro=(
            "`narwhal-serve` runs a router over the engines of a router fleet file. This page is "
            f"the option reference. To start a router by hand, see {MANUAL}."
        ),
    ),
    command_page(
        "reference/cli/narwhal-engine.md",
        Command(
            "narwhal-engine",
            "narwhal.deployment.launch_engine.cli:build_parser",
            rules=(
                ("check", POD_EVIDENCE),
                (
                    "measure-cache",
                    "The launch directory must hold no `container.id`, `cache-probe.id` or "
                    "`cache-layout.json`. `measure-cache` rejects a Kubernetes or native plan.",
                ),
                ("model-dimensions", "`model-dimensions` rejects a Kubernetes or native plan."),
                (
                    "start",
                    "`--ready-seconds` is at least 1. `start` rejects a Kubernetes or native plan.",
                ),
                ("logs", "`logs` rejects a Kubernetes or native plan."),
                ("probe", "`probe` rejects a Kubernetes plan."),
                (
                    "capture-cache",
                    "`capture-cache` rejects a Kubernetes plan. It accepts a native plan only "
                    "for an engine backend that captures natively.",
                ),
                (
                    "start-shared",
                    "`--run` names two to eight distinct launch directories. `--ready-seconds` "
                    "is at least 1. Every plan uses the backend that `--backend` names and the "
                    "same `shared_device` group, GPU and `device_allowance`.",
                ),
                (
                    "start-native",
                    "`--run` names one to eight distinct launch directories of native plans with "
                    "no `shared_device`, each on a different GPU. `--ready-seconds` is at least "
                    "1.",
                ),
            ),
        ),
        description=(
            "The 12 subcommands of narwhal-engine and every option, with types and defaults."
        ),
        intro=(
            "`narwhal-engine` inspects an engine host, writes and checks the launch directory of "
            "an engine, and starts, probes and stops engines, with 12 subcommands. This page is "
            f"the option reference. To bring up engines by hand, see {MANUAL}."
        ),
    ),
    command_page(
        "reference/cli/narwhal-check.md",
        Command(
            "narwhal-check",
            "narwhal.diagnostics.check.cli:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "`--fleet` is required unless `--print-example-config` or "
                        "`--print-contract-versions` is given.",
                        "`--calibrate-first-token` requires `--input-tokens`, "
                        "`--observation-timeout-s` and `--calibration-out`.",
                        "`--calibrate-first-token` rejects `--evidence-out`, `--verify-evidence`, "
                        "`--ring`, `--no-kv` and a `--repeats` other than 1.",
                        "`--input-tokens`, `--calibration-out`, `--calibration-base`, "
                        "`--pairs-with`, `--router-url`, `--observation-timeout-s` and a "
                        "`--samples` other than 100 require `--calibrate-first-token`.",
                        "`--input-tokens` holds distinct positive counts. `--samples` is at least "
                        "1.",
                        "`--observation-timeout-s` is above `engine.first_token_timeout_s` and at "
                        "most `serving.request_timeout_s`.",
                        "`--router-url` is an `http://` or `https://` URL. `--pairs-with` names "
                        "an engine of the fleet file.",
                        "`--evidence-out` rejects `--ring`, `--no-kv` and `--verify-evidence`, "
                        "and requires `engine_contract` in the fleet file.",
                        "`--verify-evidence` rejects `--metrics-url`.",
                        "`--calibration-out` and `--evidence-out` name paths that do not exist.",
                    ),
                ),
            ),
        ),
        description=(
            "Every option of narwhal-check, with types and defaults, and every preflight gate."
        ),
        intro=(
            "`narwhal-check` runs the preflight gates on the running engines of a fleet and on "
            "their measured profiles. It also measures the first-token time with "
            "`--calibrate-first-token` and verifies saved directed KV evidence with "
            "`--verify-evidence`. This page is the option reference. For the procedure, see "
            "[Running preflight and calibration](../../measure/preflight.md)."
        ),
        sections=(("Gates", GATES),),
    ),
    command_page(
        "reference/cli/narwhal-profile.md",
        Command(
            "narwhal-profile",
            "narwhal.profiling.probe.cli:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "A live sweep is a run without `--merge`, `--refit-samples` and "
                        "`--copy-from`. The other modes reject `--observation-timeout-s`, "
                        "`--router-url`, `--no-router` and `--metrics-url`.",
                        "`--router-url` and `--no-router` exclude each other. `--router-url` is "
                        "an `http://` or `https://` URL.",
                        "A live sweep with `--only` on a connector that switches engine roles "
                        "requires `--router-url` or `--no-router`.",
                        "`--observation-timeout-s` is finite and positive.",
                        "A live sweep rejects `--out` with `--overwrite`. Without `--overwrite`, "
                        "the profile store and its sidecar must not exist.",
                        "`--copy-from` requires `--out` and exactly one `--only`, and rejects "
                        "`--merge`, `--refit-samples` and `--overwrite`.",
                        "`--merge` requires `--out` and rejects `--refit-samples`, `--only` and "
                        "`--overwrite`.",
                        "`--refit-samples` requires `--out` and rejects `--only`.",
                        "The profile store and its sidecar must be other files than the fleet "
                        "file.",
                        "`--prefill-lens`, `--decode-input-lens`, `--decode-concurrency`, "
                        "`--cached-prefix-lens` and `--cached-suffix-lens` hold positive "
                        "integers.",
                        "`--prefill-lens` holds at least three distinct values. "
                        "`--decode-input-lens` and `--decode-concurrency` hold at least two "
                        "distinct values each.",
                        "`--cached-prefix-lens` and `--cached-suffix-lens` hold at least two "
                        "distinct values each and give at least five prefix and suffix cases.",
                        "`--decode-tokens` and `--prefill-repeats` are at least 3. "
                        "`--decode-repeats` is at least 1. `--warmup-requests` is zero or "
                        "greater.",
                        "`--colocated` requires the five `--neighbour-*` options, each finite and "
                        "positive. The `--neighbour-*` options require `--colocated`.",
                    ),
                ),
            ),
        ),
        description="Every option of narwhal-profile, with types, defaults and exclusions.",
        intro=(
            "`narwhal-profile` measures the prefill and decode curves of running engines and "
            "writes their profiles. It also refits, merges and copies saved profiles. This page "
            "is the option reference. For the procedure, see "
            "[Profiling engines](../../measure/profiling.md)."
        ),
    ),
    command_page(
        "reference/cli/narwhal-attest.md",
        Command(
            "narwhal-attest",
            "narwhal.engines.attestation_server:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "`--port` is from 0 to 65535.",
                        "`--engine-container`, `--engine-pid` and `--engine-pod-container` "
                        "exclude each other.",
                        "A backend whose engine does not report its process start requires one "
                        "of `--engine-container`, `--engine-pid` and `--engine-pod-container`.",
                        "`--kv-events` requires `--model`.",
                        "`--hca` is `DEVICE:PORT`, with a port from 1 to 999.",
                        "`--hca-host` requires `--hca` and is not blank.",
                        "`--pod` is `NAMESPACE/NAME`.",
                        "The variable that `--engine-key-env` names is set and not empty.",
                    ),
                ),
            ),
        ),
        description="Every option of the narwhal-attest sidecar, with types and defaults.",
        intro=(
            "`narwhal-attest` serves the attestation of one engine process, with its process "
            "start, cache residency, HCA counter and metrics routes. This page is the option "
            f"reference. To start a sidecar by hand, see {MANUAL}."
        ),
    ),
    command_page(
        "reference/cli/narwhal-witness.md",
        Command(
            "narwhal-witness",
            "narwhal.runtime.witness:build_parser",
            rules=(
                (
                    "",
                    "`--port` is from 0 to 65535. `--max-ttl` is finite and positive. The witness "
                    "reads the router control token from `NARWHAL_ROUTER_TOKEN`.",
                ),
            ),
        ),
        description="Every option of narwhal-witness, with types and defaults.",
        intro=(
            "`narwhal-witness` serves the lease through which a pair of routers elects its "
            "primary. This page is the option reference. For the lease and the takeover, see "
            "[Router lease and failover](../../concepts/router-failover.md)."
        ),
    ),
    Page(
        path="reference/cli/modules.md",
        title="Module commands",
        description=(
            "Every command and option of the python -m entry points, with types and defaults."
        ),
        intro=(
            "Narwhal runs eleven commands as `python -m <module>`: the capacity trial, the "
            "endpoint picker, two monitoring stack commands, the attestation commands, the "
            "Kubernetes controller and its gate runner, the host HTTP checks and three engine "
            "launchers. `narwhal deploy` and the Helm chart call most of them. This page is the "
            "option reference."
        ),
        commands=(
            Command(
                "python -m narwhal.deployment.load_trial",
                "narwhal.deployment.load_trial:build_parser",
                intro=(
                    "For the task, see "
                    "[Running a capacity trial](../../measure/capacity-trial.md). For the files, "
                    "see [Capacity trial files](../files/capacity-trial.md)."
                ),
                rules=(
                    (
                        "",
                        _list(
                            "`run` requires `--workload`.",
                            "`--input-tokens`, `--rate`, `--requests`, `--ttft`, `--tpot`, "
                            "`--timeout`, `--max-inflight` and `--max-lag` are finite and "
                            "positive.",
                            "`--attainment` is above 0 and at most 1. `--output-tokens` is at "
                            "least 1.",
                            "`--seed`, `--families` and `--run-seed` are zero or greater.",
                            "`--prefix-tokens` and `--families` are given together. "
                            "`--prefix-tokens` is at least 1 and less than `--input-tokens`.",
                            "`--base` and `--state-base` are `http` or `https` URLs without "
                            "credentials, a query or a fragment.",
                            "`--state-base` and `--state-socket` exclude each other.",
                            "The variable that `--api-key-env` names is set and not empty.",
                            "`--out` must not exist.",
                            "`run` rejects a `--run-seed` other than 0 for a workload that is not "
                            "shared-prefix, and a workload whose model differs from "
                            "`--expected-model`.",
                        ),
                    ),
                ),
            ),
            Command(
                "python -m narwhal.gateway.cli",
                "narwhal.gateway.cli:parser",
                intro="For the task, see [Serving through a gateway](../../deploy/gateway.md).",
                rules=(
                    (
                        "",
                        "`--router-port`, `--grpc-port` and `--metrics-port` are from 1 to 65535. "
                        "`--lease-safety-margin`, `--hold-seconds` and `--grace` are finite and "
                        "zero or greater. The `--pod` names are distinct.",
                    ),
                ),
            ),
            Command(
                "python -m narwhal.observability.stack.start.cli",
                "narwhal.observability.stack.start.cli:build_parser",
                intro=(
                    f"For the task, see {MONITORING}. For the variables, see "
                    "[Environment variables](../configuration/environment.md)."
                ),
                rules=(
                    (
                        "",
                        _list(
                            "`--ready-timeout` is positive.",
                            "The command needs `--router-url` or `NARWHAL_ROUTER_URL`.",
                            ROUTER_ORIGINS,
                            "`--router-url`, `--targets-url`, `--sidecar-url` and `--witness-url` "
                            "are `http` origins with an explicit host and port and without "
                            "credentials, a path, a query or a fragment.",
                            "`--fleet-name` holds lowercase letters, digits, `.`, `_` or `-`, "
                            "starts with a letter or digit and has at most 63 characters.",
                            "`--alertmanager-url` is `http(s)://HOST:PORT` with an optional path "
                            "and without credentials or a query.",
                            "`NARWHAL_TARGETS_URL`, `NARWHAL_WITNESS_URL`, `NARWHAL_FLEET_NAME` "
                            "and `NARWHAL_ALERTMANAGER_URL` set the defaults of `--targets-url`, "
                            "`--witness-url`, `--fleet-name` and `--alertmanager-url`. The table "
                            "shows the defaults with those variables unset.",
                        ),
                    ),
                ),
            ),
            Command(
                "python -m narwhal.observability.stack.make_targets",
                "narwhal.observability.stack.make_targets:build_parser",
                intro=f"For the task, see {MONITORING}.",
                rules=(
                    (
                        "",
                        ROUTER_ORIGINS + " `--router-url` and `--targets-url` are `http` origins "
                        "with an explicit host and port and without credentials, a path, a query "
                        "or a fragment.",
                    ),
                ),
            ),
            Command(
                "python -m narwhal.deployment.attestation_contract.cli",
                "narwhal.deployment.attestation_contract.cli:build_parser",
                intro=(
                    f"For the task, see {MANUAL}. For the mechanism, see "
                    "[Engine attestation](../../concepts/attestation.md)."
                ),
                rules=(
                    (
                        "capture",
                        POD_EVIDENCE + " `capture` rejects `--representative-layout` for a "
                        "backend that registers no cache layout.",
                    ),
                    ("serve", POD_EVIDENCE),
                    ("verify", POD_EVIDENCE),
                    ("finalize-fleet", "`--fleet` must not be a symbolic link."),
                ),
            ),
            Command(
                "python -m narwhal.deployment.kubernetes_controller",
                "narwhal.deployment.kubernetes_controller:build_parser",
                intro=(
                    "For the mechanism, see "
                    "[Kubernetes controller](../../concepts/kubernetes-controller.md). For the "
                    "installation, see [Helm chart installation](../../deploy/helm-chart.md)."
                ),
                rules=(("", "`NARWHAL_POD_NAME` must hold the name of the pod."),),
            ),
            Command(
                "python -m narwhal.deployment.kubernetes_gate",
                "narwhal.deployment.kubernetes_gate:build_parser",
                intro=(
                    "For the mechanism, see "
                    "[Kubernetes controller](../../concepts/kubernetes-controller.md)."
                ),
                rules=(
                    (
                        "run",
                        "A gate command is required after the options, with or without a leading "
                        "`--`. `run` unpacks the inputs only when both `--inputs` and `--into` "
                        "are given. `run` rejects an archive entry with an absolute path, a `..` "
                        "part or a type other than file or directory.",
                    ),
                ),
            ),
            Command(
                "python -m narwhal.deployment.host_http",
                "narwhal.deployment.host_http:build_parser",
                intro=(
                    "`narwhal deploy run` runs these checks from the host image. For the task, "
                    "see [Deploying to SSH hosts](../../deploy/ssh.md). For the stages, see "
                    "[Deployment stages](../stages.md)."
                ),
            ),
            Command(
                "python -m narwhal.backends.vllm.runtime",
                "narwhal.backends.vllm.runtime:build_parser",
                intro=(
                    "Narwhal runs the file inside the vLLM engine image. For the backends, see "
                    f"{BACKENDS}."
                ),
            ),
            Command(
                "python -m narwhal.backends.sglang.runtime",
                "narwhal.backends.sglang.runtime:build_parser",
                intro=(
                    "Narwhal runs the file inside the SGLang engine image. For the backends, see "
                    f"{BACKENDS}."
                ),
                rules=(
                    (
                        "",
                        "`serve` is a command outside the parser. Every argument after `serve` "
                        "goes to the SGLang server, and `NARWHAL_SGLANG_BOOTSTRAP_PORT` must be "
                        "set.",
                    ),
                    ("_check", "Both positional arguments are JSON."),
                ),
            ),
            Command(
                "python -m narwhal.backends.trtllm.runtime",
                "narwhal.backends.trtllm.runtime:build_parser",
                intro=(
                    "Narwhal runs the file inside the TensorRT-LLM engine image. For the "
                    f"backends, see {BACKENDS}."
                ),
                rules=(
                    (
                        "",
                        "`serve` is a command outside the parser. Every argument after `serve` "
                        "goes to `trtllm-serve`, which must be on the `PATH`.",
                    ),
                    ("_check", "Both positional arguments are JSON."),
                ),
            ),
        ),
    ),
)
