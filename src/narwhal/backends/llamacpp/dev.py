"""Direct start of a llama.cpp server on a workstation."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...deployment.provision.direct_start import DirectEngine, DirectStart, NominalFigures

VERSION_TIMEOUT_S = 20
_BUILD = re.compile(r"\(build (\d+), commit ([0-9a-f]+)\)")
# Message of the dynamic loader for a library that the machine does not have.
_MISSING_LIBRARY = re.compile(r"error while loading shared libraries: (\S+): cannot open")
PROBE_PROMPT = " ".join(["The quick brown fox jumps over the lazy dog."] * 12)
PROBE_OUTPUT_TOKENS = 16


def _positive(timings: Any, name: str) -> float:
    value = timings.get(name) if isinstance(timings, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
        raise ValueError(f"the engine reply carries no positive timings.{name}")
    return float(value) / 1000


class LlamacppDirect(DirectStart):
    """Command, environment and probe of a llama.cpp server started as a process."""

    # llama.cpp reads its API key from LLAMA_API_KEY.
    key_variable = "LLAMA_API_KEY"

    def environment(
        self, binary: Path, inherited: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Environment that lets the binary load the libraries next to it."""
        search = (os.environ if inherited is None else inherited).get("LD_LIBRARY_PATH")
        beside = str(binary.resolve().parent)
        return {"LD_LIBRARY_PATH": os.pathsep.join(filter(None, [beside, search]))}

    def check(self, binary: Path, runtime: dict[str, Any]) -> str:
        """Check the build of the binary against the template and return its version."""
        try:
            result = subprocess.run(
                [str(binary), "--version"],
                capture_output=True,
                text=True,
                timeout=VERSION_TIMEOUT_S,
                env={**os.environ, **self.environment(binary)},
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"{binary} --version failed: {exc}") from exc
        found = _BUILD.search(result.stdout + result.stderr)
        if found is None and (missing := _MISSING_LIBRARY.search(result.stderr + result.stdout)):
            raise ValueError(
                f"{binary} needs the shared library {missing.group(1)}, which this machine "
                "does not have; install it and run again"
            )
        if result.returncode or found is None:
            lines = (result.stderr or result.stdout).strip().splitlines()
            detail = f": {lines[-1]}" if lines else ""
            raise ValueError(f"{binary} --version reported no llama.cpp build{detail}")
        build = int(found.group(1))
        if build != runtime["build"]:
            raise ValueError(f"template requires llama.cpp build {runtime['build']}; found {build}")
        return f"b{build}-{found.group(2)}"

    def command(self, binary: Path, engine: DirectEngine) -> list[str]:
        """Command line that starts one engine."""
        runtime = engine.runtime
        slots = runtime["slots"]
        return [
            str(binary),
            "--model",
            str(engine.model),
            "--alias",
            engine.served_name,
            "--host",
            engine.host,
            "--port",
            str(engine.port),
            "--ctx-size",
            str(runtime["context_tokens"] * slots),
            "--parallel",
            str(slots),
            "--threads",
            str(engine.threads),
            "--n-gpu-layers",
            "all" if engine.accelerated else "0",
            "--cache-ram",
            "0",
            "--slot-save-path",
            str(engine.shared_dir),
            "--metrics",
            "--slots",
            "--no-webui",
            *runtime.get("extra_args", []),
        ]

    def probe(self, served_name: str) -> tuple[str, dict[str, Any]]:
        """Path and body of the request that measures an engine."""
        body = {
            "model": served_name,
            "prompt": PROBE_PROMPT,
            "max_tokens": PROBE_OUTPUT_TOKENS,
            "temperature": 0,
            "cache_prompt": False,
            "ignore_eos": True,
        }
        return "/v1/completions", body

    def probe_requests(self, runtime: dict[str, Any]) -> int:
        """Number of probe requests to send at once."""
        return int(runtime["slots"])

    def figures(self, reply: dict[str, Any], runtime: dict[str, Any]) -> NominalFigures:
        """Nominal speeds and capacity of an engine from a probe reply."""
        timings = reply.get("timings")
        return NominalFigures(
            prefill_token_s=_positive(timings, "prompt_per_token_ms"),
            token_interval_s=_positive(timings, "predicted_per_token_ms"),
            kv_capacity_tokens=runtime["context_tokens"] * runtime["slots"],
            max_requests=runtime["slots"],
        )
