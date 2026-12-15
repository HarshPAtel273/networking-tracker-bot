"""Portable initialization and Telegram webhook management; never prints secrets."""
import argparse
import asyncio
import logging
import os
import secrets
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from telegram import Bot
from bot import get_token, set_commands
from postgres_storage import PostgresStore
from storage import EntryStore

async def run(action):
    load_dotenv()
    if action == "secret":
        print(secrets.token_urlsafe(32))
        return
    if action == "database":
        PostgresStore(os.environ["DATABASE_URL"]).initialize()
        print("Database initialized.")
        return
    async with Bot(get_token()) as bot:
        if action == "polling":
            await bot.delete_webhook(drop_pending_updates=False)
            print("Webhook removed. Run python bot.py to start local polling.")
            return
        origin = os.environ.get("MINI_APP_URL", "").rstrip("/")
        secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
        parsed = urlparse(origin)
        if parsed.scheme != "https" or not parsed.netloc or parsed.path or not secret:
            raise ValueError("Set MINI_APP_URL to the HTTPS origin and TELEGRAM_WEBHOOK_SECRET.")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(origin + "/api/health?ready=1", headers={
                "x-telegram-bot-api-secret-token": secret})
            response.raise_for_status()
            if not response.json().get("ready"):
                raise RuntimeError("Deployment is not ready.")
        store = PostgresStore(os.environ["DATABASE_URL"])
        await set_commands(SimpleNamespace(bot=bot, bot_data={"store": store}))
        await bot.set_webhook(url=origin + "/api/webhook", secret_token=secret,
                              allowed_updates=["message", "callback_query"],
                              max_connections=1, drop_pending_updates=False)
        print("Webhook configured. Test your bot in Telegram.")

if __name__ == "__main__":
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["secret", "database", "webhook", "polling"])
    try:
        asyncio.run(run(parser.parse_args().action))
    except Exception as error:
        print("Setup failed (" + type(error).__name__ + "). Check your configuration and network.")
        raise SystemExit(1)
