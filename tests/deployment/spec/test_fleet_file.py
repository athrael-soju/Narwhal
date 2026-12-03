"""Test reading a fleet file and a secrets file, and the retired `.env` variables."""

from __future__ import annotations

import pytest

from narwhal.deployment.spec import fleet_spec
from narwhal.deployment.spec.fleet_env import structural_problems
from narwhal.deployment.spec.inputs import InputError


def test_read_document_returns_the_fleet_a_yaml_file_holds(ssh_fleet, write_yaml):
    assert fleet_spec.read_document(write_yaml(ssh_fleet)) == ssh_fleet


def test_read_document_refuses_an_env_file_naming_each_variable_and_its_field(write_yaml):
    path = write_yaml("# old inputs\nexport NARWHAL_TTFT_S=2\nNARWHAL_NODE_2_ENGINE_PORT='8002'\n")

    with pytest.raises(fleet_spec.EnvFileRefused) as raised:
        fleet_spec.read_document(path)

    first, *problems = raised.value.problems
    assert str(path) in first
    assert "narwhal deploy init" in first
    assert problems == [
        "NARWHAL_NODE_2_ENGINE_PORT is retired: set spec.engines.nodes[1].ports.engine",
        "NARWHAL_TTFT_S is retired: set spec.slo.ttftS",
    ]


def test_read_document_refuses_an_env_file_that_sets_no_deployment_variable(write_yaml):
    path = write_yaml("PATH=/usr/bin\n")

    with pytest.raises(fleet_spec.EnvFileRefused, match="sets no deployment variable"):
        fleet_spec.read_document(path)


@pytest.mark.parametrize(
    ("content", "cause"),
    [
        (b"\xff\xfe\x00binary", "is not a text file"),
        ("spec: [unclosed\n", "is not valid YAML at line 2"),
        ("- a list\n- of items\n", "holds no NarwhalFleet"),
        ("model: m\nengines: []\n", "holds no NarwhalFleet"),
    ],
    ids=["binary", "malformed-yaml", "list", "mapping-without-kind"],
)
def test_read_document_refuses_a_file_that_holds_no_fleet(write_yaml, content, cause):
    path = write_yaml(content)

    with pytest.raises(InputError, match=cause) as raised:
        fleet_spec.read_document(path)

    assert str(path) in str(raised.value)


def test_parse_env_reads_values_as_the_shell_sets_them():
    text = "# comment\n\nexport A=1\nB='two words'  # trailing\nC=\"x=y\"\nD=\n"

    assert fleet_spec.parse_env(text) == {"A": "1", "B": "two words", "C": "x=y", "D": ""}


@pytest.mark.parametrize(
    "line", ["A=1 B=2", "just-words", "1A=1", "A='unclosed"], ids=["two", "bare", "name", "quote"]
)
def test_parse_env_refuses_a_line_that_sets_no_single_variable(line):
    with pytest.raises(ValueError, match=r"inputs line 2"):
        fleet_spec.parse_env(f"OK=1\n{line}\n", "inputs")


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("NARWHAL_TTFT_S", "set spec.slo.ttftS"),
        ("NARWHAL_NODE_2_SSH", "spec.engines.nodes[1].node"),
        ("NARWHAL_NODE_3_ENGINE_PORT", "set spec.engines.nodes[2].ports.engine"),
        ("NARWHAL_NIXL_SIDE_CHANNEL_PORT", "set spec.engines.ports.sideChannel"),
        ("NARWHAL_STAGE_ENGINE_CHECK_TIMEOUT_SECONDS", "set spec.timeouts.stages.engine-check"),
        ("NARWHAL_NODE_2_GPU_IDS", "set the spec.engines.launch entry NARWHAL_NODE_2_GPU_IDS"),
        ("NARWHAL_ROUTER_TOKEN", "set routerToken in the secrets file"),
        ("NARWHAL_LEASE_PATH", "spec.ssh.lease.witnessHost"),
        ("NARWHAL_WHEEL_SHA256", "the hosts run the release's images"),
    ],
)
def test_retired_names_the_field_that_replaces_each_variable(name, field):
    [problem] = fleet_spec.retired({name: "1"})

    assert problem.startswith(f"{name} is retired: ")
    assert field in problem


@pytest.mark.parametrize(
    "name",
    ["PATH", "NARWHAL_KUBECTL", "NARWHAL_KUBERNETES_CONTEXT", "NARWHAL_TRIAL_RATE", "NARWHAL_NEW"],
)
def test_retired_ignores_workstation_settings_and_unknown_variables(name):
    assert fleet_spec.retired({name: "1"}) == []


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
