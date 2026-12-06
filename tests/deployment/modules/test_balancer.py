"""Tests for the rendered HAProxy configuration."""

from __future__ import annotations

import pytest

from narwhal.deployment import balancer


def test_render_binds_the_address_and_forwards_to_both_routers():
    text = balancer.render(balancer.shipped(), "10.0.0.9:8080", ("10.0.0.1:8000", "10.0.0.2:8001"))

    assert "bind 10.0.0.9:8080 proto h1\n" in text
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


def test_render_adds_a_tls_listener_with_the_same_route_rules():
    text = balancer.render(balancer.shipped(), "10.0.0.9:8080", ("a:1", "b:2"), "10.0.0.9:8443")

    lines = text.splitlines()
    plain = lines.index("    bind 10.0.0.9:8080 proto h1")
    assert lines[plain + 1] == (
        f"    bind 10.0.0.9:8443 ssl crt {balancer.CONTAINER_CERTIFICATE} ssl-min-ver TLSv1.2 "
        "alpn http/1.1 proto h1"
    )
    assert text.count("http-request deny deny_status 404 unless") == 1


def test_every_listener_accepts_http_1_only_and_the_tls_one_offers_only_http_1_1():
    text = balancer.render(balancer.shipped(), "10.0.0.9:8080", ("a:1", "b:2"), "10.0.0.9:8443")

    binds = [line.split() for line in text.splitlines() if line.strip().startswith("bind ")]
    assert len(binds) == 2
    assert all(bind[bind.index("proto") + 1] == "h1" for bind in binds)
    [listener] = [bind for bind in binds if "ssl" in bind]
    assert listener[listener.index("alpn") + 1] == "http/1.1"


def test_render_without_a_tls_address_binds_no_certificate():
    text = balancer.render(balancer.shipped(), ":8000", ("a:1", "b:2"))

    assert " ssl " not in text


def test_the_tls_listener_denies_the_routes_a_gateway_does_not_forward():
    text = balancer.render(balancer.shipped(), "10.0.0.9:8080", ("a:1", "b:2"), "10.0.0.9:8443")

    assert balancer.PRIVATE_ROUTES == ("/narwhal/targets",)
    assert "    http-request deny deny_status 404 if { ssl_fc } { path /narwhal/targets }\n" in text
    assert "ssl_fc" not in balancer.render(balancer.shipped(), ":8000", ("a:1", "b:2"))
