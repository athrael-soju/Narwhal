"""Tests for the release, CI, digest, fuzz and Scorecard workflows and the Dependabot config."""

from __future__ import annotations

import copy
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from narwhal.deployment.spec import release_manifest
from tools.maintenance import release as release_tool

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE_PAGE = ROOT / "docs" / "deploy" / "release.md"
RELEASE_GATE = "needs.inspect.outputs.release == 'true'"
PROVENANCE = "narwhal-inference.intoto.jsonl"
PUBLISHING_RUN = re.compile(
    r"\bdocker push\b|\bhelm push\b|push-chart|\bcosign (?:sign|attest)\b|release\.py publish"
    r"|\bgh release upload\b"
)
PUBLISHING_ACTIONS = (
    "pypa/gh-action-pypi-publish@",
    "actions/attest-build-provenance@",
    "actions/attest@",
)
ATTESTING = re.compile(r"\bcosign (?:sign|attest)\b|actions/attest(?:-build-provenance)?@")
# Each action's release on its release page when the pins were last checked.
CHECKED_ACTIONS = {
    "actions/attest": (4, 2, 2),
    "actions/attest-build-provenance": (4, 2, 2),
    "actions/checkout": (7, 0, 1),
    "actions/configure-pages": (6, 0, 0),
    "actions/deploy-pages": (5, 0, 1),
    "actions/download-artifact": (8, 0, 2),
    "actions/setup-python": (7, 1, 0),
    "actions/upload-artifact": (7, 0, 2),
    "actions/upload-pages-artifact": (5, 0, 0),
    "amannn/action-semantic-pull-request": (6, 1, 4),
    "github/codeql-action": (4, 39, 5),
    "googleapis/release-please-action": (5, 0, 0),
    "ossf/scorecard-action": (2, 6, 0),
    "pypa/gh-action-pypi-publish": (1, 14, 3),
}
# The steps api.scorecard.dev accepts in a job that publishes results.
SCORECARD_ACTIONS = (
    "actions/checkout",
    "actions/upload-artifact",
    "github/codeql-action/upload-sarif",
    "ossf/scorecard-action",
    "step-security/harden-runner",
)
STATUS_FUNCTIONS = re.compile(r"\b(?:always|failure|cancelled)\(\)")
PINNED = re.compile(r"^[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-f]{40}$")
INSTALL_PINNED = "python tools/maintenance/install_pinned.py"


def load(name: str) -> dict:
    """Parsed workflow file of `.github/workflows`."""
    return yaml.safe_load((WORKFLOWS / name).read_text())


def triggers(workflow: dict) -> dict:
    """Events that start a workflow."""
    # YAML 1.1 reads the bare key `on` as true.
    found = workflow.get("on", workflow.get(True))
    return found if isinstance(found, dict) else dict.fromkeys([found])


def needs(job: dict) -> list[str]:
    """Jobs that a job needs."""
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else list(value)


def publishes(job: dict) -> bool:
    """Whether a job pushes, signs, attests or uploads a release artifact."""
    return any(
        PUBLISHING_RUN.search(step.get("run", ""))
        or step.get("uses", "").startswith(PUBLISHING_ACTIONS)
        for step in job.get("steps", [])
    )


def gated(jobs: dict, name: str) -> bool:
    """Whether job `name` runs only after inspect found a release commit."""
    # A job is skipped when a job it needs was skipped, unless its condition calls a status
    # function.
    job = jobs[name]
    condition = str(job.get("if", ""))
    if RELEASE_GATE in condition and "inspect" in needs(job):
        return not STATUS_FUNCTIONS.search(condition)
    if STATUS_FUNCTIONS.search(condition):
        return False
    return any(gated(jobs, need) for need in needs(job))


def ungated_publishers(workflow: dict) -> list[str]:
    """Publishing jobs that can run without a release commit."""
    jobs = workflow["jobs"]
    return sorted(name for name, job in jobs.items() if publishes(job) and not gated(jobs, name))


def scorecard_violations(workflow: dict) -> list[str]:
    """Breaches of api.scorecard.dev's rules for a workflow that publishes results."""
    found = [key for key in ("env", "defaults") if key in workflow]
    if any(value == "write" for value in (workflow.get("permissions") or {}).values()):
        found.append("workflow write permission")
    for name, job in workflow["jobs"].items():
        steps = job.get("steps", [])
        if not any(step.get("uses", "").startswith("ossf/scorecard-action@") for step in steps):
            if (job.get("permissions") or {}).get("id-token") == "write":
                found.append(f"{name}: id-token")
            continue
        found += [
            f"{name}: {key}" for key in ("env", "defaults", "container", "services") if key in job
        ]
        if not str(job.get("runs-on", "")).startswith("ubuntu-"):
            found.append(f"{name}: runs-on")
        for step in steps:
            if step.get("uses", "").split("@")[0] not in SCORECARD_ACTIONS:
                found.append(f"{name}: {step.get('uses') or step.get('run')}")
    return found


def joined(script: str) -> str:
    """Shell script with its continuations joined and its whitespace collapsed."""
    return " ".join(script.replace("\\\n", " ").split())


@pytest.fixture
def release() -> dict:
    """The release workflow."""
    return load("release.yml")


@pytest.fixture
def jobs(release: dict) -> dict:
    """The jobs of the release workflow."""
    return release["jobs"]


@pytest.fixture
def sign(jobs: dict) -> list[dict]:
    """The steps of the release workflow's sign job."""
    return jobs["sign"]["steps"]


