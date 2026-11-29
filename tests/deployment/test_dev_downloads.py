import copy
import hashlib
import http.client
import io
import shutil
import tarfile
from pathlib import Path
from unittest.mock import patch

from narwhal.dev import downloads, lifecycle, target, template
from tests.deployment.test_dev_direct import MODEL_BYTES, DirectInstance, free_port_base

MACHINE = "x86_64"


def archive(path: Path, members: dict[str, bytes]) -> str:
    with tarfile.open(path, "w:gz") as bundle:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(content), 0o755
            bundle.addfile(info, io.BytesIO(content))
    return hashlib.sha256(path.read_bytes()).hexdigest()


class DownloadTests(DirectInstance):
    def setUp(self):
        super().setUp()
        self.remote = self.folder / "remote"
        self.remote.mkdir()
        self.fetched: list[str] = []
        build = archive(
            self.remote / "build.tar.gz",
            {"engine-b1/server": b"#!/bin/sh\n", "engine-b1/a.so": b"a"},
        )
        runtime = archive(self.remote / "runtime.tar.gz", {"runtime/libb.so.1": b"b"})
        (self.remote / "model.gguf").write_bytes(MODEL_BYTES)
        self.spec["model"]["filename"] = "model.gguf"
        self.spec["engine"] = {
            "url": "https://engine.invalid/{name}",
            "binary": "server",
            "builds": {
                "none": {MACHINE: [{"name": "build.tar.gz", "sha256": build}]},
                "fast": {
                    "detect": [str(self.folder / "device")],
                    MACHINE: [
                        {"name": "build.tar.gz", "sha256": build},
                        {"name": "runtime.tar.gz", "sha256": runtime},
                    ],
                },
            },
        }
        self.assets = self.root / "assets"
        patched = patch.object(downloads.platform, "machine", return_value=MACHINE)
        patched.start()
        self.addCleanup(patched.stop)

    def fetch(self, url: str, path: Path) -> None:
        self.fetched.append(url)
        shutil.copyfile(self.remote / url.rsplit("/", 1)[1], path)

    def prepare(self, accelerator=None, spec=None, get=None) -> dict:
        """Download what the template pins and write an instance from it, as the local
        target's prepare step does."""
        spec = spec or self.spec
        get = get or self.fetch
        self.assets.mkdir(parents=True, exist_ok=True)
        build, binary, downloaded = downloads.direct_engine(spec, accelerator, self.assets, get)
        model, fetched = downloads.direct_model(spec, self.assets, get)
        template.materialize(
            self.root,
            template=spec,
            engine_binary=binary,
            model_path=model,
            engine_count=2,
            port_base=free_port_base(2),
            accelerated=build != downloads.NO_ACCELERATOR,
            recorded={"engine_build": build},
        )
        return {"engine_build": build, "downloaded": [*downloaded, *fetched]}

    def test_the_downloads_are_verified_and_an_instance_is_written_from_them(self):
        result = self.prepare()
        self.assertEqual(
            (result["engine_build"], result["downloaded"]), ("none", ["build.tar.gz", "model.gguf"])
        )
        self.assertEqual(
            self.fetched,
            [
                "https://engine.invalid/build.tar.gz",
                "https://huggingface.co/unsloth/Qwen3.5-0.8B-GGUF/resolve/"
                f"{self.spec['model']['revision']}/model.gguf",
            ],
        )
        instance = lifecycle.instance(self.root)
        self.assertEqual(
            instance["engine_binary"], str(self.assets / "engine-none/engine-b1/server")
        )
        self.assertEqual(instance["model_path"], str(self.assets / "model.gguf"))
        self.assertEqual(instance["engine_build"], "none")
        self.assertIs(instance["accelerated"], False)
        # Files whose checksums hold are not downloaded again.
        self.fetched.clear()
        self.assertEqual(downloads.direct_engine(self.spec, "none", self.assets, self.fetch)[2], [])
        self.assertEqual(downloads.direct_model(self.spec, self.assets, self.fetch)[1], [])
        self.assertEqual(self.fetched, [])

    def test_a_detected_device_selects_its_build_and_links_the_runtime_libraries(self):
        self.assertEqual(downloads._build(self.spec["engine"], downloads.AUTO), "none")
        (self.folder / "device").touch()
        result = self.prepare()
        self.assertEqual(result["engine_build"], "fast")
        binary = Path(lifecycle.instance(self.root)["engine_binary"])
        self.assertEqual((binary.parent / "libb.so.1").read_bytes(), b"b")
        self.assertIs(lifecycle.instance(self.root)["accelerated"], True)

    def test_a_wrong_checksum_stops_the_download_and_a_verified_file_is_kept(self):
        (self.remote / "model.gguf").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "model.gguf SHA-256 .* differs from the pinned"):
            self.prepare()
        self.assertFalse((self.assets / "model.gguf").exists())
        self.assertFalse((self.root / "instance.json").exists())
        (self.remote / "model.gguf").write_bytes(MODEL_BYTES)
        self.fetched.clear()
        self.assertEqual(self.prepare()["downloaded"], ["model.gguf"])
        self.assertEqual(len(self.fetched), 1)

    def test_a_build_the_template_does_not_pin_is_refused(self):
        with self.assertRaisesRegex(ValueError, "pins no other engine build; it pins fast, none"):
            self.prepare(accelerator="other")
        with self.assertRaisesRegex(ValueError, "no installed template serves other; choose from"):
            target.template_for_model("other")
        with (
            patch.object(downloads.platform, "machine", return_value="riscv64"),
            self.assertRaisesRegex(ValueError, "pins no none engine build for riscv64"),
        ):
            self.prepare()

    def test_an_archive_member_outside_the_target_is_refused(self):
        spec = copy.deepcopy(self.spec)
        escaped = archive(self.remote / "bad.tar.gz", {"../outside": b"x"})
        spec["engine"]["builds"]["none"][MACHINE] = [{"name": "bad.tar.gz", "sha256": escaped}]
        with self.assertRaisesRegex(ValueError, "bad.tar.gz cannot be unpacked"):
            self.prepare(spec=spec)
        self.assertEqual(sorted(path.name for path in self.assets.iterdir()), ["bad.tar.gz"])

    def test_a_tree_from_an_interrupted_run_is_replaced(self):
        stale = self.assets / "engine-none/old-release"
        stale.mkdir(parents=True)
        (stale / "server").write_bytes(b"stale")
        self.prepare()
        binary = Path(lifecycle.instance(self.root)["engine_binary"])
        self.assertEqual(binary.parent.name, "engine-b1")
        self.assertFalse(stale.exists())

    def test_downloads_use_https_and_report_a_broken_transfer(self):
        with self.assertRaisesRegex(ValueError, "https only"):
            downloads.fetch("http://engine.invalid/build.tar.gz", self.folder / "build.tar.gz")

        def broken(url: str, path: Path) -> None:
            raise http.client.IncompleteRead(b"")

        with self.assertRaisesRegex(OSError, "download of build.tar.gz failed"):
            self.prepare(get=broken)

    def test_a_pinned_tree_comes_from_the_cache_or_is_downloaded(self):
        content = b"{}"
        files = {"config.json": hashlib.sha256(content).hexdigest()}
        (self.remote / "config.json").write_bytes(content)
        home = self.folder / "home"
        with patch.object(downloads.Path, "home", return_value=home):
            directory, fetched = downloads.pinned_tree(
                "org/model", "abc", files, self.assets, self.fetch
            )
            self.assertEqual(
                (directory, fetched), (self.assets / "org--model-abc", ["config.json"])
            )
            self.assertEqual(
                self.fetched, ["https://huggingface.co/org/model/resolve/abc/config.json"]
            )
            cached = downloads.hub_snapshot("org/model", "abc")
            cached.mkdir(parents=True)
            (cached / "config.json").write_bytes(content)
            self.fetched.clear()
            self.assertEqual(
                downloads.pinned_tree("org/model", "abc", files, self.assets, self.fetch),
                (cached, []),
            )
            self.assertEqual(self.fetched, [])

    def test_the_installed_templates_pin_every_build(self):
        patch.stopall()
        installed = downloads.templates()
        self.assertEqual(list(installed), ["ernie-4.5-0.3b", "qwen3.5-0.8b"])
        for spec in installed.values():
            self.assertEqual(sorted(spec["engine"]["builds"]), ["cuda", "cuda12", "none"])
            for name, build in spec["engine"]["builds"].items():
                for entry in build[MACHINE]:
                    self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$", name)
                    self.assertTrue(entry["name"].endswith(".tar.gz"))
