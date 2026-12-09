"""Tests for the CLI reference pages rendered from argparse parsers."""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tools.maintenance import cli_reference
from tools.maintenance.check_links import anchors, prose
from tools.maintenance.cli_reference import Command, Page, Row, load, render, sections
from tools.maintenance.cli_reference_pages import command_page

HERE = "tests.tools.test_cli_reference"
TABLE = "| Option | Type | Default | Description |\n| --- | --- | --- | --- |\n"
PAGE = command_page(
    "reference/cli/tool.md",
    Command(
        "tool",
        f"{HERE}:small_parser",
        rules=(("copy", "`copy` needs a target."), ("list", "`list` takes no files.")),
    ),
    description="Every command and option of tool: types and defaults.",
    intro="`tool` copies and lists files.",
)
STAGES = ("fetch", "check", "start", "probe", "serve")
INSTALLED = (
    "narwhal",
    "narwhal-engine",
    "narwhal-check",
    "narwhal-attest",
    "narwhal-serve",
    "narwhal-profile",
    "narwhal-witness",
)


def seconds(value: str) -> float:
    """Seconds parsed from an option value."""
    return float(value)


def ports(value: str) -> tuple[int, int]:
    """Local and remote port parsed from an option value."""
    local, _, remote = value.partition(":")
    return int(local), int(remote)


def small_parser() -> argparse.ArgumentParser:
    """Parser with two subcommands that share --format and --run."""
    parser = argparse.ArgumentParser(prog="renamed-by-the-page")
    commands = parser.add_subparsers(dest="command", required=True)
    copy = commands.add_parser(
        "copy", description="Copy files with --jobs workers. The second sentence is dropped."
    )
    listing = commands.add_parser("list", description="List   files")
    for command in (copy, listing):
        command.add_argument("--format", choices=("text", "json"), default="text", help="output")
        command.add_argument(
            "--run",
            type=Path,
            default=Path("runs/dev"),
            help="run directory (default: %(default)s)",
        )
    copy.add_argument("source", nargs="+", help="files to copy")
    copy.add_argument("target", nargs="?", type=Path, help="where to copy to")
    copy.add_argument("-j", "--jobs", type=int, default=2, help="workers of %(prog)s")
    copy.add_argument("--wait", type=seconds, help="seconds to wait (default: no wait)")
    copy.add_argument("--tag", action="append", help="tag to add | once each")
    copy.add_argument("--force", action="store_true", help="overwrite the target")
    copy.add_argument("--token", required=True, help="token of the store")
    copy.add_argument("--home", default=str(Path.home() / "store"), help="store directory")
    copy.add_argument("--hidden", help=argparse.SUPPRESS)
    return parser


def odd_parser() -> argparse.ArgumentParser:
    """Parser whose help text and defaults need care in a table."""
    parser = argparse.ArgumentParser(description="Serve with --format json or --format later.")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="output")
    parser.add_argument("--label", action="append", default=[], help="label (default: none)")
    parser.add_argument("--journal", default="", help="journal file (default: beside the store)")
    parser.add_argument("--cache", help="cache directory (default: the host cache (HC))")
    parser.add_argument("--until", choices=STAGES, help="last stage. Prints --format json")
    parser.add_argument("--forward", type=ports, metavar="LOCAL:REMOTE", action="append")
    parser.add_argument("--pair", type=ports, nargs=2, metavar="LOCAL:REMOTE")
    parser.add_argument("--engine", nargs=1, help="engine ID")
    parser.add_argument("--wait", type=seconds, metavar="SECONDS", help="--until is reached first")
    parser.add_argument("--limit", type=int, help="max_jobs of the store")
    parser.add_argument("--layout", type=Path, help="cache.json of the engine")
    parser.add_argument("--mode", choices=("auto", "none"), help="auto for a fitting build")
    parser.add_argument("--peer", help="narwhal-witness origin")
    parser.add_argument("--store", help="read from NARWHAL_STORE_PATH")
    parser.add_argument("--place", choices=("local", "ssh"), help="start a local fleet, or ssh")
    parser.add_argument("--listen", help="http://host:port address of a listener")
    parser.add_argument(
        "--name", default=os.environ.get("NARWHAL_TEST_NAME", "default"), help="fleet name"
    )
    return parser