@pytest.fixture
def run_step(tmp_path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Function that runs a workflow step with a fake `gh`."""

    def run(step: dict, gh: str, **env: str) -> subprocess.CompletedProcess[str]:
        commands = tmp_path / "bin"
        commands.mkdir(exist_ok=True)
        (commands / "gh").write_text(f"#!/bin/bash\n{gh}\n")
        (commands / "gh").chmod(0o755)
        paths = {"PATH": f"{commands}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)}
        return subprocess.run(
            ["bash", "-c", step["run"]],
            cwd=tmp_path,
            env=paths | {"GITHUB_REPOSITORY": "example/repo"} | env,
            capture_output=True,
            text=True,
            check=False,
        )

    return run


def named(steps: list[dict], name: str) -> dict:
    """The one step with a name."""
    [found] = [step for step in steps if step.get("name") == name]
    return found


def test_every_publishing_job_runs_only_on_a_release(release, jobs):
    publishers = {name for name, job in jobs.items() if publishes(job)}

    assert publishers == {"publish", "pypi", "image", "charts", "sign", "attach"}
    assert ungated_publishers(release) == []


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("image", {"if": "true", "needs": []}),
        ("sign", {"if": "always()"}),
        ("charts", {"if": f"always() && {RELEASE_GATE}"}),
    ],
    ids=["no-gate", "status-function", "gate-and-status-function"],
)
def test_the_gate_check_catches_an_ungated_publisher(release, name, change):
    workflow = copy.deepcopy(release)
    workflow["jobs"][name].update(change)

    assert name in ungated_publishers(workflow)


def test_each_job_that_writes_the_manifest_installs_the_package_first(jobs):
    # The manifest's engine images come from the backends the installed package registers.
    writers = []
    for name, job in jobs.items():
        steps = job["steps"]
        wrote = [
            index
            for index, step in enumerate(steps)
            if "release_artifacts.py manifest" in step.get("run", "")
        ]
        if not wrote:
            continue
        writers.append(name)
        before = steps[: wrote[0]]
        python = [
            index
            for index, step in enumerate(before)
            if step.get("uses", "").startswith("actions/setup-python@")
        ]
        installed = [
            index
            for index, step in enumerate(before)
            if step.get("run", "").strip() == f"{INSTALL_PINNED} --project ."
        ]
        assert python, name
        assert installed, name
        assert python[0] < installed[0], name
        assert "env" not in before[installed[0]], name
    assert writers == ["charts", "manifest"]


def test_the_release_workflow_grants_only_read_by_default(release):
    assert release["permissions"] == {"contents": "read"}


def test_only_the_sign_job_and_pypi_request_an_oidc_token(jobs):
    requesting = {
        name
        for name, job in jobs.items()
        if (job.get("permissions") or {}).get("id-token") == "write"
    }

    assert requesting == {"sign", "pypi"}
    assert jobs["pypi"]["permissions"] == {"id-token": "write"}
    attesting = {
        name for name, job in jobs.items() if ATTESTING.search(yaml.safe_dump(job.get("steps", [])))
    }
    assert attesting == {"sign"}


def test_each_release_job_names_only_the_permissions_its_steps_use(jobs):
    # publish labels the release PR with `gh pr edit`, a GraphQL mutation, and release-please
    # labels its PR: both keep issues and pull-requests write.
    expected = {
        "inspect": {"contents": "read", "pull-requests": "read"},
        "build": {"contents": "read"},
        "smoke": {},
        "publish": {"contents": "write", "pull-requests": "write", "issues": "write"},
        "pypi": {"id-token": "write"},
        "image": {"contents": "read", "packages": "write"},
        "charts": {"contents": "read", "packages": "write"},
        "manifest": {"contents": "read", "packages": "read"},
        "sign": {
            "contents": "read",
            "packages": "write",
            "id-token": "write",
            "attestations": "write",
        },
        "attach": {"contents": "write"},
        "release-pr": {"contents": "write", "pull-requests": "write", "issues": "write"},
        "release-pr-ci": {"actions": "write", "pull-requests": "read"},
    }

    assert set(jobs) == set(expected)
    for name, job in jobs.items():
        assert "permissions" in job, name
        assert job["permissions"] == expected[name], name


def test_only_the_release_pr_ci_job_can_start_workflows(jobs):
    dispatching = {
        name for name, job in jobs.items() if "gh workflow run" in yaml.safe_dump(job["steps"])
    }
    job = jobs["release-pr-ci"]

    assert dispatching == {"release-pr-ci"}
    assert job["needs"] == "release-pr"
    # A plain condition implies success(), which the jobs skipped upstream of release-pr fail.
    assert job["if"] == (
        "always() && needs.release-pr.result == 'success' && "
        "needs.release-pr.outputs.published == 'true'"
    )
    assert "uses" not in yaml.safe_dump(job["steps"])
    assert jobs["release-pr"]["outputs"]["published"] == (
        "${{ steps.first_release.outputs.published }}"
    )


def test_the_release_pr_job_adds_missing_release_notes_after_release_please(jobs):
    steps = jobs["release-pr"]["steps"]
    [proposer] = [i for i, step in enumerate(steps) if "release-please" in step.get("uses", "")]
    [install] = [
        i for i, step in enumerate(steps) if "install_pinned.py towncrier" in step.get("run", "")
    ]
    [notes] = [i for i, step in enumerate(steps) if "release.py sync-pr" in step.get("run", "")]
    script = steps[notes]["run"]

    assert notes > install > proposer
    assert steps[notes]["if"] == steps[proposer]["if"]
    assert steps[notes]["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert 'release.py sync-pr --branch "$branch" --pr "$number"' in script
    assert "git push" not in script


HELD_RELEASE = """
case "$1 $2" in
  "release view") echo a.whl ;;
  "release download") echo published > dist/a.whl ;;
  "attestation verify")
    [[ "$*" == *"--source-ref refs/heads/main"*/.github/workflows/release.yml ]] || exit 2
    exit "$VERIFIED" ;;
