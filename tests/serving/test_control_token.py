"""Tests for the control token on the router's read routes and the routes it leaves open."""

from __future__ import annotations

import pytest
from fastapi.routing import APIRoute
from starlette.routing import Route

from narwhal.serving.ingress import OPEN_READS

from .conftest import AUTH

pytestmark = pytest.mark.anyio

FLEET_READS = [
    "/narwhal/state",
    "/narwhal/handoff",
    "/narwhal/lifecycle",
    "/narwhal/engines",
    "/narwhal/engine-builds",
    "/narwhal/targets",
    "/metrics",
]


def read_paths(app) -> list[str]:
    """Path of every route of the application that accepts GET or HEAD."""
    return sorted(
        {
            route.path.replace("{iid}", "d0")
            for route in app.routes
            if isinstance(route, APIRoute | Route) and route.methods & {"GET", "HEAD"}
        }
    )


@pytest.mark.parametrize("path", FLEET_READS)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_a_fleet_read_without_the_token_answers_401(anonymous, path, method):
    response = await anonymous.request(method, path)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("path", FLEET_READS)
async def test_a_fleet_read_with_a_wrong_token_answers_401(anonymous, path):
    response = await anonymous.get(path, headers={"Authorization": "Bearer " + "cd" * 32})

    assert response.json()["error"]["code"] == "router_token_required"


@pytest.mark.parametrize("path", FLEET_READS)
async def test_a_fleet_read_with_the_token_answers_200(anonymous, path):
    response = await anonymous.get(path, headers=AUTH)

    assert response.status_code == 200


@pytest.mark.parametrize("path", sorted(OPEN_READS))
async def test_an_open_read_answers_without_the_token(anonymous, path):
    response = await anonymous.get(path)

    assert response.status_code == 200


async def test_every_read_route_needs_the_token_unless_the_open_list_names_it(app, anonymous):
    answers = {path: (await anonymous.get(path)).status_code for path in read_paths(app)}

    assert {path for path, status in answers.items() if status != 401} == set(OPEN_READS)


def test_the_open_list_names_only_read_routes_of_the_router(app):
    assert set(OPEN_READS) <= set(read_paths(app))


@pytest.mark.anyio
async def test_a_websocket_connection_is_closed_without_reaching_the_app(app):
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "websocket.connect"}

    async def send(message: dict) -> None:
        sent.append(message)

    await app({"type": "websocket", "path": "/narwhal/state", "headers": []}, receive, send)

    assert sent == [{"type": "websocket.close", "code": 1008}]
