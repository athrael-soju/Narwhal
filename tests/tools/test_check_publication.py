"""Tests for the check that keeps private files and key material out of the git index."""

from __future__ import annotations

import hashlib

import pytest

from tools.maintenance.check_publication import main, private_path

# Split so that this file passes the publication check.
MARKER = b"OPENSSH PRIVATE " + b"KEY"
KEY = b"-----BEGIN " + MARKER + b"-----\nkey-body-secret\n-----END " + MARKER + b"-----\n"


@pytest.fixture
def index(fp, tmp_path):
    """Function that fakes a git index with the given entries."""

    def stage(
        entries: dict[str, bytes],
        ignored: tuple[str, ...] = (),
        unmerged: str = "",
        gitlink: str = "",
    ) -> None:
        fp.register(["git", "rev-parse", "--show-toplevel"], stdout=f"{tmp_path}\n")
        fp.register(
            ["git", "ls-files", "--cached", "--ignored", "--exclude-standard", "-z", fp.any()],
            stdout=b"".join(name.encode() + b"\0" for name in ignored),
        )
        lines = []
        for name, content in entries.items():
            oid = hashlib.sha256(name.encode()).hexdigest()[:40]
            lines.append(f"100644 {oid} {'1' if name == unmerged else '0'}\t{name}\0")
            fp.register(["git", "cat-file", "blob", oid], stdout=content)
        if gitlink:
            lines.append(f"160000 {'0' * 40} 0\t{gitlink}\0")
        fp.register(["git", "ls-files", "--stage", "-z", "--full-name"], stdout="".join(lines))

    return stage


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "deploy/.env.local",
        "engine.env",
        "config/fleet.json",
        "config/ssh.known_hosts",
        "config/deployment.env",
        "runs/run-1/report.json",
        "profiles/fleet.json",
        "config/engine-launch.lab.json",
        "config/hosts.lab.json",
        "config/fleet-control.lab.json",
        "config/fleet.lab.json",
        "config/fleet.lab.yaml",
        "config/site.secrets",
        "config/fleet-secrets.yaml",
    ],
)
def test_private_path_matches_deployment_data_and_run_outputs(name):
    assert private_path(name)


@pytest.mark.parametrize(
    "name",
    [
        "config/engine-launch.example.json",
        "config/hosts.example.json",
        "config/fleet.example.json",
        "config/fleet.example.yaml",
        "config/fleet-secrets.example.yaml",
        "config/fleet.lab.toml",
        "src/narwhal/fleet.example.json",
        "docs/runs/index.md",
        "tools/profiles/run.py",
    ],
)
def test_private_path_passes_examples_and_source_files(name):
    assert not private_path(name)


def test_main_passes_a_clean_index_and_names_the_repository(index, tmp_path, capsys):
    index({"README.md": b"# Narwhal\n", "src/a.py": b"x = 1\n"}, gitlink="vendor/lib")

    status = main()

    assert status == 0
    assert tmp_path.name in capsys.readouterr().out


@pytest.mark.parametrize(
    ("entries", "options", "reason"),
    [
        ({"docs/key.md": KEY}, {}, "private key material"),
        ({"config/fleet.json": b"{}"}, {}, "private file path"),
        ({"notes.tmp": b"x"}, {"ignored": ("notes.tmp",)}, "path .gitignore ignores"),
        ({"src/a.py": b"x"}, {"unmerged": "src/a.py"}, "unmerged index entry"),
    ],
    ids=["key", "private-path", "ignored", "unmerged"],
)
def test_main_fails_naming_the_entry_and_reason(index, capsys, entries, options, reason):
    index({"README.md": b"text", **entries}, **options)

    status = main()

    err = capsys.readouterr().err
    assert status == 1
    assert repr(next(iter(entries))) in err
    assert reason in err
    assert "README.md" not in err


def test_main_never_prints_the_private_content(index, capsys):
    index({"docs/key.md": KEY})

    main()

    out, err = capsys.readouterr()
    assert "key-body-secret" not in out + err