esac
"""


@pytest.mark.parametrize(
    ("gh", "verified", "code", "wheel"),
    [
        (HELD_RELEASE, "0", 0, "published\n"),
        (HELD_RELEASE, "1", 1, "published\n"),
        ("echo 'release not found' >&2; exit 1", "0", 0, "built\n"),
        ("echo 'HTTP 502' >&2; exit 1", "0", 1, "built\n"),
    ],
    ids=["held", "unverified", "first-run", "api-error"],
)
def test_a_retry_uses_the_distributions_of_the_release(
    jobs, tmp_path, run_step, gh, verified, code, wheel
):
    step = named(jobs["build"]["steps"], "Reuse existing distributions from the GitHub release")
    (tmp_path / "dist").mkdir()
    for name in ("a.whl", "a.tar.gz"):
        (tmp_path / "dist" / name).write_text("built\n")

    result = run_step(step, gh, VERSION="1.0.0", VERIFIED=verified)

    assert result.returncode == code
    assert (tmp_path / "dist/a.whl").read_text() == wheel
    assert (tmp_path / "dist/a.tar.gz").read_text() == "built\n"


def test_a_retry_refreshes_the_release_pr(jobs):
    assert "release_sha" not in jobs["release-pr"]["if"]


def test_a_push_to_main_keeps_the_queued_run_of_a_release(release, jobs):
    assert release["concurrency"] == {
        "group": "narwhal-release-${{ inputs.release_sha || github.sha }}",
        "cancel-in-progress": False,
    }
    assert jobs["release-pr"]["concurrency"] == {
        "group": "narwhal-release-pr",
        "cancel-in-progress": False,
    }


def test_no_release_checkout_keeps_the_token(jobs):
    for name, job in jobs.items():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"].get("persist-credentials") is False, name


def test_only_the_image_charts_and_sign_jobs_write_packages(jobs):
    writers = {
        name
        for name, job in jobs.items()
        if (job.get("permissions") or {}).get("packages") == "write"
    }

    assert writers == {"image", "charts", "sign"}


def test_the_sign_job_attests_the_distributions_pypi_publishes(jobs):
    def downloads(job: dict) -> list[dict]:
        return [
            step["with"]
            for step in job["steps"]
            if step.get("uses", "").startswith("actions/download-artifact@")
            and step["with"]["name"] == "release-distributions"
        ]

    assert downloads(jobs["sign"]) == [{"name": "release-distributions", "path": "dist"}]
    assert downloads(jobs["pypi"]) == [{"name": "release-distributions", "path": "dist"}]
    assert "packages-dir" not in jobs["pypi"]["steps"][-1].get("with", {})


def test_the_sbom_lists_an_environment_that_holds_only_the_wheel(sign):
    step = named(sign, "Write the distributions' SBOM")
    script = joined(step["run"])
    python = [
        index
        for index, found in enumerate(sign)
        if found.get("uses", "").startswith("actions/setup-python@")
    ]

    assert (
        'python -m venv "$RUNNER_TEMP/installed" '
        f'{INSTALL_PINNED} --python "$RUNNER_TEMP/installed/bin/python" dist/*.whl '
        '"$RUNNER_TEMP/installed/bin/python" -m pip uninstall --yes pip '
        'syft scan "dir:$RUNNER_TEMP/installed"'
    ) in script
    assert (
        'syft scan "dir:$RUNNER_TEMP/installed" --quiet '
        '--source-name narwhal-inference --source-version "$VERSION" '
        '--output "spdx-json@2.3=$RUNNER_TEMP/distributions-sbom.spdx.json"'
    ) in script
    assert len(python) == 1
    assert python[0] < sign.index(step)


def test_provenance_and_the_sbom_name_every_distribution(sign):
    provenance = named(sign, "Attest the distributions' build provenance")
    sbom = named(sign, "Attest the distributions' SBOM")

    for step in (provenance, sbom):
        assert step["uses"].startswith("actions/attest@"), step
        assert step["with"]["subject-path"] == "dist/*"
    assert set(provenance["with"]) == {"subject-path"}
    assert sbom["with"]["sbom-path"] == "${{ runner.temp }}/distributions-sbom.spdx.json"
    assert sign.index(named(sign, "Write the distributions' SBOM")) < sign.index(sbom)


def test_the_distribution_sbom_type_is_the_one_syft_writes(jobs, sign):
    # actions/attest names an SPDX SBOM's predicate after the document's spdxVersion.
    assert jobs["sign"]["env"]["DISTRIBUTION_SBOM_TYPE"] == "https://spdx.dev/Document/v2.3"
    assert "spdx-json@2.3=" in named(sign, "Write the distributions' SBOM")["run"]


def test_the_sign_job_verifies_both_attestations_of_each_distribution(sign):
    verify = named(sign, "Verify each signature as the deployment page does")
    script = joined(verify["run"])
    command = (
        'gh attestation verify "$file" --repo "$GITHUB_REPOSITORY" '
        '--cert-identity-regex "$CERTIFICATE_IDENTITY_REGEXP"'
    )

    assert verify["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert "for file in dist/*; do" in script
    assert f"{command} > /dev/null" in script
    assert f'{command} --predicate-type "$DISTRIBUTION_SBOM_TYPE" > /dev/null' in script
    for name in ("Attest the distributions' build provenance", "Attest the distributions' SBOM"):
        assert sign.index(named(sign, name)) < sign.index(verify), name


def test_sign_job_writes_and_checks_provenance(sign):
    provenance = named(sign, "Attest the distributions' build provenance")
    written = named(sign, "Write the distributions' provenance file")
    verify = named(sign, "Verify each signature as the deployment page does")
    [upload] = [
        step
        for step in sign
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and step["with"]["name"] == "release-provenance"
    ]
    path = f"$RUNNER_TEMP/provenance/{PROVENANCE}"

    assert written["env"] == {"BUNDLE": "${{ steps.provenance.outputs.bundle-path }}"}
    assert f'cp "$BUNDLE" "{path}"' in written["run"]
    assert (
        'gh attestation verify "$file" --repo "$GITHUB_REPOSITORY" '
        f'--cert-identity-regex "$CERTIFICATE_IDENTITY_REGEXP" --bundle "{path}" > /dev/null'
    ) in joined(verify["run"])
    assert upload["with"]["path"] == "${{ runner.temp }}/provenance/" + PROVENANCE
    assert upload["with"]["if-no-files-found"] == "error"
    assert sign.index(provenance) < sign.index(written) < sign.index(verify) < sign.index(upload)
    assert provenance["id"] == "provenance"


def test_attach_job_uploads_remaining_assets(jobs):
    downloads = [
        step["with"]
        for step in jobs["attach"]["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    attached = re.search(r"for file in (.*?); do", script(jobs["attach"]))

    assert {"name": "release-provenance", "path": "manifest"} in downloads
    assert attached is not None
    assert set(attached[1].split()) == release_tool.ATTACHED_ASSETS


ATTACH_GH = """
case "$1 $2" in
  "release view") printf '%s\\n' $HELD ;;
  "release download") mkdir -p attached
    # A retry signs again, so only the manifest matches the attached file.
    if [ "$7" = narwhal-release-manifest.json ]; then cp "manifest/$7" attached/
    else echo old > "attached/$7"; fi ;;
  "release upload") shift 5; echo "$@" >> uploaded ;;
