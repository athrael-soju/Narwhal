"""Tests for the generated chart files and reference layouts."""

from __future__ import annotations

import dataclasses

import pytest
import yaml

from narwhal.deployment.spec.fleet_resource import crd
from tools.maintenance import crd_schema, reference_layouts
from tools.maintenance.crd_schema import yaml_lines
from tools.maintenance.reference_layouts import BY_NAME, LAYOUTS

LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def test_the_committed_chart_files_match_what_their_source_renders(capsys):
    assert crd_schema.main(["--check"]) == 0, capsys.readouterr()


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
    """Missing group template in the test directory, set as the only generated chart file."""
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
