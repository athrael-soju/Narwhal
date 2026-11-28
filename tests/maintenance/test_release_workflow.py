"""The release workflow publishes only on a release, signs only in one job, pins every action,
and signs as the identity the Kubernetes deployment page verifies."""

import copy
import re
import shlex
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"
KUBERNETES = ROOT / "docs" / "deploy" / "Kubernetes.md"
# The getting-started pages, one per Kubernetes layout, each installing the released charts.
LAYOUTS = sorted((ROOT / "docs" / "deploy" / "getting-started").glob("Kubernetes-*.md"))
RELEASE_GATE = "needs.inspect.outputs.release == 'true'"
# A step that writes to a registry, a package index or a release, or that signs.
PUBLISHING_RUN = re.compile(
    r"\bdocker push\b|\bhelm push\b|push-chart|\bcosign (?:sign|attest)\b|release\.py publish"
)
PUBLISHING_ACTIONS = ("pypa/gh-action-pypi-publish@", "actions/attest-build-provenance@")
STATUS_FUNCTIONS = re.compile(r"\b(?:always|failure|cancelled)\(\)")
PINNED = re.compile(r"^[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-f]{40}$")


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def triggers(workflow: dict) -> dict:
    # YAML 1.1 reads the bare key `on` as true.
    found = workflow.get("on", workflow.get(True))
    return found if isinstance(found, dict) else dict.fromkeys([found])


def needs(job: dict) -> list[str]:
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else list(value)


def publishes(job: dict) -> bool:
    return any(
        PUBLISHING_RUN.search(step.get("run", ""))
        or step.get("uses", "").startswith(PUBLISHING_ACTIONS)
        for step in job.get("steps", [])
    )


def gated(jobs: dict, name: str) -> bool:
    """Whether job `name` runs only after inspect found a release commit.

    A job is skipped when a job it needs was skipped, unless its condition calls a status
    function, so the gate holds either in the job's own condition or through every path of its
    needs."""
    job = jobs[name]
    condition = str(job.get("if", ""))
    if RELEASE_GATE in condition and "inspect" in needs(job):
        return not STATUS_FUNCTIONS.search(condition)
    if STATUS_FUNCTIONS.search(condition):
        return False
    return any(gated(jobs, need) for need in needs(job))


def ungated_publishers(workflow: dict) -> list[str]:
    jobs = workflow["jobs"]
    return sorted(name for name, job in jobs.items() if publishes(job) and not gated(jobs, name))


def id_token_jobs(workflow: dict) -> set[str]:
    return {
        name
        for name, job in workflow["jobs"].items()
        if (job.get("permissions") or {}).get("id-token") == "write"
    }


def documented_cosign_verify() -> list[str]:
    """The `cosign verify` command of the Kubernetes page, as arguments."""
    text = KUBERNETES.read_text()
    commands = re.findall(r"(?m)^cosign verify (?:[^\n]*\\\n)*[^\n]*$", text)
    if len(commands) != 1:
        raise AssertionError(f"expected one cosign verify command, found {len(commands)}")
    return shlex.split(commands[0].replace("\\\n", " "))


def section(text: str, heading: str, level: int = 3) -> str:
    """The body of the `heading` section at `level`, up to the next heading of any level."""
    found = re.search(rf"(?ms)^{'#' * level} {re.escape(heading)}\n(.*?)(?=^#{{1,3}} )", text)
    if found is None:
        raise AssertionError(f"no section {heading!r}")
    return found[1]


def option(arguments: list[str], name: str) -> str:
    return arguments[arguments.index(name) + 1]


class ReleaseTriggerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = load(RELEASE)
        self.jobs = self.workflow["jobs"]

    def test_the_workflow_runs_on_main_and_retries_only(self) -> None:
        self.assertEqual(set(triggers(self.workflow)), {"push", "workflow_dispatch"})
        self.assertEqual(triggers(self.workflow)["push"], {"branches": ["main"]})
        inspect = str(self.jobs["inspect"]["if"])
        self.assertIn("github.ref == 'refs/heads/main'", inspect)
        self.assertIn("github.repository == 'athrael-soju/Narwhal'", inspect)
        self.assertIn("!github.event.repository.private", inspect)

    def test_every_publishing_job_runs_only_on_a_release(self) -> None:
        publishers = {name for name, job in self.jobs.items() if publishes(job)}
        self.assertEqual(publishers, {"publish", "pypi", "image", "charts", "sign"})
        self.assertEqual(ungated_publishers(self.workflow), [])

    def test_the_image_and_chart_jobs_name_the_release_gate_themselves(self) -> None:
        for name in ("image", "charts", "sign"):
            self.assertEqual(self.jobs[name]["if"], RELEASE_GATE, name)
            self.assertIn("inspect", needs(self.jobs[name]), name)
        self.assertIn("publish", needs(self.jobs["image"]))
        self.assertEqual(set(needs(self.jobs["sign"])), {"inspect", "image", "charts"})

    def test_the_gate_check_catches_an_ungated_publisher(self) -> None:
        for name, change in (
            ("image", {"if": "true", "needs": []}),
            ("sign", {"if": "always()"}),
            ("charts", {"if": f"always() && {RELEASE_GATE}"}),
        ):
            workflow = copy.deepcopy(self.workflow)
            workflow["jobs"][name].update(change)
            self.assertIn(name, ungated_publishers(workflow), change)

    def test_the_image_and_charts_come_from_the_release_commit_and_version(self) -> None:
        for name in ("image", "charts", "sign"):
            checkout = self.jobs[name]["steps"][0]
            self.assertTrue(checkout["uses"].startswith("actions/checkout@"), name)
            self.assertEqual(checkout["with"]["ref"], "${{ needs.inspect.outputs.sha }}", name)
            self.assertFalse(checkout["with"]["persist-credentials"], name)
        for name in ("image", "charts"):
            self.assertEqual(
                self.jobs[name]["env"]["VERSION"], "${{ needs.inspect.outputs.version }}", name
            )
        charts = "\n".join(step.get("run", "") for step in self.jobs["charts"]["steps"])
        self.assertIn('package --version "$VERSION"', charts)
        self.assertIn('verify --version "$VERSION"', charts)
        self.assertEqual(self.jobs["charts"]["env"]["DIGEST"], "${{ needs.image.outputs.digest }}")


class ReleasePermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = load(RELEASE)
        self.jobs = self.workflow["jobs"]

    def test_the_workflow_grants_only_read_by_default(self) -> None:
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})

    def test_only_the_signing_job_and_pypi_request_an_oidc_token(self) -> None:
        # PyPI's trusted publishing needs its own token; the image and charts get theirs only
        # in the sign job.
        self.assertEqual(id_token_jobs(self.workflow), {"sign", "pypi"})
        self.assertEqual(self.jobs["pypi"]["permissions"], {"id-token": "write"})
        for name, job in self.jobs.items():
            text = yaml.safe_dump(job.get("steps", []))
            if re.search(r"\bcosign (?:sign|attest)\b|attest-build-provenance", text):
                self.assertEqual(name, "sign")

    def test_each_image_and_chart_job_holds_only_what_it_uses(self) -> None:
        self.assertEqual(
            self.jobs["image"]["permissions"], {"contents": "read", "packages": "write"}
        )
        self.assertEqual(
            self.jobs["charts"]["permissions"], {"contents": "read", "packages": "write"}
        )
        self.assertEqual(
            self.jobs["sign"]["permissions"],
            {
                "contents": "read",
                "packages": "write",
                "id-token": "write",
                "attestations": "write",
            },
        )
        writers = {
            name
            for name, job in self.jobs.items()
            if (job.get("permissions") or {}).get("packages") == "write"
        }
        self.assertEqual(writers, {"image", "charts", "sign"})


class ActionPinTests(unittest.TestCase):
    def test_every_action_is_pinned_by_commit_with_its_version(self) -> None:
        workflows = sorted(WORKFLOWS.glob("*.yml"))
        self.assertIn(RELEASE, workflows)
        for path in workflows:
            uses = [
                step["uses"]
                for job in load(path)["jobs"].values()
                for step in job.get("steps", [])
                if "uses" in step
            ]
            for action in uses:
                self.assertRegex(action, PINNED, f"{path.name}: {action}")
            for line in path.read_text().splitlines():
                if re.match(r"^\s*(?:- )?uses: ", line):
                    self.assertRegex(line, r"@[0-9a-f]{40} # v\d", f"{path.name}: {line}")

    def test_the_pin_check_refuses_a_tag_or_branch(self) -> None:
        for action in ("actions/checkout@v7", "actions/checkout@main", "actions/checkout@3d3c42e"):
            self.assertIsNone(PINNED.match(action), action)


class KeylessIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        workflow = load(RELEASE)
        self.sign = workflow["jobs"]["sign"]
        inspect = str(workflow["jobs"]["inspect"]["if"])
        repository = re.search(r"github\.repository == '([^']+)'", inspect)
        ref = re.search(r"github\.ref == '([^']+)'", inspect)
        assert repository is not None and ref is not None
        self.repository, self.ref = repository[1], ref[1]
        # The identity Fulcio certifies for a run of this workflow file.
        self.identity = (
            f"https://github.com/{self.repository}/{RELEASE.relative_to(ROOT).as_posix()}"
            f"@{self.ref}"
        )
        self.verify = documented_cosign_verify()
        self.pattern = re.compile(option(self.verify, "--certificate-identity-regexp"))

    def test_the_documented_identity_matches_the_workflow_path(self) -> None:
        self.assertEqual(
            self.identity,
            "https://github.com/athrael-soju/Narwhal/.github/workflows/release.yml@refs/heads/main",
        )
        self.assertIsNotNone(self.pattern.fullmatch(self.identity))
        self.assertIsNotNone(self.pattern.search(self.identity))

    def test_the_documented_identity_refuses_other_workflows_refs_and_repositories(self) -> None:
        base = f"https://github.com/{self.repository}/.github/workflows"
        for other in (
            f"{base}/ci.yml@{self.ref}",
            f"{base}/docs.yml@{self.ref}",
            f"{base}/release.yml@refs/heads/feature",
            f"{base}/release.yml@refs/pull/1/merge",
            f"{base}/release.yml@refs/tags/v1.0.0",
            f"https://github.com/someone/Narwhal/.github/workflows/release.yml@{self.ref}",
            f"https://github.com/{self.repository}/.github/workflows/releasexyml@{self.ref}",
            f"https://example.com/{self.identity}",
            f"{self.identity}-extra",
        ):
            self.assertIsNone(self.pattern.search(other), other)

    def test_the_documented_command_is_the_one_the_sign_job_runs(self) -> None:
        env = self.sign["env"]
        self.assertEqual(self.pattern.pattern, env["CERTIFICATE_IDENTITY_REGEXP"])
        self.assertEqual(
            option(self.verify, "--certificate-oidc-issuer"),
            env["CERTIFICATE_OIDC_ISSUER"],
        )
        self.assertEqual(
            env["CERTIFICATE_OIDC_ISSUER"], "https://token.actions.githubusercontent.com"
        )
        steps = "\n".join(step.get("run", "") for step in self.sign["steps"])
        self.assertIn('--certificate-identity-regexp "$CERTIFICATE_IDENTITY_REGEXP"', steps)
        self.assertIn('--certificate-oidc-issuer "$CERTIFICATE_OIDC_ISSUER"', steps)

    def test_the_pages_install_and_verify_what_the_workflow_publishes(self) -> None:
        image = self.sign["env"]["IMAGE"]
        charts = self.sign["env"]["CHARTS"]
        verified = [
            argument for argument in self.verify if "/" in argument and "://" not in argument
        ]
        self.assertEqual(len(verified), 3, self.verify)
        self.assertTrue(verified[0].startswith(f"{image}@sha256:"), verified)
        self.assertEqual(
            sorted(reference.rsplit(":", 1)[0] for reference in verified[1:]),
            [f"{charts}/narwhal", f"{charts}/narwhal-crds"],
        )
        self.assertEqual(len(LAYOUTS), 2, LAYOUTS)
        for page in LAYOUTS:
            install = section(page.read_text(), "Installing the charts", level=2)
            with self.subTest(page=page.name):
                for chart in ("narwhal", "narwhal-crds"):
                    self.assertRegex(
                        install,
                        rf"helm install {chart} oci://{re.escape(charts)}/{chart} --version",
                    )
                self.assertIn("#verifying-a-release", install)
                self.assertNotIn("deploy/helm/", install)
                self.assertNotIn("docker build", install)
                # The chart's values, the section's first block, leave the image to the chart.
                self.assertNotIn("images.narwhal", install.split("```")[1])
                self.assertNotIn("narwhal:", install.split("```")[1])

    def test_the_build_it_yourself_path_stays_for_air_gapped_clusters(self) -> None:
        build = section(KUBERNETES.read_text(), "Building the image yourself")
        self.assertIn("docker build", build)
        self.assertIn("helm install narwhal deploy/helm/narwhal ", build)
        self.assertIn("--set images.narwhal=<registry>/narwhal@sha256:<digest>", build)


if __name__ == "__main__":
    unittest.main()
