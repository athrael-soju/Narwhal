"""Check router address selection before fleet loading, and the status of a failed start."""

import contextlib
import io
import unittest
from collections.abc import AsyncIterator
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI

from narwhal.cli import serve
from narwhal.runtime.standby import LEASE_LOST_EXIT
from tests.runtime.test_listeners import listener


class RouterBindTests(unittest.TestCase):
    def test_occupied_distinct_address_reaches_configured_uvicorn_bind(self):
        with (
            listener("127.0.0.1") as port,
            patch(
                "narwhal.cli.FleetConfig.load", return_value=SimpleNamespace(graceful_timeout_s=1)
            ),
            patch("narwhal.cli.create_app") as app,
            patch("narwhal.cli.YieldingServer") as server,
        ):
            result = serve(["--fleet", "unused", "--host", "127.0.0.2", "--port", str(port)])
        self.assertEqual(result, 0)
        (config,) = server.call_args.args
        self.assertIs(config.app, app.return_value)
        self.assertEqual(config.host, "127.0.0.2")
        self.assertEqual(config.port, port)
        server.return_value.run.assert_called_once_with()

    def test_occupied_configured_address_fails_before_fleet_loading(self):
        with (
            listener("127.0.0.2") as port,
            patch("narwhal.cli.FleetConfig.load") as load,
            redirect_stderr(io.StringIO()) as errors,
        ):
            result = serve(["--fleet", "unused", "--host", "127.0.0.2", "--port", str(port)])
        self.assertEqual(result, 1)
        self.assertIn(f"127.0.0.2:{port}", errors.getvalue())
        self.assertIn("already in use", errors.getvalue())
        load.assert_not_called()


class StartupFailureTests(unittest.TestCase):
    def test_a_failed_startup_check_exits_with_1_and_not_the_lost_lease_status(self):
        @contextlib.asynccontextmanager
        async def lifespan(app: FastAPI) -> AsyncIterator[None]:
            raise RuntimeError("first-token calibration rejected")
            yield

        with (
            patch(
                "narwhal.cli.FleetConfig.load", return_value=SimpleNamespace(graceful_timeout_s=1)
            ),
            patch("narwhal.cli.create_app", return_value=FastAPI(lifespan=lifespan)),
            redirect_stderr(io.StringIO()) as errors,
        ):
            result = serve(["--fleet", "unused", "--host", "127.0.0.1", "--port", "0"])
        self.assertEqual(result, 1)
        self.assertNotEqual(result, LEASE_LOST_EXIT)
        self.assertIn("a startup check failed", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
