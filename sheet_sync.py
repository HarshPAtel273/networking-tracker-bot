"""Optional, chat-scoped Excel delivery through a private Power Automate flow.

An ambiguous delivery is held for review, never blindly retried. Excel row
creation is not idempotent, even when the caller supplies an EntryID.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from urllib.parse import urlsplit

import httpx

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SheetConfig:
    url: str
    chat_ids: frozenset

    @classmethod
    def from_environment(cls):
        if os.getenv("SHEET_SYNC_ENABLED", "").lower() != "true":
            return None
        url = os.getenv("POWER_AUTOMATE_URL", "").strip()
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        permitted = any(host.endswith("." + domain) for domain in (
            "logic.azure.com", "api.powerplatform.com",
        ))
        if (parsed.scheme != "https" or not permitted or parsed.username or
                parsed.password or parsed.fragment or parsed.port not in (None, 443)):
            raise ValueError("A private Microsoft Power Automate HTTPS URL is required.")
        raw = os.getenv("SHEET_CHAT_IDS", "")
        try:
            ids = frozenset(int(part.strip()) for part in raw.split(",") if part.strip())
        except ValueError:
            raise ValueError("SHEET_CHAT_IDS must contain explicit Telegram chat IDs.") from None
        if not ids or 0 in ids:
            raise ValueError("Specify the Telegram chats allowed to export to Excel.")
        return cls(url=url, chat_ids=ids)


def excel_text(value):
    """Keep user-entered text from becoming an Excel formula."""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def payload_for(entry):
    created = entry["created_at"]
    if isinstance(created, str):
        created = datetime.fromisoformat(created.replace("Z", "+00:00"))
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return {
        "EntryID": str(entry["draft_id"]),
        "Date": created.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "BalakName": excel_text(entry["balak_name"]),
        "GroupName": excel_text(entry["group_name"]),
        "Discussion": excel_text(entry["discussion"]),
        "AddedBy": excel_text(entry["author_name"]),
        "ChatID": "'" + str(entry["chat_id"]),
    }


class SheetSync:
    def __init__(self, store, config, transport=None):
        self.store = store
        self.config = config
        self.transport = transport

    async def deliver(self, entry_id, chat_id):
        if chat_id not in self.config.chat_ids:
            return None
        try:
            claim = await asyncio.to_thread(self.store.claim_sheet_entry, entry_id, chat_id)
            if claim["state"] != "claimed":
                return "sent" if claim["state"] == "sent" else "needs_review"
            payload = payload_for(claim["entry"])
            async with httpx.AsyncClient(timeout=20, follow_redirects=False,
                                         transport=self.transport) as client:
                response = await client.post(self.config.url, json=payload)
            # A 202 only means accepted, not saved. Require the flow's final response.
            if response.status_code != 200 or response.json().get("ok") is not True:
                raise RuntimeError("Excel delivery was not confirmed.")
            await asyncio.to_thread(self.store.finish_sheet_entry, entry_id, "sent")
            return "sent"
        except Exception as error:
            # URLs contain flow credentials. Never log request objects or exception text.
            LOGGER.warning("Excel delivery requires review (%s)", type(error).__name__)
            try:
                await asyncio.to_thread(self.store.finish_sheet_entry, entry_id, "needs_review")
            except Exception:
                pass  # A durable in-flight claim still prevents a duplicate send.
            return "needs_review"
