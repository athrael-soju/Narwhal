---
description: Install the narwhal-inference package from PyPI on Linux with Python 3.11 or newer.
---

# Installing Narwhal from PyPI

`narwhal-inference` installs the `narwhal` Python package and seven commands for local development, engine launch, attestation, profiling, preflight, routing and router election. The package requires Linux and Python 3.11 or newer.

Install the package in a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
narwhal-serve --version
narwhal --help
```

## Verifying the installation

Expected `narwhal-serve --version` output:

```text
narwhal-inference <version>
```

- `narwhal --help` lists the seven installed commands.
- Each command accepts `--version` before its operational arguments.
- Each `--version` invocation exits with status 0.

For each deployment:

1. Record the version with the fleet configuration, engine image, and profiles.
2. Pin the approved version on every router host.

## Before serving requests

The package installs the router and its commands. Provision the engines separately: vLLM with NIXL, SGLang with Mooncake, or TensorRT-LLM with UCX or NIXL.

Then follow [Deploying a fleet](Deploy.md) to qualify the rest of the production inputs:

- engine attestation
- a fleet configuration
- measured profiles

## Installing from a source checkout

In a repository checkout, `make setup` installs Narwhal and its development dependencies into `.venv`.

If `--version` prints `narwhal-inference unknown (distribution metadata unavailable)`, run `python -m pip install -e .`.
