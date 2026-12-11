"""Tests for stage graph validation, rerun rules and the deploy graph."""

from __future__ import annotations

from dataclasses import replace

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

W = Scope("W", "workstation", "Once per run", single=True)
H = Scope("H", "host", "Once for each host")
G = Scope("G", "group", "Once for each group")
GROUP = Relation("group", "H", "G", "the host's group")


def stage(name: str, scope: str, after: tuple[str, ...] = (), **fields: object) -> Stage:
    """Stage with a title and page derived from its name."""
    return Stage(name, scope, name.title(), f"page.md#{name}", after, **fields)


def fact(name: str, kind: str, scope: str, *reruns: Rerun, **fields: object) -> Fact:
    """Fact with a change and digest text derived from its name."""
    return Fact(name, kind, scope, f"{name} change", f"{name} digest", reruns, **fields)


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
    """Stage graph of the base stages and facts, or of the replacements given."""
    return StageGraph(scopes, relations, stages, facts)


def with_stage(index: int, **fields: object) -> tuple[Stage, ...]:
    """Base stages with the fields of one stage replaced."""
    return tuple(replace(s, **fields) if i == index else s for i, s in enumerate(BASE_STAGES))


def with_fact(index: int, **fields: object) -> tuple[Fact, ...]:
    """Base facts with the fields of one fact replaced."""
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
        pytest.param(
            {"facts": with_fact(0, reruns=(Rerun("a", besides=("b",)),))},
            "knob leaves out stages that do not follow a",
            id="besides-without-onward",
        ),
        pytest.param(
            {"facts": with_fact(0, reruns=(Rerun("b", onward=True, besides=("a",)),))},
            "knob leaves out stages that do not follow b",
            id="besides-before",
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


def test_onward_rerun_leaves_out_the_stages_it_names():
    found = graph(facts=with_fact(0, reruns=(Rerun("a", onward=True, besides=("c",)),)))
    assert [rerun.stage for rerun in found.reruns("knob")] == ["a", "b", "d"]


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


def test_deploy_graph_describes_every_capability_it_uses():
    used = {found.capability for found in DEPLOY_GRAPH.stages.values() if found.capability}

    assert used <= set(CAPABILITIES)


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
        ("release", EVERY - {"access", "profile", "calibrate"}),
        ("profiling", {"profile", "fleet-limits", "preflight", "router-start", "trial"}),
        ("profile_method", {"profile", "fleet-limits", "preflight", "router-start", "trial"}),
        ("calibration_method", {"calibrate", "fleet-limits", "preflight", "router-start", "trial"}),
        ("topology", EVERY - {"access", "images", "model", "discover"}),
        ("slo", {"fleet-limits", "preflight", "router-start", "trial"}),
        ("trial", {"trial"}),
        ("launch", {"engine-check", "engine-start"}),
        ("role_files", {"roles"}),
        ("container_mounts", {"witness-start", "sidecar-start", "router-start"}),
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


def test_the_roles_stage_records_the_role_files_that_a_live_check_finds_on_the_host():
    assert DEPLOY_GRAPH.stages["roles"].produces == ("role_files",)
    assert DEPLOY_GRAPH.facts["role_files"].kind == LIVE


def test_deploy_graph_reruns_attest_capture_for_every_engine_when_a_contract_changes():
    rule = next(r for r in DEPLOY_GRAPH.reruns("engine_contract") if r.stage == "attest-capture")

    assert rule.every