def grouped_parser() -> argparse.ArgumentParser:
    """Parser with root options, a group of two subcommands and one more subcommand."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--format", choices=("text", "json"), default="text", help="output")
    commands = parser.add_subparsers(dest="command", required=True)
    groups = commands.add_parser("config").add_subparsers(dest="action", required=True)
    for leaf in (groups.add_parser("check"), groups.add_parser("show"), commands.add_parser("go")):
        leaf.add_argument("--format", choices=("text", "json"), default="text", help="output")
        leaf.add_argument("--fleet", help="fleet file")
    commands.add_parser("skipped").add_argument("--other", help="other")
    return parser


def one(parser: str, only: tuple[str, ...] = (), rules: tuple[tuple[str, str], ...] = ()) -> Page:
    """Page of one command named tool."""
    command = Command("tool", f"{HERE}:{parser}", only=only, rules=rules)
    return command_page("tool.md", command, description="d", intro="i")


def row(option: str) -> Row:
    """Row of an option of the odd parser."""
    found = sections(load(one("odd_parser"))[0])[0].rows
    return next(item for item in found if item.option == option)


@pytest.fixture
def page_text() -> str:
    """Render the page of the small parser."""
    return render(PAGE, load(PAGE))


@pytest.fixture
def generate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: Callable[..., None]
) -> Callable[..., int]:
    """Run the generator on the small parser with docs in the test directory."""
    monkeypatch.setattr(cli_reference, "DOCS", tmp_path)
    monkeypatch.setattr(cli_reference, "PAGES", (PAGE,))

    def run(*arguments: str) -> int:
        argv(*arguments)
        return cli_reference.main()

    return run


def test_rows_take_type_and_default_from_the_parser():
    assert sections(load(PAGE)[0])[0].rows == (
        Row("`--format`", "`text` or `json`", "`text`", "Output."),
        Row("`--run`", "path", "`runs/dev`", "Run directory."),
        Row("`source`", "list of strings", "", "Files to copy."),
        Row("`target`", "path", "", "Where to copy to."),
        Row("`-j`, `--jobs`", "integer", "`2`", "Workers of renamed-by-the-page copy."),
        Row("`--wait`", "float", "no wait", "Seconds to wait."),
        Row("`--tag`", "string, repeatable", "", "Tag to add \\| once each."),
        Row("`--force`", "flag", "", "Overwrite the target."),
        Row("`--token`", "string", "", "Token of the store. Required."),
        Row("`--home`", "string", "`~/store`", "Store directory."),
    )


def test_sections_follow_declaration_order_and_take_the_first_sentence():
    found = sections(load(PAGE)[0])
    assert [(section.command, section.sentence) for section in found] == [
        ("renamed-by-the-page copy", "Copy files with `--jobs` workers."),
        ("renamed-by-the-page list", "List files."),
    ]


def test_page_states_shared_options_once(page_text):
    assert page_text.startswith(
        "---\n# Generated by tools/maintenance/cli_reference.py. Do not edit.\n"
        'description: "Every command and option of tool: types and defaults."\n---\n\n'
        "# `tool`\n\n`tool` copies and lists files.\n\n"
        "## Shared options\n\nEvery `tool` subcommand accepts these options:\n\n"
        + TABLE
        + "| `--format` | `text` or `json` | `text` | Output. |\n"
        "| `--run` | path | `runs/dev` | Run directory. |\n\n"
        "## `tool copy`\n"
    )
    assert page_text.count("| `--run` |") == 1
    assert "| `source` | list of strings | | Files to copy. |" in page_text
    assert "--hidden" not in page_text


def test_subcommand_without_own_options_has_usage_and_no_table(page_text):
    assert page_text.endswith(
        "## `tool list`\n\nList files.\n\n"
        "```text\ntool list [-h] [--format {text,json}] [--run RUN]\n```\n\n"
        "`list` takes no files.\n"
    )


def test_usage_ignores_the_terminal(monkeypatch, page_text):
    monkeypatch.setenv("COLUMNS", "40")
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert render(PAGE, load(PAGE)) == page_text
    assert os.environ["COLUMNS"] == "40"
    assert "\n          --token TOKEN [--home HOME] source [source ...] [target]\n" in page_text


def test_usage_wraps_between_arguments_and_keeps_an_exclusive_group_whole():
    parser = argparse.ArgumentParser(prog="tool wrap")
    for index in range(7):
        parser.add_argument(f"--option-{index}", metavar="FILE")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--release", metavar="VERSION")
    group.add_argument("--release-manifest", metavar="FILE")

    (section,) = sections(parser)

    assert section.usage.splitlines() == [
        "tool wrap [-h] [--option-0 FILE] [--option-1 FILE] [--option-2 FILE] [--option-3 FILE]",
        "          [--option-4 FILE] [--option-5 FILE] [--option-6 FILE]",
        "          [--release VERSION | --release-manifest FILE]",
    ]


def test_parser_without_subcommands_has_one_options_section():
    parser = argparse.ArgumentParser(description="Serve.")
    parser.add_argument("--port", type=int, default=8000, help="TCP port (default: %(default)s)")
    assert render(PAGE, [parser]).endswith(
        "## Options\n\n```text\ntool [-h] [--port PORT]\n```\n\n"
        + TABLE
        + "| `--port` | integer | `8000` | TCP port. |\n"
    )


def test_rules_follow_the_table_of_their_subcommand(page_text):
    assert "| `--home` | string | `~/store` | Store directory. |\n\n`copy` needs a target.\n\n" in (
        page_text
    )


def test_empty_default_gives_way_to_the_default_in_the_help():
    assert row("`--label`") == Row("`--label`", "string, repeatable", "none", "Label.")
    assert row("`--journal`") == Row("`--journal`", "string", "beside the store", "Journal file.")


def test_stated_default_can_hold_parentheses():
    assert row("`--cache`") == Row("`--cache`", "string", "the host cache (HC)", "Cache directory.")


def test_long_choice_list_goes_below_the_table():
    assert row("`--until`") == Row(
        "`--until`",
        "string",
        "",
        "Last stage. Prints `--format json`.",
        "`--until` is one of `fetch`, `check`, `start`, `probe` and `serve`.",
    )
    page = one("odd_parser", rules=(("", "A rule."),))
    assert (
        "name. |\n\n`--until` is one of `fetch`, `check`, `start`, `probe` and `serve`.\n\nA"
        in (render(page, load(page)))
    )


def test_single_value_is_not_a_list():
    assert row("`--engine`").type == "string"


def test_custom_type_takes_its_return_type_or_its_metavar():
    assert row("`--wait`").type == "float"
    assert row("`--forward`").type == "`LOCAL:REMOTE`, repeatable"
    assert row("`--pair`").type == "list of `LOCAL:REMOTE`"


def test_option_and_its_choice_share_one_code_span():
    parser = load(one("odd_parser"))[0]
    assert sections(parser)[0].sentence == "Serve with `--format json` or `--format` later."


@pytest.mark.parametrize(
    ("option", "description"),
    [
        ("`--wait`", "`--until` is reached first."),
        ("`--limit`", "max_jobs of the store."),
        ("`--layout`", "cache.json of the engine."),
        ("`--mode`", "`auto` for a fitting build."),
        ("`--peer`", "narwhal-witness origin."),
        ("`--listen`", "http://host:port address of a listener."),
        ("`--name`", "Fleet name."),
        ("`--store`", "Read from `NARWHAL_STORE_PATH`."),
        ("`--place`", "Start a local fleet, or `ssh`."),
    ],
    ids=["option", "underscore", "dot", "choice", "command", "url", "word", "variable", "article"],
)
def test_description_starts_with_a_capital_unless_its_first_word_is_a_literal(option, description):
    assert row(option).description == description


def test_parser_is_built_without_narwhal_variables(monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_NAME", "from-this-machine")
    assert row("`--name`").default == "`default`"
    assert os.environ["NARWHAL_TEST_NAME"] == "from-this-machine"


def test_shared_options_name_the_subcommands_that_take_them():
    page = one("grouped_parser", only=("config", "go"))
    text = render(page, load(page))
    assert text.count("| `--format` | `text` or `json` | `text` | Output. |") == 2
    assert (
        "## Options\n\n```text\ntool [-h] [--format {text,json}] {config,go,skipped} ...\n```\n\n"
        + TABLE
        + "| `--format` | `text` or `json` | `text` | Output. |\n\n"
        "## Shared options\n\n`config check`, `config show` and `go` accept these options:\n\n"
    ) in text
    assert "## `tool config`\n" not in text
    assert "skipped`\n" not in text


def test_page_of_several_commands_has_one_section_for_each():
    page = Page(
        path="modules.md",
        title="Module commands",
        description="d",
        intro="i",
        commands=(
            Command(
                "python -m small",
                f"{HERE}:small_parser",
                intro="For the task, see the guide.",
                rules=(("", "`small` needs a store."), ("list", "`list` takes no files.")),
            ),
            Command("python -m odd", f"{HERE}:odd_parser", rules=(("", "A rule."),)),
        ),
    )
    text = render(page, load(page))
    assert text.startswith(
        '---\n# Generated by tools/maintenance/cli_reference.py. Do not edit.\ndescription: "d"\n'
        "---\n\n# Module commands\n\ni\n\n## `python -m small`\n\nFor the task, see the guide.\n\n"
        "`small` needs a store.\n\nEvery `python -m small` subcommand accepts these options:\n\n"
    )
    assert (
        "\n\n### `python -m small list`\n\nList files.\n\n```text\npython -m small list [" in text
    )
    assert (
        "`list` takes no files.\n\n## `python -m odd`\n\n"
        "Serve with `--format json` or `--format` later.\n\n```text\npython -m odd [-h]"
    ) in text
    assert text.endswith("\n\nA rule.\n")
    assert "## Options" not in text
    assert "## Shared options" not in text


def test_hand_written_sections_follow_the_generated_ones():
    page = command_page(
        "tool.md",
        Command("tool", f"{HERE}:small_parser"),
        description="d",
        intro="i",
        sections=(("Gates", "| Gate | Checks |\n| --- | --- |\n| `reach` | Health. |"),),
    )
    assert render(page, load(page)).endswith(
        "```\n\n## Gates\n\n| Gate | Checks |\n| --- | --- |\n| `reach` | Health. |\n"
    )


def test_main_writes_the_page(generate, tmp_path, capsys, page_text):
    assert generate() == 0
    assert (tmp_path / PAGE.path).read_text() == page_text
    assert capsys.readouterr().out == "docs/reference/cli/tool.md\n"


def test_main_refuses_backends_other_than_the_shipped_ones(generate, tmp_path, monkeypatch):
    from narwhal import backends

    monkeypatch.setattr(backends, "names", lambda: ["vllm"])
    with pytest.raises(SystemExit, match="installed engine backends are vllm, and pyproject"):
        generate()
    assert not (tmp_path / PAGE.path).exists()


def test_pages_cover_the_layout():
    assert sorted(Path(page.path).stem for page in cli_reference.PAGES) == [
        "deploy",
        "dev",
        "fleet",
        "modules",
        "narwhal",
        "narwhal-attest",
        "narwhal-check",
        "narwhal-engine",
        "narwhal-profile",
        "narwhal-serve",
        "narwhal-witness",
    ]


@pytest.mark.parametrize("page", cli_reference.PAGES, ids=lambda page: Path(page.path).stem)
def test_every_page_loads_and_renders_the_same_text_twice(page, monkeypatch):
    text = render(page, load(page))
    monkeypatch.setenv("COLUMNS", "60")
    monkeypatch.setenv("NARWHAL_FLEET_NAME", "from-this-machine")
    assert render(page, load(page)) == text
    assert text.startswith("---\n# Generated by")
    for command in page.commands:
        assert f"```text\n{command.name} " in text
        for name, _ in command.rules:
            assert not name or f"`{command.name} {name}`\n" in text


def test_root_help_lists_each_installed_command_with_its_first_sentence():
    from narwhal.command import build_parser

    inventory = (build_parser().epilog or "").split("Installed commands:\n", 1)[1]
    purposes = dict(line.strip().split(maxsplit=1) for line in inventory.splitlines())
    parsers = {
        command.name: load(page)[0]
        for page in cli_reference.PAGES
        for command in page.commands[:1]
        if command.name in INSTALLED and not command.subcommand
    }
    assert list(purposes) == list(INSTALLED)
    for name, purpose in purposes.items():
        assert (parsers[name].description or "").startswith(purpose + "."), name


@pytest.mark.parametrize("page", cli_reference.PAGES, ids=lambda page: Path(page.path).stem)
def test_every_link_within_a_page_names_one_of_its_headings(page):
    text = prose(render(page, load(page)))
    assert set(re.findall(r"\]\(#([^)]+)\)", text)) <= anchors(text)


@pytest.mark.parametrize("page", cli_reference.PAGES, ids=lambda page: page.path)
def test_the_committed_page_matches_what_the_parsers_render(page):
    committed = (cli_reference.DOCS / page.path).read_text(encoding="utf-8")

    assert committed == cli_reference.render(page, cli_reference.load(page))
