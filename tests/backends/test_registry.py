"""Test the backend registry and the `EngineBackend` lookups used by other packages."""

from __future__ import annotations

import pytest

from narwhal.backends import EngineBackend, load, names
from narwhal.deployment.launch_engine.backend import EngineLauncher
from narwhal.deployment.provision.direct_start import DirectStart
from narwhal.types import RoleModel


def test_names_lists_every_installed_backend():
    assert names() == ["llamacpp", "sglang", "trtllm", "vllm"]


@pytest.mark.parametrize(
    ("name", "connector", "contract_name"),
    [("vllm", "nixl", "NixlConnector"), ("sglang", "mooncake", "mooncake"),
     ("trtllm", "ucx", "UCX"), ("llamacpp", "slot-file", "slot-file")],
)  # fmt: skip
def test_load_builds_the_named_backend_with_its_default_connector(name, connector, contract_name):
    backend = load(name)

    assert isinstance(backend, EngineBackend)
    assert (backend.name, backend.default_connector) == (name, connector)
    assert backend.connector(connector).contract_name == contract_name


def test_trtllm_offers_a_nixl_transceiver():
    assert load("trtllm").connector("nixl").contract_name == "NIXL"


def test_load_rejects_an_unknown_backend_and_lists_the_known_ones():
    with pytest.raises(ValueError, match=r"'tgi'.*llamacpp, sglang, trtllm, vllm"):
        load("tgi")


def test_connector_rejects_a_name_the_backend_lacks():
    with pytest.raises(ValueError, match=r"'vllm' has no connector 'mooncake'.*nixl"):
        load("vllm").connector("mooncake")


@pytest.mark.parametrize("name", ["vllm", "sglang", "trtllm"])
def test_a_launched_backend_builds_a_launcher_and_no_direct_start(name):
    backend = load(name)

    assert isinstance(backend.engine_launcher(), EngineLauncher)
    with pytest.raises(ValueError, match=f"'{name}' has no direct engine start"):
        backend.direct_start()


def test_llamacpp_builds_a_direct_start_and_no_launcher():
    backend = load("llamacpp")

    assert isinstance(backend.direct_start(), DirectStart)
    with pytest.raises(ValueError, match="'llamacpp' has no engine launcher"):
        backend.engine_launcher()


@pytest.mark.parametrize(
    ("name", "connector", "model"),
    [("sglang", "mooncake", RoleModel.ENGINE), ("sglang", "nixl", RoleModel.FIXED),
     ("vllm", "nixl", RoleModel.ROUTER), ("trtllm", "ucx", RoleModel.ROUTER),
     ("llamacpp", "slot-file", RoleModel.ROUTER)],
)  # fmt: skip
def test_role_switcher_holds_roles_where_the_connector_allows_it(name, connector, model):
    assert load(name).role_switcher(connector).model is model