esac
"""


@pytest.mark.parametrize(
    ("held", "uploaded"),
    [
        (
            "",
            "manifest/narwhal-release-manifest.json "
            "manifest/narwhal-release-manifest.json.sigstore.json "
            f"manifest/{PROVENANCE}\n",
        ),
        (
            "narwhal-release-manifest.json narwhal-release-manifest.json.sigstore.json",
            f"manifest/{PROVENANCE}\n",
        ),
        (
            "narwhal-release-manifest.json narwhal-release-manifest.json.sigstore.json "
            + PROVENANCE,
            None,
        ),
    ],
    ids=["first-run", "before-provenance", "retry"],
)
def test_retry_keeps_attached_provenance(jobs, tmp_path, run_step, held, uploaded):
    step = named(
        jobs["attach"]["steps"],
        "Attach the manifest, its bundle and the provenance file to the release",
    )
    (tmp_path / "manifest").mkdir()
    for name in release_tool.ATTACHED_ASSETS:
        (tmp_path / "manifest" / name).write_text(name)

    result = run_step(step, ATTACH_GH, VERSION="1.0.0", HELD=held)

    assert result.returncode == 0, result.stderr
    if uploaded is None:
        assert not (tmp_path / "uploaded").exists()
    else:
        assert (tmp_path / "uploaded").read_text() == uploaded


def test_a_retry_attests_no_distribution_that_differs_from_a_published_one(sign):
    checked = [
        index
        for index, step in enumerate(sign)
        if "release.py check-distributions --dist dist" in step.get("run", "")
    ]
    attesting = [index for index, step in enumerate(sign) if ATTESTING.search(yaml.safe_dump(step))]

    assert len(checked) == 1
    assert attesting
    assert checked[0] < min(attesting)
    assert sign[checked[0]]["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_the_release_page_checks_the_attestations_the_sign_job_writes(jobs):
    page = RELEASE_PAGE.read_text()
    found = re.search(r"(?ms)^### Verify the wheel and the source archive\n(.*?)(?=^#{1,3} )", page)
    assert found is not None
    commands = re.findall(r"(?m)^gh attestation verify (?:[^\n]*\\\n)*[^\n]*$", found[1])
    checked = [shlex.split(command.replace("\\\n", " ")) for command in commands]
    env = jobs["sign"]["env"]

    def option(arguments: list[str], name: str) -> str:
        return arguments[arguments.index(name) + 1]

    assert len(checked) == 2, commands
    for command in checked:
        assert command[3] == "narwhal_inference-<version>-py3-none-any.whl"
        assert option(command, "--repo") == "narwhal-inference/Narwhal"
        assert option(command, "--cert-identity-regex") == env["CERTIFICATE_IDENTITY_REGEXP"]
    assert "--predicate-type" not in checked[0]
    assert option(checked[1], "--predicate-type") == env["DISTRIBUTION_SBOM_TYPE"]


def test_release_page_checks_release_provenance(jobs):
    page = RELEASE_PAGE.read_text()
    found = re.search(
        r"(?ms)^### Verify the distributions against the provenance file\n(.*?)(?=^#{1,3} )", page
    )
    assert found is not None
    [command] = re.findall(r"(?m)^gh attestation verify (?:[^\n]*\\\n)*[^\n]*$", found[1])
    checked = shlex.split(command.replace("\\\n", " "))

    assert checked[3] == "narwhal_inference-<version>-py3-none-any.whl"
    assert checked[checked.index("--repo") + 1] == "narwhal-inference/Narwhal"
    assert (
        checked[checked.index("--cert-identity-regex") + 1]
        == (jobs["sign"]["env"]["CERTIFICATE_IDENTITY_REGEXP"])
    )
    assert checked[checked.index("--bundle") + 1] == PROVENANCE
    assert f"--pattern {PROVENANCE}" in found[1]


def workflow_uses() -> list[tuple[str, str]]:
    """Each workflow file name with the `uses` value of each of its steps."""
    return [
        (path.name, step["uses"])
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for job in yaml.safe_load(path.read_text())["jobs"].values()
        for step in job.get("steps", [])
        if "uses" in step
    ]


def test_every_action_is_pinned_by_commit_with_its_version():
    uses = workflow_uses()

    assert {name for name, _ in uses} >= {"ci.yml", "release.yml", "scorecard.yml"}
    for name, action in uses:
        assert PINNED.match(action), f"{name}: {action}"
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text().splitlines():
            if re.match(r"^\s*(?:- )?uses: ", line):
                assert re.search(r"@[0-9a-f]{40} # v\d", line), f"{path.name}: {line}"


def test_each_action_pins_one_release_at_least_the_one_last_checked():
    found: dict[str, set[tuple[str, str]]] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text().splitlines():
            pin = re.match(r"^\s*(?:- )?uses: ([^@\s]+)@([0-9a-f]{40}) # v(\S+)$", line)
            if pin:
                action = "/".join(pin[1].split("/")[:2])
                found.setdefault(action, set()).add((pin[2], pin[3]))

    assert set(found) == set(CHECKED_ACTIONS)
    for action, pins in found.items():
        assert len(pins) == 1, f"{action} is pinned at {sorted(pins)}"
        [(_, version)] = pins
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), action
        assert tuple(int(part) for part in version.split(".")) >= CHECKED_ACTIONS[action], action


@pytest.mark.parametrize(
    "action", ["actions/checkout@v7", "actions/checkout@main", "actions/checkout@3d3c42e"]
)
def test_the_pin_check_refuses_a_tag_or_branch(action):
    assert PINNED.match(action) is None


@pytest.fixture
def scorecard() -> dict:
    """The Scorecard workflow."""
    return load("scorecard.yml")


def test_scorecard_runs_on_main_and_publishes_its_results(scorecard):
    on = triggers(scorecard)
    steps = scorecard["jobs"]["analysis"]["steps"]
    [action] = [step for step in steps if step["uses"].startswith("ossf/scorecard-action@")]
    uploads = [step["with"] for step in steps if "upload-sarif@" in step["uses"]]

    assert set(on) == {"branch_protection_rule", "push", "schedule"}
    assert on["push"] == {"branches": ["main"]}
    # A schedule event's payload has no repository object.
    assert "github.event.repository" not in scorecard["jobs"]["analysis"]["if"]
    assert action["with"]["publish_results"] is True
    assert uploads == [{"sarif_file": action["with"]["results_file"]}]


def test_the_scorecard_workflow_meets_the_rules_for_published_results(scorecard):
    job = scorecard["jobs"]["analysis"]

    assert scorecard_violations(scorecard) == []
    assert scorecard["permissions"] == {}
    assert job["permissions"] == {"security-events": "write", "id-token": "write"}
    for step in job["steps"]:
        if step["uses"].startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False


BREACHES: dict[str, Callable[[dict], None]] = {
    "env": lambda workflow: workflow.update(env={"A": "1"}),
    "workflow write permission": lambda workflow: workflow.update(
        permissions={"contents": "write"}
    ),
    "analysis: container": lambda workflow: workflow["jobs"]["analysis"].update(container="alpine"),
    "analysis: runs-on": lambda workflow: workflow["jobs"]["analysis"].update(
        {"runs-on": "self-hosted"}
    ),
    "analysis: echo": lambda workflow: workflow["jobs"]["analysis"]["steps"].append(
        {"run": "echo"}
    ),
    "other: id-token": lambda workflow: workflow["jobs"].update(
        other={"permissions": {"id-token": "write"}, "steps": []}
    ),
}


@pytest.mark.parametrize("breach", list(BREACHES))
def test_the_scorecard_rule_check_catches_each_breach(scorecard, breach):
    BREACHES[breach](scorecard)

    assert scorecard_violations(scorecard) == [breach]


def test_the_readme_shows_the_published_score():
    repository = "github.com/narwhal-inference/Narwhal"

    assert (
        f'<a href="https://scorecard.dev/viewer/?uri={repository}">'
        f'<img src="https://api.scorecard.dev/projects/{repository}/badge"'
    ) in (ROOT / "README.md").read_text()


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda path: path.name)
def test_no_workflow_installs_against_the_constraints_with_pip(path):
    text = path.read_text()

    assert "-c constraints-dev.txt" not in text
    for install in re.findall(r"(?:pip|pip3) install\b[^\n]*", text):
        assert re.search(r"pip install dist/\*\.whl$", install), install


def test_every_workflow_build_uses_the_installed_build_dependencies():
    builds = [
        build
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for build in re.findall(r"python -m build\b[^\n]*", path.read_text())
    ]

    assert len(builds) == 2
    for build in builds:
        assert "--no-isolation" in build.split(), build


@pytest.mark.parametrize("name", ["ci.yml", "release.yml"])
def test_each_smoke_install_says_it_installs_unpinned(name):
    assert (
        "# Install without constraints to test the dependency resolution a user of the wheel gets."
        "\n          python -m pip install dist/*.whl\n"
    ) in (WORKFLOWS / name).read_text()


@pytest.mark.parametrize(
    ("name", "installs"),
    [
        (
            "ci.yml",
            [
                "--project . --extras dev,docs --editable",
                "--project . --extras dev --editable",
                "build twine setuptools",
                "--project . --extras dev,docs",
                "--project . --extras dev --editable",
            ],
        ),
        ("chart-e2e.yml", ["--project . --extras dev --editable"]),
        ("docs.yml", ["--project . --extras docs"]),
        ("fuzz.yml", ["--project .", "atheris"]),
        (
            "release.yml",
            [
                "--project . --extras dev,docs --editable",
                "--project .",
                "--project .",
                '--python "$RUNNER_TEMP/installed/bin/python" dist/*.whl',
                "towncrier",
            ],
        ),
    ],
)
def test_each_workflow_install_of_the_checkout_uses_the_hashed_pins(name, installs):
    found = re.findall(rf"{re.escape(INSTALL_PINNED)} ([^\n]*)", (WORKFLOWS / name).read_text())

    assert found == installs


def test_dependabot_updates_actions_and_python_pins_with_allowed_titles():
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    updates = {update["package-ecosystem"]: update for update in config["updates"]}
    allowed = re.search(r"types: \|\n((?:\s+\w+\n)+)", (WORKFLOWS / "pr-title.yml").read_text())
    assert allowed is not None

    assert set(updates) == {"github-actions", "pip"}
    for update in updates.values():
        assert update["directory"] == "/"
        assert update["commit-message"]["prefix"] in allowed[1].split()
        [group] = update["groups"].values()
        assert group["patterns"] == ["*"]
    assert updates["pip"]["ignore"] == [{"dependency-name": "pymdown-extensions"}]


def test_ci_runs_every_job_on_each_pull_request_that_is_ready_for_review():
    workflow = load("ci.yml")
    jobs = dict(workflow["jobs"])
    ready = "github.event_name != 'pull_request' || !github.event.pull_request.draft"
    report = jobs.pop("report")
    summary = jobs.pop("summary")

    assert triggers(workflow)["pull_request"] == {
        "branches": ["main", "integration"],
        "types": ["opened", "synchronize", "reopened", "ready_for_review"],
    }
    assert "gates" not in workflow["jobs"]
    assert {job["if"] for job in jobs.values()} == {ready}
    assert summary["if"] == f"always() && ({ready})"
    assert set(needs(summary)) == set(jobs)
    assert needs(report) == ["summary"]


def test_ci_gate_reports_gates_only_for_completed_ready_pull_request_runs():
    workflow = load("ci-gate.yml")
    report = workflow["jobs"]["report"]
    condition = " ".join(report["if"].split())

    assert triggers(workflow) == {"workflow_run": {"workflows": ["ci"], "types": ["completed"]}}
    assert workflow["permissions"] == {}
    assert workflow["concurrency"] == {
        "group": "ci-gate-${{ github.event.workflow_run.head_sha }}",
        "cancel-in-progress": False,
    }
    assert report["permissions"] == {"actions": "read", "statuses": "write"}
    assert "github.event.workflow_run.event == 'pull_request'" in condition
    assert "github.event.workflow_run.conclusion == 'success'" in condition
    assert "github.event.workflow_run.conclusion == 'failure'" in condition
    assert all("uses" not in step for step in report["steps"])


@pytest.mark.parametrize(
    ("conclusion", "summary", "expected"),
    [
        ("success", "success", "state=success"),
        ("failure", "failure", "state=failure"),
        ("success", "", "state=failure"),
        ("failure", "", "state=failure"),
        ("success", "skipped", None),
    ],
    ids=["passed", "failed", "missing-summary", "failed-before-summary", "skipped-summary"],
)
def test_ci_gate_posts_the_right_gates_status(tmp_path, run_step, conclusion, summary, expected):
    [step] = load("ci-gate.yml")["jobs"]["report"]["steps"]
    gh = f"""
