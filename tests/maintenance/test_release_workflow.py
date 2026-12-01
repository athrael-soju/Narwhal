"""The release workflow publishes only on a release and signs only in one job.

It pins every action and signs as the identity the Kubernetes deployment page verifies.
"""

import copy
import re
import shlex
import unittest
from pathlib import Path

import yaml

from narwhal.deployment import release_manifest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"
KUBERNETES = ROOT / "docs" / "deploy" / "Kubernetes.md"
# The getting-started pages, one per Kubernetes layout, each installing the released charts.
LAYOUTS = [ROOT / "docs" / "deploy" / "getting-started" / "Kubernetes.md"]
# The pages that tell an operator to verify the release manifest before a deploy pins it. On SSH
# hosts `narwhal deploy` verifies it itself.
MANIFEST_PAGES = [KUBERNETES]
SSH_PAGE = ROOT / "docs" / "deploy" / "getting-started" / "SSH.md"
RELEASE_GATE = "needs.inspect.outputs.release == 'true'"
# A step that writes to a registry, a package index or a release, or that signs.
PUBLISHING_RUN = re.compile(
    r"\bdocker push\b|\bhelm push\b|push-chart|\bcosign (?:sign|attest)\b|release\.py publish"
    r"|\bgh release upload\b"
)
PUBLISHING_ACTIONS = ("pypa/gh-action-pypi-publish@", "actions/attest-build-provenance@")
# Each action's release on its release page when the pins were last checked.
CHECKED_ACTIONS = {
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
    "pypa/gh-action-pypi-publish": (1, 14, 3),
}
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


def upstream(jobs: dict, name: str) -> set[str]:
    """Return every job that job `name` waits for, directly or through its needs."""
    found: set[str] = set()
    for need in needs(jobs[name]):
        found |= {need} | upstream(jobs, need)
    return found


def publishes(job: dict) -> bool:
    return any(
        PUBLISHING_RUN.search(step.get("run", ""))
        or step.get("uses", "").startswith(PUBLISHING_ACTIONS)
        for step in job.get("steps", [])
    )


def gated(jobs: dict, name: str) -> bool:
    """Whether job `name` runs only after inspect found a release commit.

    A job is skipped when a job it needs was skipped, unless its condition calls a status function.
    The gate therefore holds in the job's own condition or through every path of its needs.
    """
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
    """Return the `cosign verify` command of the Kubernetes page, as arguments."""
    text = KUBERNETES.read_text()
    commands = re.findall(r"(?m)^cosign verify (?:[^\n]*\\\n)*[^\n]*$", text)
    if len(commands) != 1:
        raise AssertionError(f"expected one cosign verify command, found {len(commands)}")
    return shlex.split(commands[0].replace("\\\n", " "))


