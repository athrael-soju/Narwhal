"""Test the `make generate` tools and their committed output."""

from __future__ import annotations

import dataclasses

import pytest
import yaml

from narwhal.deployment.spec.fleet_resource import crd
from tools.maintenance import crd_schema, fleet_reference_doc, reference_layouts, stage_graph_doc
from tools.maintenance.crd_schema import yaml_lines
from tools.maintenance.reference_layouts import BY_NAME, LAYOUTS

LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@pytest.mark.parametrize(
    "generator",
    [crd_schema, fleet_reference_doc, stage_graph_doc],
    ids=["chart-files", "fleet-reference", "stage-tables"],
)
def test_the_committed_files_match_what_their_sources_render(generator, capsys):
    assert generator.main(["--check"]) == 0, capsys.readouterr()


@pytest.mark.parametrize("layout", LAYOUTS, ids=[layout.name for layout in LAYOUTS])
def test_the_committed_reference_layout_matches_what_its_source_renders(layout):
    for name, text in reference_layouts.texts(layout).items():
        assert (reference_layouts.DIRECTORY / layout.name / name).read_text() == text


def test_yaml_lines_writes_yaml_that_reads_back_as_the_document():
    document = {
        "plain": "text",
        "on": True,
        "No": False,
        "1st": 1,
        "a: b": "#comment",
        "empty": {},
        "none": [],
        "list": [{"x-kubernetes-key": "v", "n": [1, [2, 3]]}, "quoted 'yes'", ["inner"]],
    }

    assert yaml.safe_load("\n".join(yaml_lines(document))) == document


def test_the_crd_template_reads_back_as_the_fleet_resource_crd():
    assert yaml.load(crd_schema.crd_template(), Loader=LOADER) == crd.crd()


@pytest.mark.parametrize("value", [1.5, None])
def test_yaml_lines_rejects_a_value_without_a_yaml_form(value):
    with pytest.raises(TypeError, match=repr(value)):
        yaml_lines({"key": value})


@pytest.fixture
def group_file(monkeypatch, tmp_path):
    """Point `crd_schema` at one `_group.tpl` under `tmp_path`."""
    path = tmp_path / "templates" / "_group.tpl"
    monkeypatch.setattr(crd_schema, "ROOT", tmp_path)
    monkeypatch.setattr(crd_schema, "FILES", {path: crd_schema.group_template})
    return path


def test_crd_schema_check_names_a_missing_or_stale_file(group_file, capsys):
    assert crd_schema.main(["--check"]) == 1
    group_file.parent.mkdir()
    group_file.write_text("stale")
    assert crd_schema.main(["--check"]) == 1

    assert capsys.readouterr().err.count("templates/_group.tpl") == 2
    assert group_file.read_text() == "stale"


def test_crd_schema_writes_each_stale_file(group_file):
    assert crd_schema.main([]) == 0

    assert group_file.read_text() == crd_schema.group_template()
    assert crd_schema.main(["--check"]) == 0


BLOCKS = [
    (fleet_reference_doc.render, fleet_reference_doc.BEGIN, fleet_reference_doc.END),
    (
        fleet_reference_doc.render_mapping,
        fleet_reference_doc.MAPPING_BEGIN,
        fleet_reference_doc.MAPPING_END,
    ),
]


@pytest.mark.parametrize(("render", "begin", "end"), BLOCKS, ids=["fields", "mapping"])
def test_fleet_reference_render_replaces_only_the_generated_block(render, begin, end):
    text = f"# Page\n\n{begin}\nold table\n{end}\n\nAfter.\n"

    rendered = render(text)

    head, body = rendered.split(f"{begin}\n\n")
    assert head == "# Page\n\n"
    assert body.endswith(f"|\n\n{end}\n\nAfter.\n")
    assert "| `" in body
    assert "old table" not in body