if [ "$1" = api ] && [ "$2" != --method ]; then
  printf '%s' {summary!r}
else
  printf '%s\\n' "$@" > posted
fi
"""

    result = run_step(
        step,
        gh,
        RUN_ID="42",
        HEAD_SHA="a" * 40,
        RUN_URL="https://github.com/example/repo/actions/runs/42",
        CONCLUSION=conclusion,
    )

    assert result.returncode == 0, result.stderr
    posted = tmp_path / "posted"
    if expected is None:
        assert not posted.exists()
    else:
        args = posted.read_text().splitlines()
        assert f"repos/example/repo/statuses/{'a' * 40}" in args
        assert expected in args
        assert "context=gates" in args
        assert "target_url=https://github.com/example/repo/actions/runs/42" in args


@pytest.mark.parametrize(
    ("name", "context"),
    [("ci.yml", "context=gates"), ("pr-description.yml", "context='Check PR description'")],
)
def test_a_dispatched_check_reports_its_status_on_the_commit(name, context):
    report = load(name)["jobs"]["report"]

    assert report["if"].startswith("always() && github.event_name == 'workflow_dispatch'")
    assert report["permissions"] == {"statuses": "write"}
    assert "statuses/$GITHUB_SHA" in script(report)
    assert context in script(report)


def test_the_description_check_runs_only_the_code_of_main():
    workflow = load("pr-description.yml")
    validate = workflow["jobs"]["validate"]
    checkout, head, check = validate["steps"]

    assert set(triggers(workflow)) == {"pull_request", "workflow_dispatch"}
    assert workflow["permissions"] == {}
    assert validate["name"] == "Check PR description"
    assert validate["permissions"] == {
        "actions": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}
    assert check["run"] == 'python3 tools/maintenance/check_pull_request.py "$PR_NUMBER"'
    assert head["if"] == "github.event_name == 'workflow_dispatch'"
    assert validate["outputs"] == {"head": "${{ steps.head.outcome }}"}
    assert workflow["jobs"]["report"]["if"].endswith("needs.validate.outputs.head == 'success'")


def test_the_title_check_reports_only_on_the_head_of_the_pull_request():
    *_, report = load("pr-title.yml")["jobs"]["validate"]["steps"]

    assert report["if"] == "always() && steps.head.outcome == 'success'"


def test_only_title_job_posts_statuses():
    workflow = load("pr-title.yml")

    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert workflow["jobs"]["validate"]["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "statuses": "write",
    }


def test_codeql_runs_on_main_prs():
    found = triggers(load("codeql.yml"))

    assert found["pull_request"] == {"branches": ["main"]}
    assert set(found) == {"push", "pull_request", "schedule", "workflow_dispatch"}


def test_fuzz_workflow_nightly_uploads_failures():
    workflow = load("fuzz.yml")
    found = triggers(workflow)
    job = workflow["jobs"]["completion-body"]
    upload = job["steps"][-1]
    run = script(job)

    assert set(found) == {"schedule", "workflow_dispatch", "pull_request"}
    assert re.fullmatch(r"\d+ \d+ \* \* \*", found["schedule"][0]["cron"])
    assert found["pull_request"]["paths"] == [".github/workflows/fuzz.yml", "tools/fuzzing/**"]
    assert workflow["permissions"] == job["permissions"] == {"contents": "read"}
    assert "python tools/fuzzing/completion_body.py" in run
    assert "-max_total_time=600" in run
    assert job["timeout-minutes"] > 10
    assert '-artifact_prefix="$RUNNER_TEMP/failures/"' in run
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["if"] == "failure()"
    assert upload["with"]["path"] == "${{ runner.temp }}/failures/"


@pytest.mark.parametrize("name", ["pr-description.yml", "pr-title.yml"])
@pytest.mark.parametrize(("head", "code"), [("a" * 40, 0), ("b" * 40, 1)], ids=["head", "other"])
def test_a_dispatched_check_requires_the_head_of_the_pull_request(run_step, name, head, code):
    steps = load(name)["jobs"]["validate"]["steps"]
    [step] = [step for step in steps if step.get("id") == "head"]

    result = run_step(step, f"echo {head}", GITHUB_SHA="a" * 40, PR_NUMBER="7")

    assert result.returncode == code


def test_a_retargeted_pull_request_starts_ci():
    workflow = load("retarget.yml")
    job = workflow["jobs"]["ci"]

    assert triggers(workflow) == {
        "pull_request": {"branches": ["main", "integration"], "types": ["edited"]}
    }
    assert "github.event.changes.base && !github.event.pull_request.draft" in job["if"]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in job["if"]
    assert job["steps"][0]["env"]["BRANCH"] == "${{ github.head_ref }}"
    assert workflow["permissions"] == {}
    assert job["permissions"] == {"actions": "write"}
    assert script(job) == 'gh workflow run ci.yml --repo "$GITHUB_REPOSITORY" --ref "$BRANCH"'


def test_the_pre_commit_hook_runs_the_ruff_of_the_project():
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hooks = {hook["id"]: hook for repo in config["repos"] for hook in repo["hooks"]}

    assert {repo["repo"] for repo in config["repos"]} == {"local"}
    for command in ("check --fix", "format"):
        entry = hooks[f"ruff-{command.split()[0]}"]["entry"]
        assert f'"${{VENV_PYTHON:-.venv/bin/python}}" -m ruff {command} ' in entry


def test_the_live_label_workflow_runs_only_the_code_of_main():
    workflow = load("live-labels.yml")
    job = workflow["jobs"]["label"]
    checkout, label = job["steps"]

    assert set(triggers(workflow)) == {"workflow_run", "schedule", "workflow_dispatch"}
    assert triggers(workflow)["workflow_run"]["workflows"] == [load("pr-description.yml")["name"]]
    assert workflow["permissions"] == {}
    assert job["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}
    assert label["run"] == "python3 tools/maintenance/live_tests.py"


@pytest.mark.parametrize(
    ("labels", "change"),
    [
        ("", "--add-label triage"),
        ("bug", "--add-label triage"),
        ("test: deploy and split requests\ntriage", "--add-label triage"),
        ("test: CPU only\nall engines\nllama.cpp", "--add-label triage"),
        ("bug\ntest: deploy and split requests\ntriage", "--remove-label triage"),
        ("bug\ntest: deploy and split requests", ""),
        ("documentation", ""),
    ],
    ids=[
        "no-labels",
        "no-test-label",
        "no-type-label",
        "engine-labels",
        "complete",
        "unchanged",
        "documentation",
    ],
)
def test_an_issue_keeps_triage_until_it_has_a_type_and_a_test_label(tmp_path, labels, change):
    checkout, label, step = load("issue-labels.yml")["jobs"]["label"]["steps"]
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nif [ "$1" = api ]; then printf "%s" "$LABELS"; else echo "$@"; fi\n')
    gh.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "LABELS": labels,
        "GH_REPO": "example/repo",
        "ISSUE_NUMBER": "7",
    }

    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == (f"issue edit 7 {change}" if change else "")
    assert checkout["if"] == label["if"] == "github.event.action == 'opened'"
    assert label["run"] == 'python3 tools/maintenance/live_tests.py --issue "$ISSUE_NUMBER"'


@pytest.mark.parametrize("name", ["ci.yml", "pr-title.yml", "pr-description.yml", "codeql.yml"])
def test_each_bot_pull_request_gets_every_required_check(name, jobs):
    digests = load("digests.yml")["jobs"]["refresh"]

    assert f"gh workflow run {name} " in script(digests)
    assert f"gh workflow run {name} " in script(jobs["release-pr-ci"])


def test_the_digest_workflow_refreshes_weekly_and_dispatches_ci():
    workflow = load("digests.yml")
    job = workflow["jobs"]["refresh"]
    script = "\n".join(step.get("run", "") for step in job["steps"])

    assert set(triggers(workflow)) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert job["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "actions": "write",
    }
    assert job["steps"][0]["with"]["ref"] == "main"
    assert (
        'python tools/maintenance/refresh_digests.py --summary "$RUNNER_TEMP/summary.md"' in script
    )
    assert 'gh workflow run ci.yml --repo "$GITHUB_REPOSITORY" --ref "$BRANCH"' in script
    assert 'gh workflow run pr-title.yml --repo "$GITHUB_REPOSITORY" --ref "$BRANCH"' in script
    assert '-f pr_number="$number"' in script
    assert (
        "if ! git diff --quiet HEAD^ -- tools/maintenance/chart_e2e.py; then\n"
        '  gh workflow run chart-e2e.yml --repo "$GITHUB_REPOSITORY" --ref "$BRANCH"\n'
    ) in script
    assert "--base main" in script
    assert job["env"]["TITLE"].startswith("build(deps): ")


def test_the_kind_check_runs_nightly_and_on_a_change_to_itself():
    workflow = load("chart-e2e.yml")
    found = triggers(workflow)

    assert set(found) == {"schedule", "workflow_dispatch", "pull_request"}
    assert re.fullmatch(r"\d+ \d+ \* \* \*", found["schedule"][0]["cron"])
    assert found["pull_request"]["paths"] == [
        ".github/workflows/chart-e2e.yml",
        "tools/maintenance/chart_e2e.py",
    ]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["kind"]["steps"][-1]["run"] == "make chart-e2e VENV_PYTHON=python"


def upstream(jobs: dict, name: str) -> set[str]:
    """Every job that a job waits for, directly or through another job."""
    found: set[str] = set()
    for need in needs(jobs[name]):
        found |= {need} | upstream(jobs, need)
    return found


def script(job: dict) -> str:
    """The joined shell of every step of a job."""
    return joined("\n".join(step.get("run", "") for step in job["steps"]))


def test_the_release_workflow_runs_on_main_and_retries_only(release, jobs):
    inspect = str(jobs["inspect"]["if"])

    assert set(triggers(release)) == {"push", "workflow_dispatch"}
    assert triggers(release)["push"] == {"branches": ["main"]}
    assert "github.ref == 'refs/heads/main'" in inspect
    assert "github.repository == 'narwhal-inference/Narwhal'" in inspect
    assert "!github.event.repository.private" in inspect


@pytest.mark.parametrize(
    ("name", "waits_for"),
    [
        ("image", {"inspect", "build", "smoke"}),
        ("manifest", {"inspect", "image", "charts"}),
        ("sign", {"inspect", "image", "charts", "manifest"}),
        ("attach", {"inspect", "publish", "manifest", "sign"}),
    ],
)
def test_each_artifact_job_names_the_release_gate_and_its_inputs(jobs, name, waits_for):
    assert jobs[name]["if"] == RELEASE_GATE
    assert set(needs(jobs[name])) == waits_for


def test_pypi_and_the_github_release_wait_for_the_signed_images_and_manifest(jobs):
    artifacts = {"image", "charts", "manifest", "sign"}

    assert all(artifacts <= upstream(jobs, name) for name in ("publish", "pypi", "attach"))
    assert not any(upstream(jobs, name) & {"publish", "pypi", "attach"} for name in artifacts)


@pytest.mark.parametrize("name", ["image", "charts", "manifest", "sign"])
def test_each_artifact_job_checks_out_the_release_commit(jobs, name):
    checkout = jobs[name]["steps"][0]

    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "${{ needs.inspect.outputs.sha }}"


def test_the_charts_and_the_manifest_take_the_digests_the_image_job_pushed(jobs):
    for name in ("charts", "manifest"):
        env = jobs[name]["env"]
        assert env["DIGEST"] == "${{ needs.image.outputs.digest }}"
        assert env["HOST_DIGEST"] == "${{ needs.image.outputs.host-digest }}"
        assert env["VERSION"] == "${{ needs.inspect.outputs.version }}"


def test_a_retry_moves_no_tag_and_replaces_no_asset(jobs):
    image, charts, attached = script(jobs["image"]), script(jobs["charts"]), script(jobs["attach"])
    held, built = image.split(" else ", 1)
    kept, pushed = charts.split("Kept ${CHARTS#oci://}", 1)

    assert 'published "$image:$VERSION" --revision "$SHA")' in image
    assert "docker push" not in held
    assert 'docker push "$image:$VERSION"' in built
    assert image.count("docker push") == 1
    assert "push-chart" not in kept
    assert "push-chart" in pushed.split(" else ", 1)[1]
    assert 'cmp -s "attached/$file" "manifest/$file"' in attached
    assert "--clobber" not in attached


def test_the_sign_job_checks_each_pushed_artifact_before_it_signs(jobs, sign):
    [checked] = [
        index
        for index, step in enumerate(sign)
        if "release_artifacts.py check-pushed" in step.get("run", "")
    ]
    check = joined(sign[checked]["run"])

    assert not any(publishes({"steps": [step]}) for step in sign[:checked])
    assert any(publishes({"steps": [step]}) for step in sign[checked:])
    assert '--image "narwhal=$IMAGE@$DIGEST"' in check
    assert '--image "narwhal-host=$HOST_IMAGE@$HOST_DIGEST"' in check
    assert '--chart "narwhal=$CHARTS/narwhal@$NARWHAL_CHART_DIGEST"' in check
    assert jobs["sign"]["env"]["DIGEST"] == "${{ needs.image.outputs.digest }}"
    assert jobs["sign"]["env"]["NARWHAL_CHART_DIGEST"] == "${{ needs.charts.outputs.narwhal }}"


def test_ci_builds_every_image_target_the_release_pushes_and_pushes_none(jobs):
    ci = load("ci.yml")["jobs"]
    build = script(ci["image"])
    loop = "for target in narwhal host; do"

    assert loop in script(jobs["image"])
    assert loop in build
    assert 'docker build --target "$target"' in build
    assert not re.search(r"docker (?:push|login)", build)
    assert "image" in needs(ci["summary"])


@pytest.fixture
def identity(jobs: dict) -> str:
    """The certificate identity that a keyless signature of the release workflow carries."""
    inspect = str(jobs["inspect"]["if"])
    repository = re.search(r"github\.repository == '([^']+)'", inspect)
    ref = re.search(r"github\.ref == '([^']+)'", inspect)
    assert repository is not None
    assert ref is not None
    return f"https://github.com/{repository[1]}/.github/workflows/release.yml@{ref[1]}"


def test_narwhal_deploy_checks_the_manifest_with_the_identity_the_sign_job_checks(jobs, identity):
    env = jobs["sign"]["env"]

    assert env["CERTIFICATE_IDENTITY_REGEXP"] == release_manifest.CERTIFICATE_IDENTITY_REGEXP
    assert env["CERTIFICATE_OIDC_ISSUER"] == release_manifest.CERTIFICATE_OIDC_ISSUER
    assert re.fullmatch(release_manifest.CERTIFICATE_IDENTITY_REGEXP, identity)
    assert f'--bundle "$RUNNER_TEMP/manifest/{release_manifest.BUNDLE_NAME}"' in script(
        jobs["sign"]
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda identity: identity.replace("release.yml", "ci.yml"),
        lambda identity: identity.replace("refs/heads/main", "refs/heads/feature"),
        lambda identity: identity.replace("refs/heads/main", "refs/tags/v1.0.0"),
        lambda identity: identity.replace("narwhal-inference", "someone"),
        lambda identity: identity.replace("release.yml", "releasexyml"),
        lambda identity: f"https://example.com/{identity}",
        lambda identity: f"{identity}-extra",
    ],
    ids=["workflow", "branch", "tag", "repository", "dot", "prefix", "suffix"],
)
def test_the_release_identity_refuses_another_signer(identity, change):
    assert not re.search(release_manifest.CERTIFICATE_IDENTITY_REGEXP, change(identity))


def test_the_release_identity_accepts_releases_signed_before_the_repository_moved(identity):
    previous = identity.replace("narwhal-inference/Narwhal", "athrael-soju/Narwhal")

    assert re.fullmatch(release_manifest.CERTIFICATE_IDENTITY_REGEXP, previous)


def test_ci_runs_the_local_end_to_end_check_only_for_a_change_that_reaches_it():
    ci = load("ci.yml")["jobs"]
    steps = ci["local-e2e"]["steps"]
    changes = next(step for step in steps if step.get("id") == "changes")
    gated = [step for step in steps if "run" in step and step.get("id") != "changes"]

    assert 'changed=$(git diff --name-only --no-renames "$BASE"...HEAD)\n' in changes["run"]
    assert "src/narwhal/(gateway|backends/(sglang|trtllm))/" in changes["run"]
    assert "|| true" not in changes["run"].split("reached=")[0]
    assert [step["run"] for step in gated][-1] == "make local-e2e VENV_PYTHON=python"
    assert {step["if"] for step in gated} == {"steps.changes.outputs.run == 'true'"}
    assert "local-e2e" in needs(ci["summary"])
    assert 'test "$LOCAL_E2E_RESULT" = success' in script(ci["summary"])
