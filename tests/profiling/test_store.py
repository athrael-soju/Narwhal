"""Test profile store loading, writing, role-mix selection and measurement evidence."""

from __future__ import annotations

import json

import pytest

from narwhal.files import digest
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore, measured_evidence
from narwhal.types import Role

from .conftest import colocated, measured, store_document


def test_a_missing_store_file_loads_empty(tmp_path):
    store = ProfileStore(tmp_path / "absent.json")
    assert len(store) == 0
    assert store.get("e0") is None


def test_a_store_loads_each_row_by_engine(write_store):
    store = ProfileStore(write_store(measured("e0"), measured("e1", ttft_c=0.02)))
    assert len(store) == 2
    assert store.get("e1") == Profile(**measured("e1", ttft_c=0.02))


@pytest.mark.parametrize(
    ("document", "subject"),
    [
        (store_document(extra=1), "unknown profile-store field"),
        (store_document() | {"profiles": {}}, "profiles list"),
        (store_document("e0"), "row 0 must be an object"),
        (store_document({"iid": 3}), "row 0: iid"),
        (store_document(measured() | {"speed": 1}), "profile e0: unknown profile field"),
        (store_document({"iid": "e0", "ttft_a": 0}), "missing profile field.*tpot_slope"),
        (store_document(measured(tpot_slope=-1.0)), "profile e0: tpot_slope"),
        (store_document(measured(), measured()), "duplicate profile id 'e0'"),
        (
            store_document(*[colocated("e0", "g0", 1, 1, "decode")] * 2),
            "duplicate profile role mix",
        ),
        (
            store_document(
                colocated("e0", "g0", 1, 1, "decode"), colocated("e0", "g1", 1, 1, "prefill")
            ),
            "conflicting shared-device groups",
        ),
    ],
    ids=[
        "top-field",
        "rows",
        "row-type",
        "iid",
        "row-field",
        "missing",
        "value",
        "duplicate",
        "duplicate-mix",
        "groups",
    ],
)
def test_loading_rejects_an_invalid_store_and_names_the_failure(tmp_path, document, subject):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match=subject):
        ProfileStore(path)


def test_a_row_error_names_the_store_file(write_store):
    path = write_store(measured(tpot_slope=-1.0))
    with pytest.raises(ValueError, match=rf"^{path}: profile e0"):
        ProfileStore(path)


def test_loading_rejects_a_non_finite_constant(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(store_document(measured())).replace("0.01,", "NaN,", 1))
    with pytest.raises(ValueError, match="NaN"):
        ProfileStore(path)


def test_loading_rejects_another_schema(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({"schema": "narwhal.fleet", "schema_version": 1, "profiles": []}))
    with pytest.raises(ValueError, match="profiles"):
        ProfileStore(path)


def test_put_writes_a_store_that_loads_back(tmp_path):
    path = tmp_path / "out" / "profiles.json"
    store = ProfileStore(path, load=False)
    for row in (measured("e1"), measured("e0"), colocated("e2", "g0", 1, 1, "decode")):
        store.put(Profile(**row))

    document = json.loads(path.read_text())

    assert (document["schema"], [row["iid"] for row in document["profiles"]]) == (
        "narwhal.profiles",
        ["e0", "e1", "e2"],
    )
    assert set(ProfileStore(path).all_profiles()) == set(store.all_profiles())


def test_put_replaces_an_engine_row(tmp_path):
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    store.put(Profile(**measured()))
    store.put(Profile(**measured(ttft_c=0.5)))
    assert ProfileStore(store.path).get("e0").ttft_c == 0.5


def test_put_rejects_an_invalid_profile_and_names_the_store(tmp_path):
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    profile = Profile(**measured())
    object.__setattr__(profile, "ttft_a", -1.0)
    with pytest.raises(ValueError, match=r"profiles\.json: profile e0: ttft_a"):
        store.put(profile)
    assert not store.path.exists()


@pytest.fixture
def mixed(write_store) -> ProfileStore:
    """Store with three role-mix rows of e0, one of e1 and a plain e2."""
    return ProfileStore(
        write_store(
            colocated("e0", "g0", 1, 1, "decode", ttft_c=0.1),
            colocated("e0", "g0", 1, 1, "prefill", ttft_c=0.2),
            colocated("e0", "g0", 2, 1, "prefill", ttft_c=0.3),
            colocated("e1", "g0", 1, 1, "prefill", ttft_c=0.4),
            measured("e2"),
        )
    )


def test_get_selects_the_variant_for_a_role_mix_and_role(mixed):
    assert mixed.get("e0", role_mix=(1, 1), role=Role.PREFILL).ttft_c == 0.2
    assert mixed.get("e0", role_mix=(2, 1), role=Role.PREFILL).ttft_c == 0.3
    assert mixed.get("e0", role_mix=(0, 2), role=Role.DECODE) is None


@pytest.mark.parametrize(
    "selection", [{}, {"role_mix": (1, 1)}, {"role": Role.DECODE}], ids=["none", "mix", "role"]
)
def test_get_of_a_role_mix_engine_needs_both_a_mix_and_a_role(mixed, selection):
    assert mixed.get("e0", **selection) is None


def test_bound_role_mix_selects_the_live_variant(mixed):
    mixed.bind_role_mix({"e2": "g1"}, lambda group: (1, 1), lambda iid: Role.DECODE)
    assert mixed.get("e0").ttft_c == 0.1
    assert mixed.get("e2") == Profile(**measured("e2"))


def test_profiles_for_split_returns_each_engine_for_a_measured_mix(mixed):
    rows = mixed.profiles_for_split(
        ["e0", "e1", "e0"], 1, 1, {"e0": Role.DECODE, "e1": Role.PREFILL}
    )
    assert [row.ttft_c for row in rows] == [0.1, 0.4]


