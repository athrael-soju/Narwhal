"""Pinned Gateway API and Inference Extension CRD bundles and their kubeconform schemas."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

import yaml

DESCRIPTION = (
    "Fetch the pinned Gateway API and Inference Extension CRDs, and write their schemas.\n"
    "\n"
    "`python tools/maintenance/gateway_crds.py <directory>` downloads each bundle below, "
    "checks it\n"
    "against the SHA-256 pinned here, and keeps it in the directory. It writes each "
    "served CRD\n"
    "version's schema as kubeconform reads it, to "
    "`<directory>/<group>/<kind>_<version>.json`, as\n"
    "`operator_schemas.py` does for the Prometheus Operator. `make chart-check` "
    "validates the\n"
    "chart's HTTPRoute and InferencePool against them, and `make chart-e2e` installs the "
    "bundles.\n"
    "\n"
    "- Gateway API v1.7.0, the standard channel:\n"
    "  https://github.com/kubernetes-sigs/gateway-api/releases/tag/v1.7.0\n"
    "- Gateway API Inference Extension v1.6.2, the `inference.networking.k8s.io/v1` "
    "InferencePool:\n"
    "  "
    "https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/tag/v1.6.2\n"
)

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
    """Bytes of a pinned CRD bundle, downloaded unless the directory holds a verified copy."""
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
    """Write the CRD bundles and the schema of each served CRD version, and return bundle paths."""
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
    """Fetch the bundles and write their schemas in the directory given on the command line."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("directory", type=Path, help="directory for the bundles and schemas")
    args = parser.parse_args()
    install(args.directory)
    print(
        f"wrote the Gateway API {GATEWAY_API_VERSION} and Inference Extension "
        f"{INFERENCE_EXTENSION_VERSION} schemas in {args.directory}"
    )


if __name__ == "__main__":
    main()
