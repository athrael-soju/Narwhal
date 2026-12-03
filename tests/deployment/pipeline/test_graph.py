"""Test the stage graph rules, rerun expansion and documentation tables."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

from narwhal.deployment.pipeline.deploy_graph import CAPABILITIES, DEPLOY_GRAPH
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

DOCS = Path(__file__).resolve().parents[3] / "docs"

W = Scope("W", "workstation", "Once per run", single=True)
H = Scope("H", "host", "Once for each host")
G = Scope("G", "group", "Once for each group")
GROUP = Relation("group", "H", "G", "the host's group")


def stage(name: str, scope: str, after: tuple[str, ...] = (), **fields: object) -> Stage:
    """Build a stage with a placeholder section and page."""
    return Stage(name, scope, name.title(), f"page.md#{name}", after, **fields)


def fact(name: str, kind: str, scope: str, *reruns: Rerun, **fields: object) -> Fact:
    """Build a fact with placeholder change and digest texts."""
    return Fact(name, kind, scope, f"{name} change", f"{name} digest", reruns, **fields)


# a (W) -> b (H, produces made) -> c (G) -> d (W, produces seen)
BASE_STAGES = (
    stage("a", "W"),
    stage("b", "H", ("a",), produces=("made",)),
    stage("c", "G", ("b",)),
    stage("d", "W", ("c",), produces=("seen",)),
)
BASE_FACTS = (
    fact("knob", INPUT, "W", Rerun("a", onward=True)),
    fact("made", PRODUCT, "H", Rerun("c", via="group"), Rerun("d")),
    fact("seen", LIVE, "W", Rerun("d")),
)


def graph(
    stages: tuple[Stage, ...] = BASE_STAGES,
    facts: tuple[Fact, ...] = BASE_FACTS,
    relations: tuple[Relation, ...] = (GROUP,),
    scopes: tuple[Scope, ...] = (W, H, G),
) -> StageGraph:
    """Build the base graph with some parts replaced."""
    return StageGraph(scopes, relations, stages, facts)


def with_stage(index: int, **fields: object) -> tuple[Stage, ...]:
    """Copy the base stages with one stage changed."""
    return tuple(replace(s, **fields) if i == index else s for i, s in enumerate(BASE_STAGES))


def with_fact(index: int, **fields: object) -> tuple[Fact, ...]:
    """Copy the base facts with one fact changed."""
    return tuple(replace(f, **fields) if i == index else f for i, f in enumerate(BASE_FACTS))


def test_base_graph_is_valid():
    assert graph().order() == ("a", "b", "c", "d")


@pytest.mark.parametrize(
    ("parts", "match"),
    [
        pytest.param(
            {"relations": (Relation("r", "H", "Z", ""),)}, "unknown scope Z", id="relation-scope"
        ),
        pytest.param(
            {"relations": (GROUP, Relation("r", "H", "H", ""))}, "relation r must", id="self"
        ),
        pytest.param(
            {"relations": (GROUP, Relation("r", "H", "W", ""))}, "relation r must", id="to-single"
        ),
        pytest.param({"stages": with_stage(0, name="Bad")}, "stage name 'Bad'", id="stage-name"),
        pytest.param({"stages": with_stage(0, scope="Z")}, "unknown scope Z", id="stage-scope"),
        pytest.param({"stages": with_stage(2, after=("b", "b"))}, "stage c repeats", id="repeat"),
        pytest.param(
            {"stages": with_stage(2, concurrent=True, reusable=True)},
            "stage c is concurrent",
            id="concurrent-reusable",
        ),
        pytest.param(
            {"stages": with_stage(0, concurrent=True)}, "stage a is concurrent", id="single"
        ),
        pytest.param({"stages": with_stage(0, after=("d",))}, "runs after d", id="after-later"),
        pytest.param({"stages": with_stage(0, produces=("knob",))}, "produces knob", id="input"),
        pytest.param({"stages": with_stage(0, produces=("made",))}, "outside its scope", id="out"),
        pytest.param(
            {
                "stages": (*BASE_STAGES, stage("e", "H", ("b",), produces=("made",))),
            },
            "fact made has two producing stages",
            id="two-producers",
        ),
        pytest.param(
            {"stages": with_stage(3, reusable=True)}, "produces live fact seen", id="reusable-live"
        ),
        pytest.param({"facts": with_fact(0, name="Bad")}, "fact name 'Bad'", id="fact-name"),
        pytest.param({"facts": with_fact(0, kind="other")}, "fact knob kind", id="kind"),
        pytest.param({"facts": with_fact(0, scope="Z")}, "unknown scope Z", id="fact-scope"),
        pytest.param(
            {"facts": with_fact(0, scope="H", reruns=(Rerun("a"),))},
            "input knob must belong to a single scope",
            id="input-scope",
        ),
        pytest.param({"facts": with_fact(2, per_run=True)}, "fact seen is per run", id="per-run"),
        pytest.param(
            {"facts": (*BASE_FACTS, fact("lost", PRODUCT, "W", Rerun("d")))},
            "fact lost has no producing stage",
            id="no-producer",
        ),
        pytest.param({"facts": with_fact(0, reruns=())}, "knob reruns no stage", id="no-reruns"),
        pytest.param(
            {"facts": with_fact(0, reruns=(Rerun("z"),))}, "unknown stage z", id="unknown-stage"
        ),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("c", onward=True),))},
            "made reruns onward",
            id="onward-multiple",
        ),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("c", via="group", every=True),))},
            "for every instance and more",
            id="every-via",
        ),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("c", via="nope"),))},
            "unknown relation nope",
            id="relation",
        ),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("d", via="group"),))},
            "relation group does not lead from made to d",
            id="relation-target",
        ),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("b"),))},
            "made reruns b, which produces it, only for every",
            id="own-producer",
        ),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("a"),))},
            "made reruns a, which does not follow b",
            id="before-producer",
        ),
        pytest.param(
            {"facts": with_fact(0, reruns=(Rerun("a", onward=True), Rerun("c")))},
            "knob names a stage twice",
            id="twice",
        ),
        pytest.param({"stages": (*BASE_STAGES, BASE_STAGES[0])}, "every stage", id="unique"),
    ],
)
def test_graph_refuses_an_inconsistent_definition(parts, match):
    with pytest.raises(ValueError, match=match):
        graph(**parts)


def test_upstream_holds_every_stage_before_one_directly_or_through_another():
    assert graph().upstream("c") == {"a", "b"}


def test_downstream_lists_every_later_stage_in_order():
    assert graph().downstream("a") == ("b", "c", "d")


def test_producer_of_an_input_is_refused():
    with pytest.raises(ValueError, match="fact knob has no producing stage"):
        graph().producer("knob")


def test_onward_rerun_expands_to_every_stage_after_it():
    assert [rerun.stage for rerun in graph().reruns("knob")] == ["a", "b", "c", "d"]


def test_reruns_of_names_each_fact_that_reruns_a_stage():
    assert [found.name for found, _ in graph().reruns_of("d")] == ["knob", "made", "seen"]


@pytest.mark.parametrize(
    ("parts", "changed"),
    [
        pytest.param({"stages": with_stage(2, section="Other", page="x.md")}, False, id="page"),
        pytest.param({"facts": with_fact(1, change="other text")}, False, id="fact-text"),
        pytest.param({"stages": with_stage(2, capability="gpu")}, True, id="capability"),
        pytest.param({"stages": with_stage(2, after=("a", "b"))}, True, id="after"),
        pytest.param(
            {"facts": with_fact(1, reruns=(Rerun("c", every=True), Rerun("d")))}, True, id="rule"
        ),
    ],
)
def test_definition_changes_only_with_what_decides_the_stage_result(parts, changed):
    assert (graph(**parts).definition("c") != graph().definition("c")) is changed


def test_digest_changes_with_any_documented_field():
    assert graph(facts=with_fact(1, change="other")).digest() != graph().digest()


def test_document_lists_every_part_of_the_graph():
    document = graph().document()

    assert [found["name"] for found in document["stages"]] == ["a", "b", "c", "d"]
    assert document["facts"][1]["reruns"][0]["via"] == "group"


def rerun_cells(table: str) -> dict[str, str]:
    """Collect the Reruns cell of each row, by Change."""
    rows = [line.split(" | ") for line in table.splitlines() if line.endswith(" |")]
    return {row[0].removeprefix("| "): row[-1].removesuffix(" |") for row in rows}


def test_markdown_refuses_a_capability_without_a_description():
    with pytest.raises(ValueError, match="gpu"):
        graph(stages=with_stage(2, capability="gpu")).markdown({})


BURN = fact("burn", LIVE, "H", Rerun("e", every=True))


@pytest.mark.parametrize(
    ("facts", "change", "reruns"),
    [
        pytest.param(BASE_FACTS, "knob change", "`a` and every stage after it", id="onward"),
        pytest.param(
            BASE_FACTS, "made change", "`c` for the host's group; `d` on GPU hosts", id="relation"
        ),
        pytest.param(BASE_FACTS, "burn change", "`e` for every host", id="every"),
        pytest.param(
            (*BASE_FACTS[:2], fact("seen", LIVE, "W", Rerun("d", note="from a drain"))),
            "seen change",
            "`d` on GPU hosts from a drain",
            id="note",
        ),
    ],
)
def test_markdown_rerun_table_states_which_instances_rerun(facts, change, reruns):
    stages = (
        *BASE_STAGES[:3],
        replace(BASE_STAGES[3], capability="gpu"),
        stage("e", "H", ("d",), produces=("burn",)),
    )
    table = graph(stages=stages, facts=(*facts, BURN)).markdown({"gpu": "GPU hosts"})

    assert rerun_cells(table)[change] == reruns


@pytest.mark.parametrize(
    ("stages", "columns"),
    [
        pytest.param(BASE_STAGES, [], id="neither"),
        pytest.param(with_stage(2, concurrent=True), ["Concurrent"], id="concurrent"),
        pytest.param(with_stage(0, reusable=True), ["Reusable"], id="reusable"),
    ],
)
def test_markdown_shows_the_reusable_and_concurrent_columns_only_when_a_stage_uses_them(
    stages, columns
):
    header = graph(stages=stages).markdown({}).splitlines()[0]

    assert [name for name in ("Reusable", "Concurrent") if f" {name} |" in header] == columns


def test_markdown_says_reuse_leaves_out_a_per_run_input():
    facts = with_fact(0, per_run=True)
    table = graph(stages=with_stage(0, reusable=True), facts=facts).markdown({})

    assert "reuse from an earlier run leaves it out" in table


def test_deploy_graph_stage_table_in_the_deploy_guide_matches_the_graph():
    text = (DOCS / "Deploy.md").read_text()
    rows = re.findall(r"^\| `([a-z-]+)` \| [^|]+ \| ([^|]*) \|", text, re.MULTILINE)

    assert [name for name, _ in rows] == list(DEPLOY_GRAPH.order())
    assert {name: re.findall(r"`([a-z-]+)`", after) for name, after in rows} == {
        name: list(found.after) for name, found in DEPLOY_GRAPH.stages.items()
    }


def test_deploy_graph_describes_every_capability_it_uses():
    assert DEPLOY_GRAPH.markdown(CAPABILITIES).count("\n| `") == len(DEPLOY_GRAPH.stages)


def test_deploy_graph_reuses_only_profile_and_calibrate():
    assert {name for name, found in DEPLOY_GRAPH.stages.items() if found.reusable} == {
        "profile",
        "calibrate",
    }


@pytest.mark.parametrize(
    "name", ["transfer-measure", "fabric-edge", "preflight", "fabric-budget", "router-start"]
)
def test_deploy_graph_runs_the_stages_that_take_turns_one_instance_at_a_time(name):
    assert not DEPLOY_GRAPH.stages[name].concurrent


EVERY = set(DEPLOY_GRAPH.order())


@pytest.mark.parametrize(
    ("name", "stages"),
    [
        ("access", {"access"}),
        ("release", EVERY - {"access"}),
        ("topology", EVERY - {"access", "images", "model", "discover"}),
        ("slo", {"fleet-limits", "preflight", "router-start", "trial"}),
        ("trial", {"trial"}),
        ("launch", {"engine-check", "engine-start"}),
        ("cache_geometry", {"cache-groups", "fabric-budget", "fabric-edge"}),
        (
            "link",
            {"fabric-edge", "calibrate", "fleet-limits", "preflight", "router-start", "trial"},
        ),
        (
            "engine_contract",
            {"attest-capture", "finalize-fleet", "profile", "calibrate", "fleet-limits"}
            | {"preflight", "router-start", "trial"},
        ),
    ],
)
def test_deploy_graph_reruns_the_stages_its_rerun_table_lists(name, stages):
    assert {rerun.stage for rerun in DEPLOY_GRAPH.reruns(name)} == stages


def test_deploy_graph_reruns_attest_capture_for_every_engine_when_a_contract_changes():
    rule = next(r for r in DEPLOY_GRAPH.reruns("engine_contract") if r.stage == "attest-capture")

    assert rule.every
