"""Tests for reading and checking a fleet file and its secrets file."""

from __future__ import annotations

import pytest

from narwhal.deployment.spec import fleet_spec
from narwhal.deployment.spec.fleet_env import structural_problems
from narwhal.deployment.spec.inputs import InputError


def test_read_document_returns_the_fleet_a_yaml_file_holds(ssh_fleet, write_yaml):
    assert fleet_spec.read_document(write_yaml(ssh_fleet)) == ssh_fleet


@pytest.mark.parametrize(
    ("content", "cause"),
    [
        (b"\xff\xfe\x00binary", "is not a text file"),
        ("spec: [unclosed\n", "is not valid YAML at line 2"),
        ("- a list\n- of items\n", "narwhal deploy init"),
        ("model: m\nengines: []\n", "narwhal deploy init"),
        ("export NARWHAL_TTFT_S=2\nNARWHAL_GPU_IDS=0,1\n", "narwhal deploy init"),
    ],
    ids=["binary", "malformed-yaml", "list", "mapping-without-kind", "name-value-lines"],
)
def test_read_document_refuses_a_file_that_holds_no_fleet(write_yaml, content, cause):
    path = write_yaml(content)

    with pytest.raises(InputError, match=cause) as raised:
        fleet_spec.read_document(path)

    assert str(path) in str(raised.value)


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("NARWHAL_TTFT_S", "spec.slo.ttftS"),
        ("NARWHAL_NODE_2_SSH", "spec.engines.nodes[1].node"),
        ("NARWHAL_NODE_3_ENGINE_PORT", "spec.engines.nodes[2].ports.engine"),
        ("NARWHAL_STAGE_ENGINE_CHECK_TIMEOUT_SECONDS", "spec.timeouts.stages.engine-check"),
        ("NARWHAL_NODE_2_GPU_IDS", "the spec.engines.launch entry NARWHAL_NODE_2_GPU_IDS"),
        ("NARWHAL_KV_CACHE_DTYPE", "the spec.engines.launch entry NARWHAL_KV_CACHE_DTYPE"),
        ("NARWHAL_ROUTER_TOKEN", "routerToken in the secrets file"),
    ],
)
def test_field_of_names_the_fleet_field_that_sets_a_variable(name, field):
    assert field in str(fleet_spec.field_of(name))


@pytest.mark.parametrize("name", ["PATH", "NARWHAL_KUBECTL", "NARWHAL_HOSTS", "NARWHAL_NEW"])
def test_field_of_returns_none_for_a_variable_no_field_sets(name):
    assert fleet_spec.field_of(name) is None


def test_terms_names_the_field_of_each_variable_a_message_names():
    message = "set NARWHAL_TTFT_S and NARWHAL_NODE_2_ENGINE_PORT, not NARWHAL_WHEEL or NARWHAL_X"

    assert fleet_spec.terms(message) == (
        "set spec.slo.ttftS and spec.engines.nodes[1].ports.engine, not NARWHAL_WHEEL or NARWHAL_X"
    )


@pytest.mark.parametrize("target", ["ssh", "kubernetes"])
def test_check_document_accepts_a_complete_fleet(ssh_fleet, kubernetes_fleet, target):
    document = ssh_fleet if target == "ssh" else kubernetes_fleet

    assert fleet_spec.check_document(document, target=target) == []


@pytest.mark.parametrize(
    ("settings", "target", "field"),
    [
        ({"apiVersion": "v1"}, "ssh", "apiVersion"),
        ({"kind": "Fleet"}, "ssh", "kind"),
        ({"metadata.name": "other"}, "ssh", "metadata.name"),
        ({"metadata": None}, "ssh", "metadata.name"),
        ({"metadata.name": "fleet"}, "kubernetes", "metadata.namespace"),
        ({"status": {}}, "ssh", "status"),
        ({"spec.slo.ttftS": "1"}, "ssh", "spec.slo.ttftS and spec.slo.tpotS"),
        ({"spec.ssh": None}, "ssh", "spec.ssh"),
        ({"spec.release": None}, "ssh", "spec.release"),
        ({"spec.engines.image": None}, "ssh", "spec.engines.image"),
        ({"spec.engines.model.treeSha256": None}, "ssh", "spec.engines.model.treeSha256"),
        ({"spec.engines.nodeCount": 2}, "ssh", "spec.engines.nodeCount"),
        ({"spec.engines.tolerations": []}, "ssh", "spec.engines.tolerations"),
        ({"spec.engines.gpusPerEngine": 2}, "ssh", "spec.engines.gpusPerEngine needs"),
        ({"spec.reuseFrom": "0" * 8 + "-0000-0000-0000-" + "0" * 12}, "ssh", "spec.reuseFrom"),
        ({"spec.stopped": True}, "ssh", "remove spec.stopped, which applies only to Kubernetes"),
        ({"spec.until": "discover"}, "ssh", "pass --until"),
        ({"spec.engines.apiKeySecret": {"name": "key"}}, "ssh", "set engineKey"),
        ({"spec.mystery": 1}, "ssh", "spec.mystery is no field"),
    ],
    ids=lambda value: value if isinstance(value, str) and " " not in value else None,
)
def test_check_document_names_the_field_a_fleet_gets_wrong(
    ssh_fleet, edit, settings, target, field
):
    document = edit(ssh_fleet, settings)
    if target == "kubernetes":
        document = edit(document, {"spec.ssh": None, "spec.engines.modelVolume.nfs.path": "/m"})

    problems = fleet_spec.check_document(document, target=target)

    assert any(field in problem for problem in problems), problems


