---
description: Start four engines and a router on one machine with narwhal dev demo, send a request and remove the fleet.
---

# Local quick start

This page starts four llama.cpp engines and a router on one Linux or WSL2 machine with `narwhal dev demo`, sends one request through the router and removes the fleet. For the templates, the engine builds and the other options of a local fleet, see [Running a local fleet](../deploy/local.md).

## Prerequisites

- Complete [Installation](installation.md) on the machine, and run every command on this page from that Python environment.
- Check the machine against the requirements in [Running a local fleet](../deploy/local.md).

## Start the fleet under load

`demo` writes the fleet file `runs/dev/fleet.yaml`, downloads the engine build and the model that the default template pins, and starts four engines and a router. It then sends load through the router:

```bash
narwhal dev demo
```

The load has two phases of 30 s each with 8 requests in flight. The first phase asks for long replies, and the second sends long prompts. In a terminal, `demo` shows the live view while the load runs, and the view shows the engines change roles. For each part of the view, see [Reading the live view](../observe/live-view.md).

`demo` then prints a JSON object with the requests that each phase sent and failed, the role switches and the final split of prefill and decode engines. It exits with status 1 when a request fails.

## Send a request

```bash
narwhal dev ask "What is the capital of France?"
```

`ask` sends the prompt through the router and prints a JSON object with the reply, its time to first token, its output tokens per second and the engines that served its prefill and decode.

## Remove the fleet

!!! warning

    `down --delete` deletes the run directory with its fleet file, downloads and logs. Copy the logs first when you need them.

```bash
narwhal deploy down --target local --delete
```

`down --delete` stops the router and the engines, then deletes `runs/dev`.