@pytest.mark.parametrize(
    ("iids", "mix"),
    [(["e0", "e1"], (2, 1)), (["e0", "e2"], (1, 1))],
    ids=["unmeasured-mix", "two-groups"],
)
def test_profiles_for_split_is_empty_without_a_row_for_every_engine(mixed, iids, mix):
    mixed.bind_role_mix({"e2": "g1"}, lambda group: mix)
    assert mixed.profiles_for_split(iids, *mix, {"e0": Role.PREFILL, "e1": Role.PREFILL}) == ()


def test_profiles_for_engine_and_length_count_role_mix_variants(mixed):
    assert len(mixed.profiles_for_engine("e0")) == 3
    assert len(mixed) == 3


def test_engine_set_diff_returns_missing_and_extra_engines(mixed):
    assert mixed.engine_set_diff(["e0", "e3"]) == (["e3"], ["e1", "e2"])


def test_adopt_takes_the_other_store_rows_and_keeps_bindings(mixed, write_store, tmp_path):
    mixed.bind_role_mix({}, lambda group: (1, 1), lambda iid: Role.PREFILL)
    other = ProfileStore(
        write_store(
            colocated("e0", "g0", 1, 1, "prefill", ttft_c=0.9), path=tmp_path / "other.json"
        )
    )

    mixed.adopt(other)

    assert mixed.get("e0").ttft_c == 0.9
    assert mixed.get("e2") is None


@pytest.fixture
def pair(write_store) -> ProfileStore:
    """Store of e0 and e1 with decode intercepts 0.01 and 0.03."""
    return ProfileStore(write_store(measured("e0"), measured("e1", tpot_intercept=0.03)))


def test_mean_figures_average_the_selected_engines(pair):
    e0, e1 = pair.get("e0"), pair.get("e1")
    assert pair.mean_token_interval(1000, 2) == pytest.approx(
        (e0.token_interval(1000, 2) + e1.token_interval(1000, 2)) / 2
    )
    assert pair.mean_max_tokens(0.05, iids=["e1"]) == pytest.approx(e1.max_tokens(0.05))
    assert pair.mean_decode_rps(0.1, 1000, 100, correction=1.5) == pytest.approx(
        (
            e0.decode_rps(0.1, 1000, 100, correction=1.5)
            + e1.decode_rps(0.1, 1000, 100, correction=1.5)
        )
        / 2
    )


def test_mean_figures_are_none_without_a_selected_profile(pair):
    assert pair.mean_token_interval(1000, iids=["e9"]) is None
    assert pair.mean_max_tokens(0.05, iids=[]) is None
    assert pair.mean_decode_rps(0.1, 1000, 100, iids=["e9"]) is None


def test_covers_decode_requires_every_selected_profile(pair):
    assert pair.covers_decode(32, 50_000)
    assert not pair.covers_decode(33, 100)
    assert not pair.covers_decode(1, 1, iids=["e9"])


def write_json(path, document) -> str:
    """Write `document` to `path` as JSON and hash the file."""
    path.write_text(json.dumps(document))
    return digest(path)


def test_measured_evidence_reads_each_engine_of_a_sidecar(tmp_path):
    samples = tmp_path / "profiles.samples.json"
    write_json(samples, {"engines": {"e0": {"profile": 1}, "e1": "invalid"}})
    assert measured_evidence(samples) == ({"e0": [{"profile": 1}]}, [])


def test_measured_evidence_reads_merged_sources_in_order(tmp_path, monkeypatch):
    (tmp_path / "parts").mkdir()
    first = write_json(tmp_path / "parts" / "a.samples.json", {"engines": {"e0": {"n": 1}}})
    second = write_json(tmp_path / "b.samples.json", {"engines": {"e0": {"n": 2}}})
    merged = tmp_path / "parts" / "merged.samples.json"
    write_json(
        merged,
        {
            "sources": [
                {"samples": "a.samples.json", "samples_sha256": first},
                {"samples": "b.samples.json", "samples_sha256": second},
            ]
        },
    )
    monkeypatch.chdir(tmp_path)

    assert measured_evidence(merged) == ({"e0": [{"n": 1}, {"n": 2}]}, [])


@pytest.mark.parametrize(
    ("sources", "problem"),
    [
        ([{"samples": "a.samples.json", "samples_sha256": "0" * 64}], "changed"),
        ([{"samples": "gone.samples.json"}], "missing merged source"),
        (["a.samples.json"], "invalid source"),
    ],
    ids=["changed", "missing", "malformed"],
)
def test_measured_evidence_reports_each_unusable_merged_source(tmp_path, sources, problem):
    first = write_json(tmp_path / "a.samples.json", {"engines": {"e0": {"n": 1}}})
    merged = tmp_path / "merged.samples.json"
    good = {"samples": "a.samples.json", "samples_sha256": first}
    write_json(merged, {"sources": [*sources, good]})

    found, problems = measured_evidence(merged)

    assert found == {"e0": [{"n": 1}]}
    assert len(problems) == 1
    assert problem in str(problems[0])


@pytest.mark.parametrize(
    ("content", "problem"),
    [(None, FileNotFoundError), ("{", ValueError), ("[]", ValueError)],
    ids=["missing", "not-json", "not-a-sidecar"],
)
def test_measured_evidence_reports_an_unreadable_sidecar(tmp_path, content, problem):
    samples = tmp_path / "profiles.samples.json"
    if content is not None:
        samples.write_text(content)
    found, problems = measured_evidence(samples)
    assert found == {}
    assert len(problems) == 1
    assert isinstance(problems[0], problem)