@pytest.mark.parametrize("field", ["spec.routers.size", "spec.routers.requests.memory"])
@pytest.mark.parametrize(("amount", "valid"), [("4000000k", True), ("4000000K", False)])
def test_check_document_accepts_the_units_of_kubernetes(
    kubernetes_fleet, edit, field, amount, valid
):
    problems = fleet_spec.check_document(
        edit(kubernetes_fleet, {field: amount}), target="kubernetes"
    )

    assert any(field in problem for problem in problems) is not valid, problems


ENGINE = "spec.engines"


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ({ENGINE: []}, "spec.engines must be an object"),
        ({f"{ENGINE}.model": None}, "set spec.engines.model"),
        ({f"{ENGINE}.nodeCount": True}, "spec.engines.nodeCount must be an integer"),
        ({f"{ENGINE}.nodeCount": 0}, "spec.engines.nodeCount must lie from 1 to 64"),
        ({f"{ENGINE}.model.name": ""}, "spec.engines.model.name holds at least 1 characters"),
        ({f"{ENGINE}.model.treeSha256": "a" * 65}, "holds at most 64 characters"),
        ({f"{ENGINE}.model.treeSha256": "a" * 63 + "\n"}, "is not of the form the field takes"),
        ({f"{ENGINE}.rdma.roceMode": "v3"}, "spec.engines.rdma.roceMode must be one of"),
        ({f"{ENGINE}.nodeSelector": {f"k{n}": "v" for n in range(17)}}, "at most 16 entries"),
        ({f"{ENGINE}.nodes": [{"node": "a"}]}, "spec.engines.nodes needs at least 2 items"),
        ({f"{ENGINE}.tolerations": [{"key": "k"}] * 17}, "holds at most 16 items"),
        (
            {f"{ENGINE}.launch": [{"name": "NARWHAL_A", "value": "1"}] * 2},
            "spec.engines.launch[1] repeats name",
        ),
    ],
    ids=[
        "type",
        "required",
        "bool-as-integer",
        "minimum",
        "min-length",
        "max-length",
        "pattern-final-newline",
        "enum",
        "max-properties",
        "min-items",
        "max-items",
        "map-key",
    ],
)
def test_structural_problems_names_each_value_the_schema_refuses(
    ssh_fleet, edit, settings, problem
):
    problems = structural_problems(edit(ssh_fleet, settings))

    assert any(problem in found for found in problems), problems


def test_read_secrets_returns_the_secrets_of_a_private_file(write_secrets):
    secrets = {"routerToken": "r", "engineKey": "e", "modelToken": "m", "sshPasswords": {"a": "p"}}

    assert fleet_spec.read_secrets(write_secrets(secrets)) == secrets


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_read_secrets_accepts_a_file_only_its_owner_reads(write_secrets, mode):
    assert fleet_spec.read_secrets(write_secrets({"routerToken": "r"}, mode)) == {
        "routerToken": "r"
    }


def test_read_secrets_reads_an_empty_file_as_no_secrets(write_secrets):
    assert fleet_spec.read_secrets(write_secrets("")) == {}


@pytest.mark.parametrize(
    ("secrets", "mode", "cause"),
    [
        ({"routerToken": "r"}, 0o640, "chmod 600"),
        ({"routerToken": "r"}, 0o604, "chmod 600"),
        ("routerToken: 'hunter2-unclosed\n", 0o600, "is not valid YAML at line"),
        ("- hunter2\n", 0o600, "holds no mapping of secrets"),
        ({"routerToken": 12345678}, 0o600, "routerToken must be a string"),
        ({"sshPasswords": ["hunter2"]}, 0o600, "sshPasswords maps host names to passwords"),
        ({"hunter2": "x"}, 0o600, "entry 1 is no secret a fleet reads"),
    ],
    ids=["group", "other", "malformed", "list", "token-type", "passwords-type", "unknown-key"],
)
def test_read_secrets_refuses_a_bad_secrets_file_without_quoting_it(
    write_secrets, secrets, mode, cause
):
    with pytest.raises(InputError, match=cause) as raised:
        fleet_spec.read_secrets(write_secrets(secrets, mode))

    assert "hunter2" not in str(raised.value)


def test_read_secrets_refuses_a_binary_file(write_secrets, tmp_path):
    path = write_secrets("x")
    path.write_bytes(b"\xff\xfe\x00")

    with pytest.raises(InputError, match="is not a text file"):
        fleet_spec.read_secrets(path)


@pytest.mark.parametrize(("name", "cause"), [("missing", "does not exist"), (".", "regular file")])
def test_read_secrets_refuses_a_path_that_is_no_file(tmp_path, name, cause):
    with pytest.raises(InputError, match=f"spec.ssh.secretsFile: .*{cause}"):
        fleet_spec.read_secrets(tmp_path / name)
