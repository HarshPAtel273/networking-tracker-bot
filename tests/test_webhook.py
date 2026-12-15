"""Check webhook authentication, request handling, and Telegram retry behavior."""

import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import app as web


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"TELEGRAM_WEBHOOK_SECRET": "test-secret"})
        self.env.start()
        self.addCleanup(self.env.stop)
        web._processing_lock = asyncio.Lock()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url="https://test")
        self.addAsyncCleanup(self.client.aclose)
        self.headers = {"x-telegram-bot-api-secret-token": "test-secret"}

    async def test_rejects_missing_and_wrong_secret_before_processing(self):
        with patch.object(web, "telegram_application", new_callable=AsyncMock) as initialize:
            for headers in ({}, {"x-telegram-bot-api-secret-token": "wrong"}):
                result = await self.client.post("/api/webhook", json={"update_id": 1}, headers=headers)
                self.assertEqual(result.status_code, 401)
            initialize.assert_not_called()

    async def test_malformed_and_oversized_updates(self):
        for body in (b"bad json", b"[]", b'{"update_id":true}'):
            result = await self.client.post("/api/webhook", content=body, headers=self.headers)
            self.assertEqual(result.status_code, 400)
        result = await self.client.post("/api/webhook", content=b"x" * 128001, headers=self.headers)
        self.assertEqual(result.status_code, 413)

    async def test_waits_for_processing_and_retries_callback_failures(self):
        instance = SimpleNamespace(bot=None, bot_data={"processing_errors": []}, process_update=AsyncMock())
        with patch.object(web, "telegram_application", AsyncMock(return_value=instance)):
            result = await self.client.post("/api/webhook", json={"update_id": 1}, headers=self.headers)
            self.assertEqual(result.status_code, 200)
            instance.process_update.assert_awaited_once()

            async def fail(update):
                instance.bot_data["processing_errors"].append(RuntimeError("temporary outage"))

            instance.process_update.side_effect = fail
            result = await self.client.post("/api/webhook", json={"update_id": 2}, headers=self.headers)
            self.assertEqual(result.status_code, 503)

    async def test_health_is_public_but_readiness_requires_auth(self):
        result = await self.client.get("/api/health")
        self.assertEqual(result.json(), {"ok": True})
        result = await self.client.get("/api/health?ready=1")
        self.assertEqual(result.status_code, 401)


if __name__ == "__main__":
    unittest.main()
