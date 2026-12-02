"""Fetch the pinned Gateway API and Inference Extension CRDs, and write their schemas.

`python tools/maintenance/gateway_crds.py <directory>` downloads each bundle below, checks it
against the SHA-256 pinned here, and keeps it in the directory. It writes each served CRD
version's schema as kubeconform reads it, to `<directory>/<group>/<kind>_<version>.json`, as
`operator_schemas.py` does for the Prometheus Operator. `make chart-check` validates the
chart's HTTPRoute and InferencePool against them, and `make chart-e2e` installs the bundles.

- Gateway API v1.7.0, the standard channel:
  https://github.com/kubernetes-sigs/gateway-api/releases/tag/v1.7.0
- Gateway API Inference Extension v1.6.2, the `inference.networking.k8s.io/v1` InferencePool:
  https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/tag/v1.6.2
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import operator_schemas

GATEWAY_API_VERSION = "v1.7.0"
INFERENCE_EXTENSION_VERSION = "v1.6.2"
BUNDLES = {
    f"gateway-api-{GATEWAY_API_VERSION}-standard-install.yaml": (
        "https://github.com/kubernetes-sigs/gateway-api/releases/download/"
        f"{GATEWAY_API_VERSION}/standard-install.yaml",
        "4e2602c4cbe1afbc394d86f4ac6522e1a5263b01133bba1e40a6d1a549e753a1",
    ),
    f"gateway-api-inference-extension-{INFERENCE_EXTENSION_VERSION}-v1-manifests.yaml": (
        "https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/"
        f"{INFERENCE_EXTENSION_VERSION}/v1-manifests.yaml",
        "f410dfca474608c02903087b47f1ac081706dfb6dfe7f83d00a7cc7e00c4ad0d",
    ),
}


def bundle(directory: Path, name: str) -> bytes:
    """One pinned bundle, from the directory or downloaded."""
    url, pinned = BUNDLES[name]
    path = directory / name
    if path.is_file() and not path.is_symlink():
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() == pinned:
            return data
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    observed = hashlib.sha256(data).hexdigest()
    if observed != pinned:
        raise SystemExit(f"{url} has SHA-256 {observed}, not the pinned one")
    operator_schemas.write(path, data)
    return data


def install(directory: Path) -> list[Path]:
    """Keep every pinned bundle in `directory`, write their schemas, and return the bundles."""
    paths = []
    for name in BUNDLES:
        documents = yaml.load_all(bundle(directory, name), Loader=operator_schemas.Loader)
        for schema_name, schema in sorted(operator_schemas.schemas(documents).items()):
            operator_schemas.write(
                directory / schema_name,
                (json.dumps(schema, indent=2, sort_keys=True) + "\n").encode(),
            )
        paths.append(directory / name)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory for the bundles and schemas")
    args = parser.parse_args()
    install(args.directory)
    print(
        f"wrote the Gateway API {GATEWAY_API_VERSION} and Inference Extension "
        f"{INFERENCE_EXTENSION_VERSION} schemas in {args.directory}"
    )


if __name__ == "__main__":
    main()
