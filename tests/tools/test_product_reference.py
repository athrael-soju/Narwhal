"""Tests for the stage, engine backend and command result reference pages."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from narwhal import backends, command_results, contracts
from narwhal.backends import EngineBackend
from narwhal.contracts import Contract
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.pipeline.commands import STAGE_LIMITS
from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH, MODEL_FETCH
from narwhal.deployment.pipeline.graph import (
    INPUT,
    LIVE,
    PRODUCT,
    Fact,
    Relation,
    Rerun,
    Scope,
    Stage,
    StageGraph,
)
from narwhal.dev.graph import DIRECT_GRAPH, LAUNCHED_GRAPH
from tools.maintenance import product_reference
from tools.maintenance import product_reference_pages as text
from tools.maintenance.product_reference import (
    backend_tables,
    contract_table,
    example_result,
    render,
    rerun_table,
    result_fields,
    sample_result,
    stage_table,
    target_table,
)

GRAPHS = {
    "ssh": DEPLOY_GRAPH,
    "kubernetes": KUBERNETES_GRAPH,
    "launched": LAUNCHED_GRAPH,
    "direct": DIRECT_GRAPH,
}
# EngineBackend fields that describe how the router talks to an engine, not what it supports.
UNSHOWN_FIELDS = {"dialect", "identity", "metrics", "fabric", "icon"}


@pytest.fixture
def graph() -> StageGraph:
    """Graph of one run scope and one host scope with four stages and four facts."""
    return StageGraph(
        (
            Scope("W", "workstation", "Once per run", single=True),
            Scope("H", "host", "Once for each host"),
            Scope("G", "group", "Once for each group"),
        ),
        (Relation("group", "H", "G", "the host's group"),),
        (
            Stage("fetch", "W", "", "", capability=MODEL_FETCH),
            Stage("pull", "H", "", "", ("fetch",), ("image", "score"), concurrent=True),
            Stage("budget", "G", "", "", ("pull",)),
            Stage("measure", "W", "", "", ("budget",), reusable=True),
        ),
        (
            Fact(
                "release",
                INPUT,
                "W",
                "Release",
                "The version",
                (Rerun("fetch"), Rerun("pull", onward=True)),
                per_run=True,
            ),
            Fact(
                "image",
                LIVE,
                "H",
                "Image removed",
                "The image ID",
                (Rerun("pull"), Rerun("budget", via="group"), Rerun("measure", note="from idle")),
            ),
            Fact("score", PRODUCT, "H", "Score", "The score", (Rerun("pull", every=True),)),
        ),
    )


@pytest.fixture
def toy() -> EngineBackend:
    """llama.cpp backend renamed toy, with a tested image and a launch default."""
    return dataclasses.replace(
        backends.load("llamacpp"),
        name="toy",
        label="Toy",
        tested_image="toy:1@sha256:00",
        launch_defaults=(("TOY_A", "1"), ("TOY_B", "2")),
        context_shortfall=3,
    )


@pytest.fixture
def generate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: Callable[..., None]
) -> Callable[..., int]:
    """Run the generator with docs in the test directory."""
    monkeypatch.setattr(product_reference, "DOCS", tmp_path)

    def run(*arguments: str) -> int:
        argv(*arguments)
        return product_reference.main()

    return run


def test_stage_table_has_a_row_for_each_stage_in_run_order(graph):
    assert stage_table(graph, {"fetch": 60.0, "pull": 1800.5}) == (
        "| Stage | Runs | After | Produces | Reusable | Concurrent | Default limit (s) |\n"
        "| --- | --- | --- | --- | --- | --- | :---: |\n"
        "| `fetch` | Once per run. Only for runs with a model source. | | | No | No | 60 |\n"
        "| `pull` | Once for each host. | `fetch` | `image`, `score` | No | Yes | 1800.5 |\n"
        "| `budget` | Once for each group. | `pull` | | No | No | |\n"
        "| `measure` | Once per run. | `budget` | | Yes | No | |"
    )


def test_stage_table_leaves_out_columns_that_no_stage_uses():
    plain = StageGraph(
        (Scope("W", "run", "Once per run", single=True),),
        (),
        (Stage("package", "W", "", ""),),
        (Fact("instance", INPUT, "W", "Instance", "The file", (Rerun("package"),)),),
    )
    assert stage_table(plain).splitlines()[:2] == [
        "| Stage | Runs | After | Produces |",
        "| --- | --- | --- | --- |",
    ]


def test_rerun_table_groups_stages_by_instance_and_keeps_notes_apart(graph):
    assert rerun_table(graph).splitlines()[2:] == [
        "| `release` | input | Release | The version. It identifies the run, so reuse from an "
        "earlier run leaves it out. | `fetch`; `pull` and every stage after it |",
        "| `image` | live | Image removed | The image ID. | `pull` for that host; `budget` for "
        "the host's group; `measure` from idle |",
        "| `score` | product | Score | The score. | `pull` for every host |",
    ]


def test_backend_tables_mark_what_each_backend_supports(toy):
    tables = "\n\n".join(backend_tables([toy, backends.load("vllm")]))
    assert "| Capability | Description | `toy` | `vllm` |\n" in tables
    assert "| Direct start | Starts the engine binary on the workstation" in tables
    assert '`"start": "direct"`. | Yes | No |\n' in tables
    assert "| Cache capture | Captures the cache layout of a serving engine. | No | Yes |" in tables
    assert "| `slot-file` | `toy` | Yes | sequential, staged | router |" in tables
    assert (
        "| `toy` | Toy | `slot-file` | 3 | | `toy:1@sha256:00` | `TOY_A=1`<br>`TOY_B=2` |" in tables
    )
    assert "| --- | --- | --- | :---: | :---: | --- | --- |" in tables


def test_role_model_table_has_a_row_for_each_role_model():
    tables = backend_tables([backends.load("sglang")])
    roles = tables[tables.index("## Role models") + 1]
    assert roles.splitlines()[2:] == [
        "| `fixed` | Roles fixed when the engines launch. |",
        "| `router` | Roles assigned by the router with no change on the engine. |",
        "| `engine` | Roles held by the engines, with the producer generations seen by each "
        "consumer. |",
    ]
    assert (
        "| `mooncake` | `sglang` | Yes | concurrent | engine, idle engines only |"
        in (tables[tables.index("## Connectors") + 1])
    )


def test_media_types_table_lists_the_tested_media_of_each_backend():
    tables = backend_tables([backends.load("sglang"), backends.load("vllm")])
    media = tables[tables.index("## Media types") + 2]
    assert media.splitlines()[2:] == ["| `sglang` | None |", "| `vllm` | Images |"]
    parts = tables[tables.index("## Media types") + 4]
    assert "| Images | `image_url`, `input_image` and `image_pil` |" in parts


def test_contract_table_lists_versions_and_reference_pages():
    found = {"b": Contract("narwhal.b", 3, (1, 2)), "a": Contract("narwhal.a")}
    homes = {"a": ("A page", "a.md"), "b": ("This page", "#b")}
    assert contract_table(found, homes) == (
        "| Contract | Schema | Writes | Reads | Reference |\n"
        "| --- | --- | :---: | :---: | --- |\n"
        "| `a` | `narwhal.a` | 1 | 1 | [A page](a.md) |\n"
        "| `b` | `narwhal.b` | 3 | 1, 2, 3 | [This page](#b) |"
    )
    with pytest.raises(ValueError, match="contracts without a reference page: b"):
        contract_table(found, {"a": homes["a"]})


def test_result_fields_name_list_item_keys():
    document = {"schema": "s", "data": {}, "errors": [{"code": "c", "context": {}}], "rows": []}
    assert result_fields(document) == {
        "schema": "string",
        "data": "object",
        "errors": "array",
        "errors[].code": "string",
        "errors[].context": "object",
        "rows": "array",
    }


def test_every_command_result_field_has_a_description():
    document = sample_result()
    assert document["schema"] == contracts.CONTRACTS[contracts.COMMAND_RESULT].schema
    assert set(result_fields(document)) == set(text.RESULT_FIELDS)


def test_example_result_is_what_the_command_prints(capfd):
    document = example_result()
    assert capfd.readouterr() == ("", "")
    assert document["command"] == text.EXAMPLE_COMMAND
    assert document["status"] == "invalid_input"
    assert document["exit_code"] == command_results.EXIT_CODES["invalid_input"]
    assert [error["code"] for error in document["errors"]] == ["input_missing"]
    page = render(text.COMMAND_RESULTS.path)
    assert " ".join([text.EXAMPLE_COMMAND, *text.EXAMPLE_ARGUMENTS]) in page
    assert page.index('"status": "invalid_input"') < page.index("## Result document")


def test_every_status_has_a_meaning():
    assert list(text.STATUSES) == list(command_results.EXIT_CODES)


def test_every_contract_has_a_reference_page():
    assert set(text.CONTRACT_HOMES) == set(contracts.CONTRACTS)
    pages = Path(product_reference.DOCS / "reference" / "files")
    for title, link in text.CONTRACT_HOMES.values():
        if not link.startswith("#"):
            assert (pages / link).resolve().is_file(), link
        assert title


@pytest.mark.parametrize("name", GRAPHS)
def test_stage_page_shows_every_stage_and_fact_of_each_graph(name):
    page = render(text.STAGES.path)
    graph = GRAPHS[name]
    section = {
        "ssh": "## SSH hosts",
        "kubernetes": "## Kubernetes",
        "launched": f"### {text.LOCAL_LAUNCHED}",
        "direct": f"### {text.LOCAL_DIRECT}",
    }[name]
    body = page.split(section, 1)[1]
    following = [heading for heading in ("\n## ", "\n### ") if heading in body]
    for heading in following:
        body = body.split(heading, 1)[0]
    for stage in graph.order():
        assert f"\n| `{stage}` | Once" in body, stage
    for fact in graph.facts:
        assert f"\n| `{fact}` | {graph.facts[fact].kind} |" in body, fact


def test_stage_page_links_each_target_to_its_section():
    page = render(text.STAGES.path)
    table = target_table()
    assert page.index(table) < page.index("\n## ")
    for heading in (
        text.SSH_HEADING,
        text.KUBERNETES_HEADING,
        text.LOCAL_DIRECT,
        text.LOCAL_LAUNCHED,
    ):
        anchor = "#" + heading.lower().replace(" ", "-")
        assert f"| [{heading}]({anchor}) |" in table
        assert f"# {heading}\n" in page


def test_stage_page_shows_every_stage_time_limit():
    page = render(text.STAGES.path)
    for stage, seconds in STAGE_LIMITS.items():
        shown = (
            f" | {seconds:g} |\n" if stage in DEPLOY_GRAPH.stages else f"`{stage}` ({seconds:g} s)"
        )
        assert shown in page, stage


def test_backend_page_shows_every_backend_and_field():
    page = render(text.BACKENDS.path)
    for name in backends.names():
        assert f" `{name}` |" in page
    shown = {
        "name",
        "label",
        "connectors",
        "default_connector",
        "kv_events",
        "launcher",
        "role_switch",
        "direct",
        "context_shortfall",
        "decode_repeats",
        "tested_image",
        "launch_defaults",
        "api_key_reason",
        "media_domains",
    }
    assert {field.name for field in dataclasses.fields(EngineBackend)} == shown | UNSHOWN_FIELDS
    for kind in product_reference.launcher_interfaces():
        label = product_reference._interface(kind)[0]
        assert f"\n| {label} | " in page, kind.__name__


def test_cache_events_follow_the_decoder():
    assert {
        name: product_reference.publishes_cache_events(backends.load(name))
        for name in backends.names()
    } == {"llamacpp": False, "sglang": True, "trtllm": False, "vllm": True}


def test_interface_without_the_docstring_form_is_refused():
    class Odd:
        """Interface of something."""

    with pytest.raises(ValueError, match="Odd docstring must start with"):
        product_reference._interface(Odd)


@pytest.mark.parametrize("path", product_reference.PAGES)
def test_every_page_renders_the_same_text_twice(path, monkeypatch):
    first = render(path)
    monkeypatch.setenv("NARWHAL_STAGE_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("NARWHAL_ENGINE_BACKEND", "sglang")
    monkeypatch.chdir(Path(__file__).parent)
    assert render(path) == first
    assert first.startswith(
        "---\n# Generated by tools/maintenance/product_reference.py. Do not edit.\n"
    )
    assert str(Path.home()) not in first


def test_main_writes_every_page(generate, tmp_path, capsys):
    assert generate() == 0
    for path in product_reference.PAGES:
        assert (tmp_path / path).read_text() == render(path)
    assert capsys.readouterr().out == "".join(f"docs/{path}\n" for path in product_reference.PAGES)


def test_main_refuses_backends_other_than_the_shipped_ones(generate, tmp_path, monkeypatch):
    monkeypatch.setattr(backends, "names", lambda: ["vllm"])
    with pytest.raises(SystemExit, match="installed engine backends are vllm, and pyproject"):
        generate()


def test_pages_cover_the_layout():
    assert sorted(product_reference.PAGES) == [
        "reference/backends.md",
        "reference/files/command-results.md",
        "reference/stages.md",
    ]


@pytest.mark.parametrize("path", product_reference.PAGES)
def test_the_committed_page_matches_what_the_code_renders(path):
    committed = (product_reference.DOCS / path).read_text(encoding="utf-8")

    assert committed == render(path)
