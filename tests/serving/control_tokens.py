"""Forged router control tokens and the response that refuses them."""

from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN
from tests.runtime.credential_fleets import KEY

FORGED = {
    "no header": {},
    "an empty bearer": {"Authorization": "Bearer "},
    "another token": {"Authorization": "Bearer " + "0" * 64},
    "the token in another scheme": {"Authorization": "Basic " + CONTROL_TOKEN},
    "the token with a suffix": {"Authorization": f"Bearer {CONTROL_TOKEN}x"},
    "the engine key": {"Authorization": f"Bearer {KEY}"},
}


def assert_unauthenticated(case, response, sent):
    """Assert `response` is the 401 of a control route."""
    case.assertEqual(response.status_code, 401, response.text)
    case.assertEqual(response.headers["www-authenticate"], "Bearer")
    case.assertEqual(response.headers["content-type"], "application/json")
    error = response.json()["error"]
    case.assertEqual((error["type"], error["code"]), ("unauthenticated", "router_token_required"))
    case.assertIn("router control token", error["message"])
    case.assertIn(ROUTER_TOKEN_ENV, error["message"])
    given = [value.partition(" ")[2] for value in sent.values()]
    for secret in (CONTROL_TOKEN, KEY, *filter(None, given)):
        case.assertNotIn(secret, response.text)
