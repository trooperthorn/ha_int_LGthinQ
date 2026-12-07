"""Rate-limit cooldown escalation in the direct transport; no network."""
import json
import unittest
from unittest.mock import AsyncMock, patch
import client_loader  # noqa: F401
from custom_components.lg_thinq_extended.client import ThinQApi, ThinQAPIException
from custom_components.lg_thinq_extended.client import transport


class Response:
    def __init__(self, status=200, body=None, headers=None, error=None):
        payload = {"error": error} if error else {"response": body}
        self.status = status
        self.body = json.dumps(payload)
        self.headers = headers or {}

    async def text(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class RateLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = 1000.0
        patcher = patch.object(transport.time, "monotonic", side_effect=lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.session = type("Session", (), {})()
        self.session.request = AsyncMock()
        self.api = ThinQApi(self.session, "token", "US", "client")

    def answer(self, response):
        self.session.request.return_value = response

    async def blocked_for(self):
        """Seconds until the local cooldown lets a request through again."""
        return self.api._blocked_until - self.clock

    async def test_cooldown_without_retry_after_escalates_to_an_hour(self):
        self.answer(Response(400, error={"code": "1306"}))
        waits = []
        for _ in range(6):
            with self.assertRaises(ThinQAPIException) as caught:
                await self.api.async_get_device_list()
            self.assertEqual(caught.exception.code, "1306")
            waits.append(await self.blocked_for())
            self.clock = self.api._blocked_until
        self.assertEqual(waits, [300, 600, 1200, 2400, 3600, 3600])

    async def test_requests_during_cooldown_never_reach_lg(self):
        self.answer(Response(429))
        with self.assertRaises(ThinQAPIException):
            await self.api.async_get_device_list()
        self.clock += 299
        with self.assertRaises(ThinQAPIException) as caught:
            await self.api.async_get_device_status("one")
        self.assertEqual(caught.exception.code, "1306")
        self.assertEqual(self.session.request.await_count, 1)

    async def test_success_resets_the_escalation(self):
        self.answer(Response(400, error={"code": "1314"}))
        for _ in range(3):
            with self.assertRaises(ThinQAPIException):
                await self.api.async_get_device_list()
            self.clock = self.api._blocked_until
        self.answer(Response(200, body=[]))
        await self.api.async_get_device_list()
        self.answer(Response(429))
        with self.assertRaises(ThinQAPIException):
            await self.api.async_get_device_list()
        self.assertEqual(await self.blocked_for(), 300)

    async def test_retry_after_wins_and_does_not_escalate(self):
        self.answer(Response(429, headers={"Retry-After": "120"}))
        with self.assertRaises(ThinQAPIException):
            await self.api.async_get_device_list()
        self.assertEqual(await self.blocked_for(), 120)
        self.clock = self.api._blocked_until
        self.answer(Response(429, headers={"Retry-After": "not-a-number"}))
        with self.assertRaises(ThinQAPIException):
            await self.api.async_get_device_list()
        self.assertEqual(await self.blocked_for(), 300)
