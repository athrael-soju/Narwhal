---
description: Collect a redacted diagnostic bundle with narwhal diagnostics collect, copy the evidence of a Kubernetes fleet, and reach a host with deploy shell and deploy tunnel.
---

# Collecting diagnostics

Two tasks use these commands:

- **Save evidence**: `narwhal diagnostics collect` writes the state of a router and the files of a run to a redacted bundle. See [Collect a bundle](#collect-a-bundle). For a Kubernetes fleet, also [copy its evidence](#copy-the-evidence-of-a-kubernetes-fleet) from the cluster.
- **Reach a host of an SSH fleet**: `narwhal deploy shell` opens a shell, and `narwhal deploy tunnel` forwards a router port. See [Reach a host of an SSH fleet](#reach-a-host-of-an-ssh-fleet).

For the options, see [`narwhal`](../reference/cli/narwhal.md) and [`narwhal deploy`](../reference/cli/deploy.md). For the files of a bundle and what redaction removes, see [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Collect a bundle

`collect` reads a router over HTTP, so the workstation must reach the router. For a fleet on SSH hosts, [forward the router port](#forward-a-router-port) first. `collect` sends the control token from `NARWHAL_ROUTER_TOKEN`, and exits with status 2 without it.

### Run the collection

This command saves the snapshots of the router at `http://127.0.0.1:18000`, the fleet file and the run record of an SSH fleet in the new directory `bundle`:

```bash
narwhal diagnostics collect --router http://127.0.0.1:18000 --out bundle \
  --fleet narwhal-fleet.yaml --artifact .narwhal/runs/<name>/run.json
```

`collect` creates the `--out` directory and writes the redacted bundle to it. The parent directory must exist, and the directory itself must not. `manifest.json` in the bundle lists every source with its outcome, so read it to see what was collected.

The bundle contains these sources:

| Source | Option |
| --- | --- |
| The `/health`, `/ready`, `/narwhal/state`, `/narwhal/lifecycle` and `/metrics` responses of the router | `--router` |
| The fleet file | `--fleet` |
| The logs, stage records and engine files of one run: a `runs/dev/run-<id>` directory of a local fleet, or the run directory of an SSH or Kubernetes fleet | `--run` |
| The instance, lifecycle and fleet files of a local fleet, and the files of its current run | `--instance`, in place of `--run` |
| Any other regular file | `--artifact`, once for each file |

From the run directory of an SSH or Kubernetes fleet, `--run` takes `run.json`, `deployment-status.json` and the `.json`, `.log`, `.stdout` and `.stderr` files under `stages/`. Name any other file of the run with `--artifact`.

`collect` sends its requests as diagnostic requests, so a standby router returns its own document for `/narwhal/state` and `/narwhal/lifecycle`. To compare both routers of a pair, collect one bundle from each.

### Read the result

`collect` prints a JSON object with the `status` and the `bundle` directory. For each source, `manifest.json` records the outcome, the size and the SHA-256.

| `status` | Exit status | Meaning |
| --- | :---: | --- |
| `success` | 0 | Every source was collected in full. |
| `partial` | 3 | A source failed, timed out, was excluded or was cut at the byte limit. `manifest.json` lists it. |

A router that is not ready returns HTTP 503 for `/ready`, so its bundle is `partial`.

`collect` allows 5 seconds for each source and 30 seconds for the whole collection, and it keeps the first 8 MiB of each source. `--source-timeout`, `--timeout` and `--max-source-bytes` change these limits.

### Check the bundle before you share it

`collect` redacts each source before it writes it. It replaces the values of credential fields, bearer and basic credentials, credentials in URLs and the values of credential variables of its environment with `[REDACTED]`. In a file that is not JSON, it cuts the first line with a credential at the credential and drops the rest of the file. It leaves out credential files such as a secrets file, an `.env` file or a private key. It also removes prompts, messages and completions, and leaves out `journal.jsonl` and `completion.json`.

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

## Reach a host of an SSH fleet

### Open a shell on a host

`shell` opens an interactive shell on the host of a role of an SSH fleet. `--role` selects the role, such as `router` or `engine-1`:

```bash
narwhal deploy shell --role router
```

When the fleet's run directory has a run record, the shell opens in the host image, in the deployment directory of the run, with the environment of the role loaded. Otherwise it is a login shell on the host.

### Forward a router port

`tunnel` forwards ports on `127.0.0.1` of the workstation to the host of a role until it is interrupted. Each `--forward` takes a workstation port and a host port. The role is `router` by default, and `--role standby-router` selects the other router of a pair.

A router listens on the address of its URL. Take the address and the port from the router line of `narwhal fleet status`, and pass the address as `--remote-address`. `--remote-address` takes an IP address, not a host name:

```bash
narwhal deploy tunnel --forward 18000:<router port> --remote-address <router address>
```

`tunnel` prints `Keep this terminal open; Ctrl-C closes its forwards. SSH errors appear here.` and keeps the forward open. The router is then reachable at `http://127.0.0.1:18000` on the workstation.

Every route of the router except the completion routes, `/v1/models`, `/health` and `/ready` needs the control token as a bearer token. For the routes, see [Authentication](../reference/http-api/control.md#authentication).
