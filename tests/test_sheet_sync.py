import asyncio
from datetime import datetime, timezone
import json
import os
import threading
import unittest
from unittest.mock import patch

import httpx

from sheet_sync import SheetConfig, SheetSync, excel_text, payload_for


ENTRY = {
    "id": 7, "draft_id": "a" * 32, "chat_id": -123,
    "created_at": datetime(2026, 9, 13, 15, tzinfo=timezone.utc),
    "balak_name": "Jay", "group_name": "Group 1",
    "discussion": "School and hobbies", "author_name": "Ada",
}
URL = "https://example.logic.azure.com/workflows/test/triggers/manual/paths/invoke?sig=test-secret"


class MemoryClaims:
    def __init__(self):
        self.state = None
        self.lock = threading.Lock()

    def claim_sheet_entry(self, entry_id, chat_id):
        with self.lock:
            assert entry_id == ENTRY["id"] and chat_id == ENTRY["chat_id"]
            if self.state:
                return {"state": self.state}
            self.state = "in_flight"
            return {"state": "claimed", "entry": dict(ENTRY)}

    def finish_sheet_entry(self, entry_id, state):
        with self.lock:
            if self.state == "in_flight":
                self.state = state


class ConfigurationTests(unittest.TestCase):
    def test_disabled_by_default_even_with_url(self):
        with patch.dict(os.environ, {"POWER_AUTOMATE_URL": URL}, clear=True):
            self.assertIsNone(SheetConfig.from_environment())

    def test_enabled_requires_explicit_chats(self):
        values = {"SHEET_SYNC_ENABLED": "true", "POWER_AUTOMATE_URL": URL}
        with patch.dict(os.environ, values, clear=True):
            with self.assertRaises(ValueError):
                SheetConfig.from_environment()
            os.environ["SHEET_CHAT_IDS"] = "-123,456"
            self.assertEqual(SheetConfig.from_environment().chat_ids, {-123, 456})

    def test_rejects_non_microsoft_and_non_https_destinations(self):
        for url in ("http://example.logic.azure.com/path", "https://evil.test/path",
                    "https://example.logic.azure.com.evil.test/path",
                    "https://user:password@example.logic.azure.com/path",
                    "https://example.logic.azure.com:999/path"):
            with self.subTest(url=url), patch.dict(os.environ, {
                "SHEET_SYNC_ENABLED": "true", "POWER_AUTOMATE_URL": url,
                "SHEET_CHAT_IDS": "-123",
            }, clear=True):
                with self.assertRaises(ValueError):
                    SheetConfig.from_environment()

    def test_payload_maps_fields_and_preserves_identifiers(self):
        result = payload_for(ENTRY)
        self.assertEqual(result["EntryID"], "a" * 32)
        self.assertEqual(result["Date"], "2026-09-13T15:00:00Z")
        self.assertEqual(result["ChatID"], "'-123")
        self.assertEqual(result["BalakName"], "Jay")
        self.assertEqual(set(result), {"EntryID", "Date", "BalakName", "GroupName", "Discussion", "AddedBy", "ChatID"})

    def test_user_text_is_not_an_excel_formula(self):
        for text in ("=HYPERLINK(\"https://example.org\")", "  +1", "@SUM(A1)", "-2+3", "\ttext"):
            self.assertTrue(excel_text(text).startswith("'"))
        self.assertEqual(excel_text("Normal notes"), "Normal notes")


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setup_delivery(self, handler):
        store = MemoryClaims()
        sync = SheetSync(store, SheetConfig(URL, frozenset({-123})), httpx.MockTransport(handler))
        return store, sync

    async def test_success_and_repeated_delivery_only_send_once(self):
        requests = []
        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        store, sync = self.setup_delivery(handler)
        self.assertEqual(await sync.deliver(7, -123), "sent")
        self.assertEqual(await sync.deliver(7, -123), "sent")
        self.assertEqual(len(requests), 1)
        self.assertEqual(store.state, "sent")

    async def test_other_chats_do_not_read_or_send(self):
        def handler(request):
            self.fail("Unapproved chat was exported")
        store, sync = self.setup_delivery(handler)
        self.assertIsNone(await sync.deliver(7, 456))
        self.assertIsNone(store.state)

    async def test_unconfirmed_response_is_held_without_retry(self):
        for code, body in ((202, {"ok": True}), (500, {"ok": True}), (200, {"ok": False}), (200, {})):
            calls = []
            def handler(request):
                calls.append(request)
                return httpx.Response(code, json=body)
            with self.subTest(code=code, body=body):
                store, sync = self.setup_delivery(handler)
                self.assertEqual(await sync.deliver(7, -123), "needs_review")
                self.assertEqual(await sync.deliver(7, -123), "needs_review")
                self.assertEqual(len(calls), 1)
                self.assertEqual(store.state, "needs_review")

    async def test_timeout_does_not_leak_url_or_repeat_write(self):
        calls = []
        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout(URL, request=request)
        store, sync = self.setup_delivery(handler)
        with self.assertLogs("sheet_sync", level="WARNING") as logs:
            self.assertEqual(await sync.deliver(7, -123), "needs_review")
        self.assertNotIn("test-secret", str(logs.output))
        self.assertEqual(await sync.deliver(7, -123), "needs_review")
        self.assertEqual(len(calls), 1)

    async def test_redirect_is_not_followed(self):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(307, headers={"location": "https://evil.test"})
        store, sync = self.setup_delivery(handler)
        self.assertEqual(await sync.deliver(7, -123), "needs_review")
        self.assertEqual(len(requests), 1)

    async def test_concurrent_delivery_is_claimed_once(self):
        requests = []
        async def handler(request):
            requests.append(request)
            await asyncio.sleep(0.02)
            return httpx.Response(200, json={"ok": True})
        store, sync = self.setup_delivery(handler)
        await asyncio.gather(sync.deliver(7, -123), sync.deliver(7, -123))
        self.assertEqual(len(requests), 1)
        self.assertEqual(store.state, "sent")

    async def test_worker_crash_claim_is_not_replayed(self):
        store, sync = self.setup_delivery(lambda request: self.fail("Replayed unknown delivery"))
        store.state = "in_flight"
        self.assertEqual(await sync.deliver(7, -123), "needs_review")
