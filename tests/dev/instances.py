"""A dev template and instance on simulated engines, for the dev command tests."""

import copy
import hashlib
import random
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from narwhal.backends import load
from narwhal.deployment.provision.direct_start import DirectStart, NominalFigures
from narwhal.dev import direct, template
from narwhal.dev.template import _check_free_ports, _read_template

MODEL_BYTES = b"simulated model file"


class Simulated(DirectStart):
    # The port of an engine that exits at once.
    crash: int | None = None

    def check(self, binary, runtime):
        return "simulated-1"

    def environment(self, binary):
        return {"PYTHONPATH": str(ROOT)}

    def command(self, binary, engine):
        if self.crash == engine.port:
            return [str(binary), "-c", "raise SystemExit(3)"]
        return [
            str(binary),
            "-m",
            "tools.measurement.simulated_engine",
            "--backend",
            "llamacpp",
            "--iid",
            f"engine-{engine.port}",
            "--port",
            str(engine.port),
            "--token-interval",
            "0.001",
            "--prefill-seconds",
            "0",
            "--state-dir",
            str(engine.shared_dir),
        ]

    def probe(self, served_name):
        return "/v1/completions", {"model": served_name, "prompt": "probe", "max_tokens": 1}

    def figures(self, reply, runtime):
        return NominalFigures(0.0001, 0.002, runtime["context_tokens"] * runtime["slots"], 2)


def free_port_base(count: int) -> int:
    for _ in range(50):
        # Below the ports the kernel hands to outgoing connections.
        base = random.randrange(20000, 32000)
        try:
            _check_free_ports(set(range(base, base + count + 2)), "127.0.0.1")
        except ValueError:
            continue
        return base
    raise AssertionError("no free port range")


class DirectInstance(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.model = self.folder / "model.gguf"
        self.model.write_bytes(MODEL_BYTES)
        self.spec = copy.deepcopy(_read_template("direct-qwen35-08b-v1.json"))
        self.spec["model"]["sha256"] = hashlib.sha256(MODEL_BYTES).hexdigest()
        self.root = self.folder / "instance"
        backend = replace(load("llamacpp"), direct=Simulated)
        for patched in (
            patch.object(direct, "load_backend", return_value=backend),
            patch.object(direct, "_available_mib", return_value=64000),
        ):
            patched.start()
            self.addCleanup(patched.stop)

    def init(self, **changes):
        settings = {
            "template": self.spec,
            "engine_binary": Path(sys.executable),
            "model_path": self.model,
            "engine_count": 2,
            "port_base": free_port_base(2),
            **changes,
        }
        return template.materialize(self.root, **settings)


ROOT = Path(__file__).resolve().parents[2]
