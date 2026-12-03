"""Test the Grafana admin Secret created by the controller."""

from __future__ import annotations

import pytest

from narwhal.deployment.kubernetes.controller.controller import SECRET
from narwhal.deployment.kubernetes.controller.grafana import GRAFANA_ADMIN_SECONDS
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.runtime.kubernetes_api import DEPLOYMENT, Conflict, KubernetesError

ADMIN = {
    "secretName": "grafana-admin",
    "userKey": "user",
    "passwordKey": "password",
    "owner": "grafana",
}
LABELS = {"app.kubernetes.io/name": "grafana", "team": "monitoring"}


@pytest.fixture
def grafana(make_controller, settings_values):
    """Grafana admin worker with a Secret to create."""
    settings = Settings.of({**settings_values, "grafanaAdmin": ADMIN})
    return make_controller(settings=settings).grafana


@pytest.fixture
def owner(api):
    """Store the Grafana Deployment that owns the Secret."""
    return api.put(DEPLOYMENT, {"metadata": {"name": "grafana", "labels": LABELS}})


def test_make_grafana_admin_creates_the_secret_owned_by_its_deployment(grafana, api, owner):
    assert grafana.make_grafana_admin() is True

    secret = api.get(SECRET, "grafana-admin")
    assert secret["metadata"]["ownerReferences"][0]["uid"] == owner["metadata"]["uid"]
    assert secret["metadata"]["labels"] == {
        "app.kubernetes.io/name": "grafana",
        "app.kubernetes.io/managed-by": "narwhal-controller",
    }
    assert secret["stringData"]["user"] == "admin"
    assert len(secret["stringData"]["password"]) >= 32
    assert secret["immutable"] is True


def test_make_grafana_admin_keeps_an_existing_secret(grafana, api, owner):
    api.fail("create", "Secret", Conflict(409, "AlreadyExists", "exists"))

    assert grafana.make_grafana_admin() is True


@pytest.mark.parametrize("failure", [None, KubernetesError(403, "Forbidden", "denied")])
def test_make_grafana_admin_waits_for_its_owner_and_the_api(grafana, api, failure):
    if failure is not None:
        api.put(DEPLOYMENT, {"metadata": {"name": "grafana"}})
        api.fail("create", "Secret", failure)

    assert grafana.make_grafana_admin() is False
    assert api.get(SECRET, "grafana-admin") is None


def test_make_grafana_admin_succeeds_without_a_secret_to_make(controller, api):
    assert controller.grafana.make_grafana_admin() is True
    assert api.writes == []


def test_grafana_admin_once_checks_the_secret_each_minute(grafana, api, owner, clock, lease):
    grafana.grafana_admin_once()
    api.objects.pop(("secrets", "grafana-admin"))

    grafana.grafana_admin_once()
    assert api.get(SECRET, "grafana-admin") is None

    clock.now += GRAFANA_ADMIN_SECONDS
    lease.is_valid = False
    grafana.grafana_admin_once()
    assert api.get(SECRET, "grafana-admin") is None

    lease.is_valid = True
    grafana.grafana_admin_once()
    assert api.get(SECRET, "grafana-admin") is not None
