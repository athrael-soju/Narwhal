"""Runtime check of a prepared launch plan."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from narwhal.files import digest, write_once

from ..pipeline import stages
from .backend import plan_launcher
from .docker import docker
from .plan import (
    HOOK_MOUNT,
    MODEL_MOUNT,
    append_private,
    check_model_files,
    container_options,
    env_file_name,
    kv_events_directory,
    model_file_changed,
    option,
    read_env,
    requires_remote_code,
)
from .verdict import verdict

CONTAINER_LAUNCHER = f"{HOOK_MOUNT}/launch_engine.py"


@dataclass(frozen=True)
class CheckContext:
    """Launch plan, log and environment of one runtime check."""

    run: Path
    plan: dict
    log: str
    environment: dict[str, str]
    tokenizer: str
    trust_remote_code: bool

    @property
    def native(self) -> bool:
        """Whether the plan uses the native backend."""
        return self.plan.get("backend") == "native"

    @property
    def launcher_path(self) -> str:
        """Path of the launcher script as the Python of the engine sees it."""
        return str(self.run / "hook/launch_engine.py") if self.native else CONTAINER_LAUNCHER

    def failure(self, message: str) -> ValueError:
        """Error that names the check log to inspect."""
        return ValueError(f"{message}; inspect {self.run / self.log}")


def require_cache_binding(record: dict, run: Path, plan: dict) -> None:
    """Reject a cache capture record made under another serving plan."""
    expected = {
        "image": plan["image"],
        "expected_packages": plan["expected_packages"],
        "revision": plan["revision"],
        "model_config_sha256": plan["model_config_sha256"],
        "launch_config_sha256": plan["launch_sha256"],
        "plan_sha256": digest(run / "launch.json"),
        "launcher_sha256": plan["launcher_sha256"],
        "cache_capture_sha256": plan["cache_capture_sha256"],
    }
    if any(record.get(key) != value for key, value in expected.items()):
        raise ValueError("live cache capture differs from the checked serving plan")


def launcher_probe(context: CheckContext) -> list[str]:
    """Runtime check arguments that run the launcher's own check."""
    plan = context.plan
    arguments = list(plan["args"][3:])
    return [
        context.launcher_path,
        "_check",
        json.dumps(plan["expected_packages"]),
        json.dumps(arguments),
    ]


def check_context(
    run: Path, plan: dict, log: str, environment: dict[str, str], *, model_metadata: bool = True
) -> CheckContext:
    """Check context of a plan with the tokenizer and remote-code setting of its arguments."""
    mapping = plan_launcher(plan).launch_settings
    default_tokenizer = plan["model_dir"] if plan.get("backend") == "native" else MODEL_MOUNT
    flag = mapping.settings["tokenizer"].flag
    tokenizer = (flag and option(plan["args"], flag)) or default_tokenizer
    trust_remote_code = mapping.remote_code_flag in plan["args"]
    if (
        model_metadata
        and requires_remote_code(
            Path(plan["model_dir"]), include_tokenizer=tokenizer == default_tokenizer
        )
        and not trust_remote_code
    ):
        raise ValueError(f"Model metadata requires {mapping.remote_code_flag} in the launch record")
    return CheckContext(run, plan, log, environment, tokenizer, trust_remote_code)


def check(run: Path, plan: dict) -> None:
    """Run the runtime check of a container or native plan and write checked.json."""
    engine = plan_launcher(plan)
    native = plan.get("backend") == "native"
    if plan.get("backend") == "kubernetes":
        raise ValueError("a Kubernetes plan's check reads the records of its engine pod")
    log = start_check(run, plan)
    context = check_context(run, plan, log, read_env(run / env_file_name(plan)))
    if native:
        model_path = Path(plan["model_path"])
        if not model_path.exists():
            raise ValueError(f"native model path is missing: {model_path}")
        if model_file_changed(plan):
            raise ValueError("native model file changed after launch preparation")
        check_model_files(plan)
        arguments = engine.runtime_probe(context)
        output = run_native_check(run, plan, log, arguments, context.environment)
        identity = {
            "backend": "native",
            "python_executable": plan["python_executable"],
            "expected_packages": plan["expected_packages"],
        }
    else:
        if model_file_changed(plan):
            raise ValueError("model file changed after launch preparation")
        check_model_files(plan)
        arguments = engine.runtime_probe(context)
        inspection = inspect_image(run, plan, log)
        output = docker(
            [
                "run",
                "--rm",
                *container_options(plan),
                "--entrypoint",
                "python3",
                plan["image"],
                *arguments,
            ],
            run,
            log,
        )
        identity = {"image_id": inspection["Id"]}
    finish_check(context, judge(context, output), identity)


