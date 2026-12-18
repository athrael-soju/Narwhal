"""Fake release manifest, fleet and cosign for the release verification tests."""

import json
import sys
from pathlib import Path

from narwhal.deployment.spec import release_manifest

INDEX = "sha256:" + "a" * 64
PLATFORM_MANIFEST = "sha256:" + "b" * 64
CONFIG = "sha256:" + "c" * 64
CHART = "sha256:" + "d" * 64


def entry(reference: str) -> dict:
    """Release manifest entry of an image reference with one linux/amd64 platform."""
    digest = reference.rsplit("@", 1)[1]
    return {
        "reference": reference,
        "digest": digest,
        "platforms": {"linux/amd64": {"manifest": PLATFORM_MANIFEST, "image_id": CONFIG}},
    }


def document(version: str = "1.2.3") -> dict:
    """Release manifest of a version with the Narwhal images, the upstream images and the charts."""
    references = {
        "narwhal": f"ghcr.io/narwhal-inference/narwhal@{INDEX}",
        "narwhal-host": f"ghcr.io/narwhal-inference/narwhal-host@{INDEX}",
        **release_manifest.UPSTREAM,
    }
    return {
        "schema": "narwhal.release-manifest",
        "schema_version": 1,
        "version": version,
        "images": {name: entry(reference) for name, reference in references.items()},
        "engines": {},
        "charts": {
            name: {
                "reference": f"oci://ghcr.io/narwhal-inference/charts/{name}:{version}",
                "digest": CHART,
            }
            for name in release_manifest.CHARTS
        },
    }


def encode(value: dict) -> bytes:
    """Release manifest as the bytes of its published file."""
    return (json.dumps(value, indent=2) + "\n").encode()


FAKE_COSIGN = """#!{python} -I
import json, sys
from pathlib import Path
here = Path(__file__).parent
args = sys.argv[1:]
call = {{
    "args": args,
    "blob": Path(args[1]).read_text(),
    "bundle": Path(args[args.index("--bundle") + 1]).read_text(),
}}
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps(call) + "\\n")
sys.stderr.write((here / "stderr").read_text())
sys.exit(int((here / "status").read_text()))
"""


def fake_cosign(directory: Path, status: int = 0, stderr: str = "") -> Path:
    """Write a fake cosign that logs each call and exits with the given status and stderr."""
    directory.mkdir(parents=True, exist_ok=True)
    cosign = directory / "cosign"
    cosign.write_text(FAKE_COSIGN.format(python=sys.executable))
    cosign.chmod(0o755)
    (directory / "status").write_text(str(status))
    (directory / "stderr").write_text(stderr)
    return directory


def cosign_calls(directory: Path) -> list[dict]:
    """Calls logged by the fake cosign in a directory."""
    log = directory / "calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def fleet(data: bytes | None = None, version: str = "1.2.3") -> dict:
    """Fleet resource whose spec pins the release manifest when its bytes are given."""
    spec: dict = {}
    if data is not None:
        spec["release"] = {"version": version, "manifestSha256": release_manifest.sha256(data)}
    return {"spec": spec}
