import unittest

import httpx

from narwhal.engines.attestation import EngineIdentity, HostStartReader, read_string


class Reader(HostStartReader):
    engine_name = "Fixture"

    async def version(self, client, base, headers=None):
        return await read_string(client, base, "/version", "version", headers)

    def kv_lease(self, attestation):
        return None


def serving(payload):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    )


class HostStartReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_identity_pairs_the_served_version_with_the_hosts_process_start(self):
        async with serving({"version": " 1.2 "}) as client:
            identity = await Reader().read(client, "http://engine/", process_start=100.0)
        self.assertEqual(identity, EngineIdentity("1.2", 100.0))
        self.assertFalse(Reader.reports_process_start)

    async def test_a_read_without_a_process_start_names_the_engine(self):
        async with serving({"version": "1.2"}) as client:
            with self.assertRaisesRegex(ValueError, "^Fixture publishes no process start"):
                await Reader().read(client, "http://engine")

    async def test_a_missing_or_blank_version_is_refused(self):
        for payload in ({}, {"version": " "}, ["1.2"]):
            with self.subTest(payload=payload):
                async with serving(payload) as client:
                    with self.assertRaisesRegex(ValueError, "^/version returned no version$"):
                        await Reader().version(client, "http://engine")