def section(text: str, heading: str, level: int = 3) -> str:
    """Return the body of the `heading` section at `level`, up to the next heading of any level."""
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
        self.assertEqual(publishers, {"publish", "pypi", "image", "charts", "sign", "attach"})
        self.assertEqual(ungated_publishers(self.workflow), [])

    def test_the_image_and_chart_jobs_name_the_release_gate_themselves(self) -> None:
        for name in ("image", "charts", "manifest", "sign", "attach"):
            self.assertEqual(self.jobs[name]["if"], RELEASE_GATE, name)
            self.assertIn("inspect", needs(self.jobs[name]), name)
        self.assertEqual(set(needs(self.jobs["image"])), {"inspect", "build", "smoke"})
        self.assertEqual(set(needs(self.jobs["manifest"])), {"inspect", "image", "charts"})
        self.assertEqual(set(needs(self.jobs["sign"])), {"inspect", "image", "charts", "manifest"})
        # The release gets the manifest only once its bundle is signed.
        self.assertEqual(
            set(needs(self.jobs["attach"])), {"inspect", "publish", "manifest", "sign"}
        )

    def test_pypi_and_the_github_release_wait_for_the_signed_images_and_manifest(self) -> None:
        # PyPI and a published GitHub release never take a version twice. Every job that writes
        # to either runs after the images, the chart and the manifest are built and signed.
        artifacts = {"image", "charts", "manifest", "sign"}
        for name in ("publish", "pypi", "attach", "release-pr"):
            self.assertLessEqual(artifacts, upstream(self.jobs, name), name)
        for name in artifacts:
            self.assertFalse(upstream(self.jobs, name) & {"publish", "pypi", "attach"}, name)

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
        for name in ("image", "charts", "manifest", "sign"):
            checkout = self.jobs[name]["steps"][0]
            self.assertTrue(checkout["uses"].startswith("actions/checkout@"), name)
            self.assertEqual(checkout["with"]["ref"], "${{ needs.inspect.outputs.sha }}", name)
            self.assertFalse(checkout["with"]["persist-credentials"], name)
        for name in ("image", "charts"):
            self.assertEqual(
                self.jobs[name]["env"]["VERSION"], "${{ needs.inspect.outputs.version }}", name
            )
        charts = "\n".join(step.get("run", "") for step in self.jobs["charts"]["steps"])
        self.assertIn('manifest --version "$VERSION"', charts)
        self.assertIn('package \\\n  --manifest "$RUNNER_TEMP/images.json"', charts)
        self.assertIn('verify \\\n  --manifest "$RUNNER_TEMP/images.json"', charts)
        for name in ("charts", "manifest"):
            env = self.jobs[name]["env"]
            self.assertEqual(env["DIGEST"], "${{ needs.image.outputs.digest }}", name)
            self.assertEqual(env["HOST_DIGEST"], "${{ needs.image.outputs.host-digest }}", name)
            self.assertEqual(env["VERSION"], "${{ needs.inspect.outputs.version }}", name)

    def test_each_job_that_writes_the_manifest_installs_the_package_first(self) -> None:
        # The manifest's engine images come from the backends the installed package registers.
        # The runner's own Python has none, and would write a manifest that names no engine.
        writers = []
        for name, job in self.jobs.items():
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
            self.assertTrue(python, name)
            installed = [
                index
                for index, step in enumerate(before)
                if step.get("run", "").strip() == "pip install . -c constraints-dev.txt"
            ]
            self.assertTrue(installed, name)
            self.assertLess(python[0], installed[0], name)
            # Nothing in the install step holds a credential.
            self.assertNotIn("env", before[installed[0]], name)
        self.assertEqual(writers, ["charts", "manifest"])

    def test_the_image_job_builds_both_targets(self) -> None:
        build = "\n".join(step.get("run", "") for step in self.jobs["image"]["steps"])
        self.assertIn("for target in narwhal host; do", build)
        self.assertIn('docker build --target "$target"', build)
        self.assertEqual(set(self.jobs["image"]["outputs"]), {"digest", "host-digest"})

    def test_a_retry_moves_no_tag_and_replaces_no_asset(self) -> None:
        def script(job: str) -> str:
            text = "\n".join(step.get("run", "") for step in self.jobs[job]["steps"])
            return " ".join(text.replace("\\\n", " ").split())

        # Each image is built and pushed only when GHCR holds no image at the version, and an
        # image it holds must come from the release commit.
        image = script("image")
        self.assertIn('published "$image:$VERSION" --revision "$SHA")', image)
        held, built = image.split(" else ", 1)
        self.assertNotIn("docker push", held)
        self.assertIn('docker push "$image:$VERSION"', built)
        self.assertEqual(image.count("docker push"), 1)
        # A chart GHCR holds is pulled and checked against the images, never pushed again.
        charts = script("charts")
        self.assertIn('published "${CHARTS#oci://}/$chart:$VERSION")', charts)
        self.assertIn('verify --manifest "$RUNNER_TEMP/images.json" "$RUNNER_TEMP/kept"', charts)
        kept, pushed = charts.split("Kept ${CHARTS#oci://}", 1)
        self.assertNotIn("push-chart", kept)
        self.assertIn("push-chart", pushed.split(" else ", 1)[1])
        # The release keeps the manifest it holds, and uploads only the missing assets.
        attached = script("attach")
        self.assertIn('cmp -s "attached/$file" "manifest/$file"', attached)
        self.assertIn(
            'gh release upload "v$VERSION" --repo "$GITHUB_REPOSITORY" "${upload[@]}"', attached
        )

    def test_the_sign_job_checks_each_pushed_artifact_before_it_signs(self) -> None:
        steps = self.jobs["sign"]["steps"]
        checked = [
            index
            for index, step in enumerate(steps)
            if "release_artifacts.py check-pushed" in step.get("run", "")
        ]
        self.assertEqual(len(checked), 1)
        for step in steps[: checked[0]]:
            self.assertFalse(publishes({"steps": [step]}), step)
        self.assertTrue(any(publishes({"steps": [step]}) for step in steps[checked[0] :]))
        script = " ".join(steps[checked[0]]["run"].replace("\\\n", " ").split())
        for argument in (
            '--version "$VERSION"',
            '--manifest "$RUNNER_TEMP/manifest/narwhal-release-manifest.json"',
            '--image "narwhal=$IMAGE@$DIGEST"',
            '--image "narwhal-host=$HOST_IMAGE@$HOST_DIGEST"',
            '--chart "narwhal=$CHARTS/narwhal@$NARWHAL_CHART_DIGEST"',
            '"${held[@]}"',
            'held=(--held "$RUNNER_TEMP/held/narwhal-release-manifest.json")',
        ):
            self.assertIn(argument, script)
        # Only a release that does not exist yet reads as one that holds no manifest.
        self.assertIn('elif ! grep -q "release not found"', script)
        env = self.jobs["sign"]["env"]
        self.assertEqual(env["VERSION"], "${{ needs.inspect.outputs.version }}")
        self.assertEqual(env["DIGEST"], "${{ needs.image.outputs.digest }}")
        self.assertEqual(env["HOST_DIGEST"], "${{ needs.image.outputs.host-digest }}")
        self.assertEqual(env["NARWHAL_CHART_DIGEST"], "${{ needs.charts.outputs.narwhal }}")

    def test_the_manifest_names_the_chart_and_the_sign_job_bundles_it(self) -> None:
        written = "\n".join(step.get("run", "") for step in self.jobs["manifest"]["steps"])
        self.assertEqual(written.count("--chart "), 1)
        self.assertIn('--chart "narwhal=$CHARTS/narwhal:$VERSION@', written)
        self.assertNotIn("narwhal-crds", RELEASE.read_text())
        signed = "\n".join(step.get("run", "") for step in self.jobs["sign"]["steps"])
        self.assertIn("cosign sign-blob --yes", signed)
        self.assertIn("narwhal-release-manifest.json.sigstore.json", signed)
        self.assertIn("cosign verify-blob", signed)
        attached = "\n".join(step.get("run", "") for step in self.jobs["attach"]["steps"])
        self.assertIn('gh release upload "v$VERSION"', attached)
        self.assertNotIn("--clobber", attached)


class CiImageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ci = load(WORKFLOWS / "ci.yml")["jobs"]

    def test_ci_builds_every_target_the_release_pushes_and_pushes_none(self) -> None:
        build = "\n".join(step.get("run", "") for step in self.ci["image"]["steps"])
        released = "\n".join(
            step.get("run", "") for step in load(RELEASE)["jobs"]["image"]["steps"]
        )
        loop = "for target in narwhal host; do"
        self.assertIn(loop, released)
        self.assertIn(loop, build)
        self.assertIn('docker build --target "$target"', build)
        self.assertNotRegex(build, r"docker (?:push|login)")
        self.assertNotIn("permissions", self.ci["image"])

    def test_the_ci_gate_requires_the_image_build(self) -> None:
        gates = self.ci["gates"]
        self.assertIn("image", needs(gates))
        self.assertIn('test "$IMAGE_RESULT" = success', gates["steps"][-1]["run"])
        self.assertEqual(gates["steps"][-1]["env"]["IMAGE_RESULT"], "${{ needs.image.result }}")
        self.assertEqual(self.ci["image"]["if"], self.ci["checks"]["if"])


class ReleasePermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = load(RELEASE)
        self.jobs = self.workflow["jobs"]

    def test_the_workflow_grants_only_read_by_default(self) -> None:
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})

    def test_only_the_signing_job_and_pypi_request_an_oidc_token(self) -> None:
        # PyPI's trusted publishing needs its own token. The image and charts get theirs only in the
        # sign job.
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
            self.jobs["manifest"]["permissions"], {"contents": "read", "packages": "read"}
        )
        self.assertEqual(self.jobs["attach"]["permissions"], {"contents": "write"})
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

    def test_each_action_pins_one_release_at_least_the_one_last_checked(self) -> None:
        found: dict[str, set[tuple[str, str]]] = {}
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for line in path.read_text().splitlines():
                pin = re.match(r"^\s*(?:- )?uses: ([^@\s]+)@([0-9a-f]{40}) # v(\S+)$", line)
                if pin:
                    action = "/".join(pin[1].split("/")[:2])
                    found.setdefault(action, set()).add((pin[2], pin[3]))
        self.assertEqual(set(found), set(CHECKED_ACTIONS))
        for action, pins in found.items():
            self.assertEqual(len(pins), 1, f"{action} is pinned at {sorted(pins)}")
            [(_, version)] = pins
            self.assertRegex(version, r"^\d+\.\d+\.\d+$", action)
            release = tuple(int(part) for part in version.split("."))
            self.assertGreaterEqual(release, CHECKED_ACTIONS[action], action)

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

    def test_each_documented_manifest_check_is_the_one_the_sign_job_runs(self) -> None:
        for page in MANIFEST_PAGES:
            with self.subTest(page=page.name):
                text = page.read_text()
                commands = re.findall(r"(?m)^ *cosign verify-blob (?:[^\n]*\\\n)*[^\n]*$", text)
                self.assertEqual(len(commands), 1)
                verify = shlex.split(commands[0].replace("\\\n", " "))
                self.assertEqual(verify[2], "narwhal-release-manifest.json")
                self.assertEqual(
                    option(verify, "--bundle"), "narwhal-release-manifest.json.sigstore.json"
                )
                self.assertEqual(
                    option(verify, "--certificate-identity-regexp"),
                    self.sign["env"]["CERTIFICATE_IDENTITY_REGEXP"],
                )
                self.assertEqual(
                    option(verify, "--certificate-oidc-issuer"),
                    self.sign["env"]["CERTIFICATE_OIDC_ISSUER"],
                )

    def test_narwhal_deploy_checks_the_manifest_as_the_sign_job_does(self) -> None:
        self.assertEqual(
            release_manifest.CERTIFICATE_IDENTITY_REGEXP,
            self.sign["env"]["CERTIFICATE_IDENTITY_REGEXP"],
        )
        self.assertEqual(
            release_manifest.CERTIFICATE_OIDC_ISSUER, self.sign["env"]["CERTIFICATE_OIDC_ISSUER"]
        )
        steps = "\n".join(step.get("run", "") for step in self.sign["steps"])
        self.assertIn(f'--bundle "$RUNNER_TEMP/manifest/{release_manifest.BUNDLE_NAME}"', steps)

    def test_the_signature_refusals_name_a_section_of_the_ssh_page(self) -> None:
        page, _, anchor = release_manifest.SIGNATURE_PAGE.partition("#")
        self.assertTrue(page.endswith("/deploy/getting-started/SSH/"), page)
        headings = re.findall(r"(?m)^#{2,3} (.+)$", SSH_PAGE.read_text())
        self.assertIn(anchor, [re.sub(r"[^a-z0-9]+", "-", h.lower()).strip("-") for h in headings])

    def test_the_pages_install_and_verify_what_the_workflow_publishes(self) -> None:
        image = self.sign["env"]["IMAGE"]
        host = self.sign["env"]["HOST_IMAGE"]
        charts = self.sign["env"]["CHARTS"]
        verified = [
            argument for argument in self.verify if "/" in argument and "://" not in argument
        ]
        self.assertEqual(len(verified), 3, self.verify)
        self.assertTrue(verified[0].startswith(f"{image}@sha256:"), verified)
        self.assertTrue(verified[1].startswith(f"{host}@sha256:"), verified)
        self.assertEqual(verified[2].rsplit(":", 1)[0], f"{charts}/narwhal")
        self.assertTrue(all(page.is_file() for page in LAYOUTS), LAYOUTS)
        for page in LAYOUTS:
            install = section(page.read_text(), "Installing the chart", level=2)
            with self.subTest(page=page.name):
                self.assertRegex(
                    install, rf"helm install narwhal oci://{re.escape(charts)}/narwhal --version"
                )
                self.assertIn("#verifying-a-release", install)
                self.assertNotIn("deploy/helm/", install)
                self.assertNotIn("docker build", install)
                # The released chart takes no values file and leaves the images to itself.
                self.assertNotIn("--values", install)
                self.assertNotIn("images.narwhal", install)

    def test_the_build_it_yourself_path_stays_for_air_gapped_clusters(self) -> None:
        build = section(KUBERNETES.read_text(), "Building the image yourself")
        self.assertIn("docker build", build)
        self.assertIn("--image narwhal=<registry>/narwhal@sha256:<digest>", build)
        self.assertIn("release_artifacts.py package --manifest images.json", build)
        self.assertIn("helm install narwhal charts/narwhal-<version>.tgz ", build)


if __name__ == "__main__":
    unittest.main()
