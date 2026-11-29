---
description: Reference for the narwhal command and the six narwhal-* commands in the narwhal-inference package.
---

# Narwhal CLI reference

`narwhal-inference` installs `narwhal` and the six `narwhal-*` commands.

- Each executable accepts `-h`, `--help`, and `--version`.
- Relative paths resolve from the process working directory.
- `python -m narwhal.cli` starts a router.

<div class="grid cards" markdown>

-   [`narwhal config`](Config-Inspection.md)

    ---

    Validate fleet files and inspect resolved defaults and paths offline.

-   [`narwhal diagnostics`](Diagnostic-Bundles.md)

    ---

    Collect private router snapshots and incident artifacts.

-   [`narwhal dev`](cli/Dev.md)

    ---

    Exercise a development fleet that `narwhal deploy --target local` runs on this workstation.

-   [`narwhal deploy`](cli/Deploy.md)

    ---

    Deploy a fleet on SSH hosts or Kubernetes from a NarwhalFleet file with `plan`, `run`, `status` and `down`, run one stage alone, or convert an `.env` with `convert-env`.

-   [`narwhal fleet`](cli/Fleet.md)

    ---

    Report a deployed fleet against its fleet file, drain and readmit engines, and reset the fleet to the file, at the router that holds the lease.

-   [`narwhal-engine`](cli/Engine.md)

    ---

    Prepare and launch checked engine processes.

-   [`narwhal-attest`](cli/Attest.md)

    ---

    Serve engine identity and attestation data for one vLLM, SGLang or TensorRT-LLM engine.

-   [`narwhal-serve`](cli/Serve.md)

    ---

    Run a Narwhal router.

-   [`narwhal-profile`](cli/Profile.md)

    ---

    Measure engine behaviour and write the profile store.

-   [`narwhal-check`](cli/Check.md)

    ---

    Run deployment preflight gates.

-   [`narwhal-witness`](cli/Witness.md)

    ---

    Hold the lease a router pair on SSH hosts elects its primary through.

</div>

## Text-mode exit codes

`narwhal config`, `narwhal dev`, `narwhal deploy`, `narwhal-engine`, `narwhal-attest`, `narwhal-serve`, `narwhal-profile`, `narwhal-check`, and `narwhal-witness` use these codes in text mode:

| Exit code | Outcome                                                                                               |
| :-------: | ----------------------------------------------------------------------------------------------------- |
|       `0` | Success.                                                                                              |
|       `1` | Operation failure: engine HTTP request, remote host command, runtime inspection, listener bind, verification, or teardown. |
|       `2` | Invalid arguments or configuration inputs.                                                            |

These commands add exit codes for specific cases:

| Command | Exit code | Case | Reference |
| --- | :--: | --- | --- |
| `narwhal dev` | `1` | An `ask` request, or a request of `ask --repeat` or `demo`, fails. | [narwhal dev output and exit codes](cli/Dev.md#output-and-exit-codes) |
| `narwhal dev` | `2` | A retired subcommand, such as `narwhal dev up`, names its replacement. | [Retired subcommands](cli/Dev.md#retired-subcommands) |
| `narwhal deploy` | `2` | An output directory already exists, the fleet file is invalid or an `.env`, or `plan` or `run` finds a deployment variable in the environment. | [narwhal deploy output and exit codes](cli/Deploy.md#output-and-exit-codes) |
| `narwhal deploy status` | `1` | The last run stopped at a failed or timed-out stage. | [narwhal deploy output and exit codes](cli/Deploy.md#output-and-exit-codes) |
| `narwhal deploy status` | `3` | A recorded process is gone or changed, or a fabric route changed. | [narwhal deploy output and exit codes](cli/Deploy.md#output-and-exit-codes) |
| `narwhal deploy run`, `down` | `4` | A stage fails without a verdict or exceeds its time limit, or another runner holds the run. | [narwhal deploy output and exit codes](cli/Deploy.md#output-and-exit-codes) |
| `narwhal deploy run`, `tunnel` | `130` | Ctrl+C stops the run or closes the tunnel. | [narwhal deploy output and exit codes](cli/Deploy.md#output-and-exit-codes) |
| `narwhal deploy tunnel` | `143`, `129` | SIGTERM or SIGHUP closes the tunnel. | [narwhal deploy output and exit codes](cli/Deploy.md#output-and-exit-codes) |
| `narwhal-engine prepare` | `2` | Preparation fails. | [narwhal-engine actions](cli/Engine.md#actions) |
| `narwhal-engine` | `1` | An output artifact already exists. | [narwhal-engine actions](cli/Engine.md#actions) |
| `narwhal-check` | `1` | `narwhal-check` skips a gate with `--evidence-out`. | [narwhal-check exit codes](cli/Check.md#exit-codes) |
| `narwhal diagnostics collect` | `3` | Partial bundle. | [narwhal diagnostics manifest and exit status](Diagnostic-Bundles.md#manifest-and-exit-status) |
| `narwhal diagnostics collect` | `4` | I/O failure. | [narwhal diagnostics manifest and exit status](Diagnostic-Bundles.md#manifest-and-exit-status) |

## Failure diagnostics

- An expected failure writes one stderr line naming the command, operation, and affected path or value.
- An unexpected failure prints a Python traceback.
- Engine inspections keep subprocess output in the run's diagnostic logs.

## JSON command results

`narwhal config`, `narwhal diagnostics`, `narwhal dev`, `narwhal-engine`, `narwhal-profile`, and `narwhal-check` accept `--format json`, and so does every `narwhal deploy` subcommand except `shell` and `tunnel`. With it, the command prints a [versioned command result](Command-Results.md) and sets its exit code from the result `status`.
