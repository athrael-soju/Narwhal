---
description: Install the narwhal-inference wheel from PyPI, check its commands and choose the quick start of a target.
---

# Get started

This page installs the `narwhal-inference` wheel from PyPI in a virtual environment and checks the commands that it installs. A quick start for each target then starts a first fleet.

## Requirements

| Requirement | Supported |
| --- | --- |
| OS | Linux, or Windows with WSL2 |
| Python | 3.11 or newer |

## Install the package

Create a virtual environment and install `narwhal-inference` in it:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
```

Activate the environment in every shell that runs a Narwhal command.

## Verify the installation

The wheel installs seven commands. Print the help of the `narwhal` command, which names each one in its last section:

```bash
narwhal --help
```

## Start a first fleet

Each quick start takes one target from the installed package to a serving fleet:

<div class="grid cards" markdown>

-   [Local quick start](local-quick-start.md)

    ---

    Start four llama.cpp engines and a router on one Linux or WSL2 machine, on an NVIDIA GPU or on the CPU.

-   [SSH quick start](ssh-quick-start.md)

    ---

    Deploy a fleet to GPU hosts over SSH with one command from a management workstation.

-   [Kubernetes quick start](kubernetes-quick-start.md)

    ---

    Install the `narwhal` chart and deploy a fleet on GPU nodes from one NarwhalFleet resource.

</div>
