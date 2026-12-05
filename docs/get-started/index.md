---
description: Install the narwhal-inference wheel from PyPI, check its commands and choose the quick start of a target.
---

# Get started

Install Narwhal in a Python virtual environment on Linux or WSL2. Then choose the quick start that matches where your compute is: one machine, hosts you reach over SSH or a Kubernetes cluster.

## Requirements

| Requirement | Supported |
| --- | --- |
| OS | Linux, Windows with WSL2, or macOS on Apple silicon for the local target |
| CPU architecture | x86-64 on Linux and WSL2, arm64 on macOS, for the local target |
| Python | 3.11 or newer, and 3.11.4 or newer for the local target |

## Install the package

Check that `python3` meets the Python requirement:

```bash
python3 --version
```

On macOS, the `python3` of the Command Line Tools is Python 3.9, and pip finds no `narwhal-inference` release for it. Install a newer Python, for example from python.org or Homebrew, and create the environment with it. On Debian and Ubuntu, `python3 -m venv` needs the `python3-venv` package.

Create a virtual environment and install `narwhal-inference` in it:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
```

Activate the environment in every shell that runs a Narwhal command.

## Verify the installation

The wheel installs seven commands. Print the help of the `narwhal` command, which lists each one in its last section:

```bash
narwhal --help
```

## Start a first fleet

Choose the quick start by the compute you already have:

| You have | Quick start | It runs |
| --- | --- | --- |
| One Linux or WSL2 machine with an NVIDIA GPU or only a CPU, or an Apple silicon Mac | [Local quick start](local-quick-start.md) | Four llama.cpp engines and a router as processes on that machine |
| GPU hosts that a management workstation reaches over SSH | [SSH quick start](ssh-quick-start.md) | A fleet on the hosts, deployed with one command from the workstation |
| A Kubernetes cluster with GPU nodes | [Kubernetes quick start](kubernetes-quick-start.md) | The `narwhal` chart and a fleet from one NarwhalFleet resource |
