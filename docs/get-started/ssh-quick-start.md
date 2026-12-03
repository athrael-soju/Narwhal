---
description: Deploy a first fleet to SSH hosts with one narwhal deploy run command, send a request and stop the fleet.
---

# SSH quick start

This page deploys a first fleet to SSH hosts with one `narwhal deploy run` command from a management workstation, sends one request through the router and stops the fleet. For the fleet file, the router pair and each stage of the run, see [Deploying to SSH hosts](../deploy/ssh.md).

## Prerequisites

- Complete [Installation](installation.md) on the workstation. The workstation needs OpenSSH 8.5 or later.
- Prepare every host as [SSH host preparation](../deploy/ssh-hosts.md) describes. Every engine host needs a GPU, and all engine hosts need the same GPU product.
- Write the host key of every host to a known-hosts file, as [SSH host preparation](../deploy/ssh-hosts.md) describes. `run` logs in only to a host whose key the file holds.
- Install cosign v3 on the workstation. `run` checks the signature of the release manifest with it. See [Verifying a release](../deploy/release.md).

## Deploy the fleet

Run the command from a directory that holds no `narwhal-fleet.yaml` and no `narwhal-fleet-secrets.yaml`. `--hosts` takes the SSH destination of each engine host, `--known-hosts` the known-hosts file, and `--model` the Hugging Face Hub repository of the model:

```bash
narwhal deploy run \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model hf://<owner>/<name>
```

`run` first writes the fleet file `narwhal-fleet.yaml` and, beside it, `narwhal-fleet-secrets.yaml` at mode 0600 with a generated router token. To write them, it pulls the host image of the release on each host, inspects the host from it and fetches the model once into `runs/models` on the workstation.

The fleet file names one router on the host of the first engine. `run` derives the engines from the hosts: two engines on a single host, or one engine on each of several hosts.

`run` then checks the Docker daemon and the listening ports of each host and runs every stage up to `monitoring`. It keeps the run record in `.narwhal/runs/first-fleet`. In a terminal, `run` shows each stage as it runs and ends with `first-fleet is serving`, the addresses of the router, Prometheus and Grafana, and the commands that check and reach the fleet.

When a host check or a stage fails, `run` stops. For a stage, it prints the stage, a recovery link and the directory of its evidence. Repair the cause and run `narwhal deploy run` with no first-run options. `run` reads the fleet file that it wrote and resumes at the stage that did not pass. For the causes, see [Deployment stages](../troubleshooting/deploy.md).

## Check the fleet

```bash
narwhal deploy status
```

`status` prints the state and evidence of each stage from the run record and checks on the hosts whether each process that the run started still runs.

## Send a request

The summary of `run` holds a `narwhal deploy tunnel` command that forwards port 18000 of the workstation to the router. Run that command in a second terminal and leave it running. The command has this form:

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

The served model name is the last part of the `--model` source. Send a chat completion through the tunnel:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "<name>", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

The router returns the completion as one JSON object. For the request and response fields, see [Completion routes](../reference/http-api/completions.md).

## Stop the fleet

```bash
narwhal deploy down
```

`down` stops the monitoring stack, the router, the sidecars and the engines that the run started, and prints each as stopped or not running. A later `narwhal deploy run` starts the fleet again from the same fleet file.
