---
description: Install the narwhal-inference wheel from PyPI in a virtual environment and check its commands.
---

# Installation

This page installs the `narwhal-inference` wheel from PyPI in a virtual environment and checks the commands that it installs.

To start a first fleet, see [Get started](index.md). For the installed commands and their options, see [Reference](../reference/index.md).

## Requirements

| Requirement | Supported |
| --- | --- |
| OS | Linux, or Windows with WSL2 |
| Python | 3.11 or newer |

A fleet on the same machine needs more than the package does. See [Running a local fleet](../deploy/local.md).

## Install the package

Create a virtual environment and install `narwhal-inference` in it:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
```

Activate the environment in every shell that runs a Narwhal command.

## Verify the installation

Print the installed version:

```bash
narwhal --version
```

The command prints `narwhal-inference` and the version of the installed distribution.

The wheel installs seven commands. List them with the help of the `narwhal` command, which names each one in its last section:

```bash
narwhal --help
```