def judge(context: CheckContext, output: str) -> dict:
    """Verdict on the output of a runtime check, with the log named on failure."""
    try:
        return verdict(
            plan_launcher(context.plan).probe_reader, context.plan, context.environment, output
        )
    except ValueError as error:
        raise context.failure(str(error)) from None


def finish_check(context: CheckContext, judged: dict, identity: dict) -> None:
    """Write checked.json and print the result of the runtime check."""
    run, plan = context.run, context.plan
    engine = plan_launcher(plan)
    write_checked(run, judged["evidence"], identity)
    print(engine.check_summary)
    for note in judged["notes"]:
        print(note)
    cache = engine.prefix_cache_name
    planned = plan.get("kv_events")
    if not judged["evidence"]["prefix_caching"]:
        print(f"{cache} is off; the engine publishes no cache events.")
    elif planned is None:
        print(f"{cache} is on; cache-event publication is disabled.")
    else:
        print(f"{cache} is on; cache events publish under {planned['socket_dir']}.")


def read_checked(run: Path) -> dict:
    """Runtime check record of a launch directory."""
    return json.loads((run / "checked.json").read_text())


def require_checked(run: Path, plan: dict) -> None:
    """Reject a launch directory whose runtime check belongs to another plan."""
    checked = read_checked(run)
    if checked["plan_sha256"] != digest(run / "launch.json"):
        raise ValueError("launch plan changed after its runtime check")
    if plan.get("backend") == "native" and (
        checked.get("backend") != "native"
        or checked.get("python_executable") != plan["python_executable"]
        or checked.get("expected_packages") != plan["expected_packages"]
    ):
        raise ValueError("native runtime check differs from the launch plan")
    if (plan.get("backend") == "kubernetes") != (checked.get("backend") == "kubernetes"):
        raise ValueError("runtime check backend differs from the launch plan")


def start_check(run: Path, plan: dict) -> str:
    """Record a new check attempt in the check log and return the log name."""
    log = "runtime-check.log" if plan.get("backend") == "native" else "image-check.log"
    if (run / "checked.json").exists():
        require_checked(run, plan)
    kv_events_directory(plan)
    append_private(
        run / log,
        "\n"
        + json.dumps(
            {"check_attempt": uuid.uuid4().hex, "plan_sha256": digest(run / "launch.json")}
        )
        + "\n",
    )
    return log


def inspect_image(run: Path, plan: dict, log: str) -> dict:
    """Docker inspection of the local image, refused when it differs from the image of the plan."""
    inspection = json.loads(docker(["image", "inspect", plan["image"]], run, log))[0]
    expected = plan["image"]
    if expected.startswith("sha256:"):
        matches = inspection["Id"] == expected
    else:
        matches = expected in inspection.get("RepoDigests", [])
    if not matches:
        raise ValueError("local image identity differs from the launch plan")
    return inspection


def run_native_check(
    run: Path, plan: dict, log: str, arguments: list[str], env: dict[str, str]
) -> str:
    """Output of the runtime check run by the Python of the plan."""
    result = stages.run(
        [plan["python_executable"], *arguments],
        env={**os.environ, **env},
        stage="native-runtime-check",
        log=run / log,
    )
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ValueError(
            f"native runtime check exited {result.returncode}: "
            f"{detail[-1] if detail else 'empty stderr'}; inspect {run / log}"
        )
    return result.stdout


def write_checked(run: Path, fields: dict, identity: dict) -> None:
    """Write checked.json once with the plan digest and the checked identity."""
    evidence = {"plan_sha256": digest(run / "launch.json"), **fields, **identity}
    write_once(
        run / "checked.json",
        json.dumps(evidence),
        "runtime identity changed; prepare a fresh launch directory",
    )
