---
description: Start four engines and a router on one machine with narwhal dev demo, send a request and remove the fleet.
type: guide
---

# Local quick start

Start four llama.cpp engines and a router on one Linux, WSL2 or Apple silicon macOS machine. The demo changes the workload halfway through so you can watch engines switch between processing prompts (prefill) and generating replies (decode).

Before you begin, [install Narwhal](index.md) and check the [local fleet requirements](../deploy/local.md). Run the commands below in the Python environment where you installed Narwhal.

<a id="start-the-fleet-under-load"></a>

## Watch the engines change roles

```bash
narwhal dev demo
```

The demo writes `runs/dev/fleet.yaml`, downloads the engine build and model pinned by the default template, and starts the fleet. It keeps eight requests in flight. For the first 30 seconds it asks for long replies. For the next 30 seconds it sends long prompts.

In the terminal, watch the role column as the workload changes. When the demo finishes, the JSON summary reports the request and failure counts for each phase, the role switches and the final number of engines in each role. If a request fails, the command exits with status 1. For the fields of the view, see [Reading the live view](../observe/live-view.md).

<a id="send-a-request"></a>

## Send your own request

```bash
narwhal dev ask "What is the capital of France?"
```

The JSON response contains the reply, the IDs of the engines that handled prefill and decode, the time to first token and the output tokens per second.

If Narwhal is useful to you, [star it on GitHub](https://github.com/athrael-soju/Narwhal). Stars help other people find the project.

## Remove the fleet

!!! warning

    Copy any logs you want to keep. This command stops the router and engines and deletes `runs/dev`, including the fleet file, downloads and logs.

```bash
narwhal deploy down --target local --delete
```
