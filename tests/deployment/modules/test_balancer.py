"""Test the HAProxy configuration that `balancer` renders for a router pair."""

from __future__ import annotations

import pytest

from narwhal.deployment import balancer


def test_render_binds_the_address_and_forwards_to_both_routers():
    text = balancer.render(balancer.shipped(), "10.0.0.9:8080", ("10.0.0.1:8000", "10.0.0.2:8001"))

    assert "bind 10.0.0.9:8080\n" in text
    assert "10.0.0.1:8000" in text
    assert "10.0.0.2:8001" in text
    assert "ROUTER_" not in text


def test_render_forwards_each_serving_route_and_denies_the_rest():
    text = balancer.render(balancer.shipped(), ":8000", ("a:1", "b:2"))

    rules = [line.split() for line in text.splitlines() if "_routes path " in line]
    forwarded = {path for rule in rules for path in rule[3:]}
    assert forwarded == {path for _, path in balancer.SERVING_ROUTES}
    assert "/metrics" not in forwarded
    assert "http-request deny deny_status 404 unless" in text


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda text: text.replace("ROUTER_B_ADDRESS:8000", ""), "ROUTER_B_ADDRESS"),
        (lambda text: text + "ROUTER_A_ADDRESS:8000\n", "ROUTER_A_ADDRESS"),
        (lambda text: text.replace("bind :8000", "bind :9000"), "bind :8000"),
    ],
    ids=["missing-router", "repeated-router", "missing-bind"],
)
def test_render_refuses_a_configuration_without_its_placeholders(change, named):
    with pytest.raises(ValueError, match=named):
        balancer.render(change(balancer.shipped()), ":8000", ("a:1", "b:2"))
