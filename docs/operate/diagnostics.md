---
description: Collect a redacted diagnostic bundle with narwhal diagnostics collect, copy the evidence of a Kubernetes fleet, and reach a host with deploy shell and deploy tunnel.
type: guide
---

# Collecting diagnostics

Two tasks use these commands:

- **Save evidence**: Collect a redacted diagnostic bundle containing router state and deployment artifacts with `narwhal diagnostics collect`. See [Collect a bundle](#collect-a-bundle). For a Kubernetes fleet, also [copy its evidence](#copy-the-evidence-of-a-kubernetes-fleet) from the cluster.
- **Access an SSH deployment host**: `narwhal deploy shell` opens a shell, and `narwhal deploy tunnel` forwards a router port. See [Access an SSH deployment host](#access-an-ssh-deployment-host).

For the options, see [`narwhal`](../reference/cli/narwhal.md) and [`narwhal deploy`](../reference/cli/deploy.md). For the files of a bundle and what redaction removes, see [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Prerequisites

- For `collect`, the workstation reaches the router over HTTP. On SSH hosts, [forward the router port](#forward-a-router-port) first.
- For `collect`, `NARWHAL_ROUTER_TOKEN` is set to the control token of the fleet. Without it, `collect` exits with status 2.

## Collect a bundle

### Run the collection

This command saves the snapshots of the router at `http://127.0.0.1:18000`, the fleet file and the run record of an SSH fleet in the new directory `bundle`:

```bash
narwhal diagnostics collect --router http://127.0.0.1:18000 --out bundle \
  --fleet narwhal-fleet.yaml --artifact .narwhal/runs/<name>/run.json
```

`collect` creates the `--out` directory and writes the redacted bundle to it. The parent directory must exist, but the output directory must not. `manifest.json` records the collection result for each source.

The bundle contains these sources:

| Source | Option |
| --- | --- |
| The `/health`, `/ready`, `/narwhal/state`, `/narwhal/lifecycle` and `/metrics` responses of the router | `--router` |
| The fleet file | `--fleet` |
| The logs, stage records and engine files of one run: a `runs/dev/run-<id>` directory of a local fleet, or the run directory of an SSH or Kubernetes fleet | `--run` |
| The instance, lifecycle and fleet files of a local fleet, and the files of its current run | `--instance`, in place of `--run` |
| Any other regular file | `--artifact`, once for each file |

From the run directory of an SSH or Kubernetes fleet, `--run` collects `run.json`, `deployment-status.json` and the `.json`, `.log`, `.stdout` and `.stderr` files under `stages/`. Name any other file of the run with `--artifact`.

`collect` sends its requests as diagnostic requests, so a standby router returns its own document for `/narwhal/state` and `/narwhal/lifecycle`. To compare both routers of a pair, collect one bundle from each.

### Read the result

`collect` prints a JSON object with the `status` and the `bundle` directory. For each source, `manifest.json` records the outcome, the size and the SHA-256.

| `status` | Exit status | Meaning |
| --- | :---: | --- |
| `success` | 0 | Every source was read in full. Redaction can still shorten a log. |
| `partial` | 3 | At least one source failed, timed out, was excluded or exceeded the configured byte limit. `manifest.json` lists it. |

A router that is not ready returns HTTP 503 for `/ready`, so its bundle is `partial`.

The default timeout is 5 seconds per source and 30 seconds for the complete collection. Each source is limited to 8 MiB, and `collect` keeps the first 8 MiB of a larger source. `--source-timeout`, `--timeout` and `--max-source-bytes` change these limits.

### Check the bundle before you share it

`collect` redacts each source before it writes it. It replaces the values of credential fields, bearer and basic credentials, credentials in URLs and the values of credential variables of its environment with `[REDACTED]`. For non-JSON files, the command drops the rest of the file at the first detected credential or request content. To find such a file, compare `source_bytes` with `bytes` in `manifest.json`. Keep the original logs. `collect` omits credential files such as a secrets file, an `.env` file or a private key. `collect` also removes prompts, messages and completions, and omits `journal.jsonl`, `journal.jsonl.1` and `completion.json`.

!!! warning

    `--include-request-content` keeps the request journal and the prompt and completion fields in the bundle. Use it only when the recipient may read the requests of the clients.

Redaction works on patterns. Read the bundle before it leaves the site.

## Copy the evidence of a Kubernetes fleet

On Kubernetes, the run directory is on the state volume of the cluster. `narwhal deploy status` copies the run record and the finished attempts into the run directory on the workstation:

```bash
narwhal deploy status --target kubernetes
```

The fleet controller runs an export Job for each copy. An export replaces the run record and no other file. It stops when the run directory has a file of the same name with other content. `narwhal deploy run --target kubernetes` copies the evidence in the same way while it follows the fleet.

For the layout of the directory, see [Run directory](../reference/files/run-directory.md).

## Access an SSH deployment host

### Open a shell on a host

`shell` opens an interactive shell on the host of a role of an SSH fleet. `--role` selects the role, such as `router` or `engine-1`:

```bash
narwhal deploy shell --role router
```

When the fleet's run directory has a run record, the shell opens in the host image, in the deployment directory of the run, with the environment of the role loaded. Otherwise it is a login shell on the host.

### Forward a router port

`tunnel` forwards ports on `127.0.0.1` of the workstation to the host of a role until it is interrupted. Each `--forward` accepts a workstation port and a host port. The role is `router` by default, and `--role standby-router` selects the other router of a pair.

A router listens on the address of its URL. Take the address and the port from the router line of `narwhal fleet status`, and pass the address as `--remote-address`. `--remote-address` takes an IP address, not a host name:

```bash
narwhal deploy tunnel --forward 18000:<router port> --remote-address <router address>
```

`tunnel` prints `Keep this terminal open; Ctrl-C closes its forwards. SSH errors appear here.` and keeps the forward open. The router is then reachable at `http://127.0.0.1:18000` on the workstation.

Every route of the router except the completion routes, `/v1/models`, `/health` and `/ready` needs the control token as a bearer token. For the routes, see [Authentication](../reference/http-api/control.md#authentication).