@pytest.mark.parametrize(("render", "begin", "end"), BLOCKS, ids=["fields", "mapping"])
@pytest.mark.parametrize(
    ("layout", "match"),
    [
        ("text", "needs one block"),
        ("{begin}{begin}{end}", "needs one block"),
        ("{begin}", "no end"),
    ],
    ids=["no-block", "two-blocks", "no-end"],
)
def test_fleet_reference_render_rejects_a_page_without_one_closed_block(
    render, begin, end, layout, match
):
    with pytest.raises(ValueError, match=match):
        render(layout.format(begin=begin, end=end))


@pytest.fixture
def pages(monkeypatch, tmp_path):
    """Point `fleet_reference_doc` at pages with empty generated blocks."""
    copies = []
    for name, begin, end in (("PAGE", *BLOCKS[0][1:]), ("MAPPING_PAGE", *BLOCKS[1][1:])):
        page = tmp_path / f"{name}.md"
        page.write_text(f"intro\n{begin}\n{end}\n")
        monkeypatch.setattr(fleet_reference_doc, name, page)
        copies.append(page)
    monkeypatch.setattr(fleet_reference_doc, "ROOT", tmp_path)
    return copies


def test_fleet_reference_check_names_each_stale_page_and_changes_nothing(pages, capsys):
    assert fleet_reference_doc.main(["--check"]) == 1

    out = capsys.readouterr().out
    assert "PAGE.md" in out
    assert "MAPPING_PAGE.md" in out
    assert pages[0].read_text().startswith("intro\n<!--")


def test_fleet_reference_writes_each_stale_page(pages):
    assert fleet_reference_doc.main([]) == 0

    assert "| `spec." in pages[0].read_text()
    assert "| `.env` variable |" in pages[1].read_text()
    assert fleet_reference_doc.main(["--check"]) == 0


@pytest.fixture
def dev_page(monkeypatch, tmp_path):
    """Point `stage_graph_doc` at a page with the empty `Dev.md` blocks."""
    blocks = stage_graph_doc.PAGES[stage_graph_doc.ROOT / "docs/cli/Dev.md"]
    page = tmp_path / "Dev.md"
    page.write_text("".join(f"{block.begin}\n{stage_graph_doc.END}\n" for block in blocks))
    monkeypatch.setattr(stage_graph_doc, "PAGES", {page: blocks})
    return page


def test_stage_graph_check_names_a_stale_page(dev_page, capsys):
    assert stage_graph_doc.main(["--check"]) == 1

    assert str(dev_page) in capsys.readouterr().out


def test_stage_graph_writes_the_tables_of_each_block(dev_page):
    assert stage_graph_doc.main([]) == 0

    assert dev_page.read_text().count("| ") > 2
    assert stage_graph_doc.main(["--check"]) == 0


@pytest.mark.parametrize(
    ("text", "match"),
    [("no block\n", "needs one block"), ("{begin}\nno end\n", "no end marker")],
    ids=["no-block", "no-end"],
)
def test_stage_graph_render_rejects_a_page_without_its_closed_blocks(dev_page, text, match):
    begin = stage_graph_doc.PAGES[dev_page][0].begin

    with pytest.raises(ValueError, match=match):
        stage_graph_doc.render(dev_page, text.format(begin=begin))


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"spec.name": "b"}, {"spec": {"name": "b", "list": [{"x": 1}, {"x": 2}]}}),
        ({"spec.list[1].x": 9}, {"spec": {"name": "a", "list": [{"x": 1}, {"x": 9}]}}),
    ],
    ids=["key", "list-index"],
)
def test_replace_sets_each_dotted_path_in_a_copy(settings, expected):
    item = {"spec": {"name": "a", "list": [{"x": 1}, {"x": 2}]}}

    assert reference_layouts.replace(item, settings) == expected
    assert item["spec"]["name"] == "a"


def test_fleet_text_rejects_a_layout_whose_engines_discover_places_elsewhere():
    layout = dataclasses.replace(BY_NAME["ssh"], engines=(0, 0))

    with pytest.raises(ValueError, match="ssh"):
        reference_layouts.fleet_text(layout)


def test_initialize_rejects_a_kubernetes_layout():
    with pytest.raises(ValueError, match="kubernetes"):
        reference_layouts.initialize(BY_NAME["kubernetes"])
