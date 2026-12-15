"""Vercel FastAPI entrypoint. All Telegram work finishes within the request."""

import asyncio
import hmac
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, FileResponse
from telegram import Update

from bot import build_application, get_token
from postgres_storage import PostgresStore
from sheet_sync import SheetConfig, SheetSync

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_application = None
_processing_lock = asyncio.Lock()
logging.getLogger("httpx").setLevel(logging.WARNING)


def configured():
    token = get_token()
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    origin = os.getenv("MINI_APP_URL", "").rstrip("/")
    if not origin and os.getenv("VERCEL_PROJECT_PRODUCTION_URL"):
        origin = "https://" + os.environ["VERCEL_PROJECT_PRODUCTION_URL"]
    database = os.getenv("DATABASE_URL", "")
    if not secret or not database or urlparse(origin).scheme != "https" or not urlparse(origin).netloc:
        raise RuntimeError("Webhook configuration is incomplete.")
    return token, secret, origin, database


async def telegram_application():
    global _application
    if _application is None:
        token, _, origin, database = configured()
        store = PostgresStore(database)
        # Ensure role_users / sheet_deliveries exist; older migrations may lack them.
        await asyncio.to_thread(store.initialize)
        candidate = build_application(token, form_url=origin, store=store)
        candidate.bot_data["webhook_mode"] = True
        candidate.bot_data["processing_errors"] = []
        sheet_config = SheetConfig.from_environment()
        if sheet_config:
            candidate.bot_data["sheet_sync"] = SheetSync(candidate.bot_data["store"], sheet_config)
        try:
            await candidate.initialize()
        except Exception:
            await candidate.shutdown()
            raise
        _application = candidate
    return _application


@app.get("/", include_in_schema=False)
async def form():
    return FileResponse(Path(__file__).parent / "public" / "index.html")


@app.get("/api/health")
async def health(request: Request):
    # Public liveness does not reveal configuration or contact Telegram.
    if not request.query_params.get("ready"):
        return {"ok": True}
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-telegram-bot-api-secret-token", ""), secret):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    try:
        async with _processing_lock:
            application = await telegram_application()
            await asyncio.to_thread(application.bot_data["store"].check)
            if application.bot_data.get("sheet_sync"):
                with application.bot_data["store"].connect() as db:
                    db.execute("SELECT entry_id FROM sheet_deliveries LIMIT 0")
        return {"ok": True, "ready": True}
    except Exception:
        return JSONResponse({"error": "Not ready"}, status_code=503)


@app.post("/api/webhook")
async def webhook(request: Request):
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not secret:
        return JSONResponse({"error": "Not configured"}, status_code=503)
    if not hmac.compare_digest(request.headers.get("x-telegram-bot-api-secret-token", ""), secret):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 128_000:
            return JSONResponse({"error": "Update too large"}, status_code=413)
    try:
        data = json.loads(body)
        if not isinstance(data, dict) or type(data.get("update_id")) is not int:
            raise ValueError
    except (ValueError, UnicodeError):
        return JSONResponse({"error": "Invalid update"}, status_code=400)
    # No in-memory conversation state is needed: form sessions live in Postgres.
    # Serialize callbacks within this worker so errors remain request-scoped.
    try:
        async with _processing_lock:
            application = await telegram_application()
            application.bot_data["processing_errors"].clear()
            update = Update.de_json(data, application.bot)
            await application.process_update(update)
            if application.bot_data["processing_errors"]:
                raise RuntimeError("Update handler failed.")
    except Exception as error:
        logging.getLogger(__name__).error("Webhook failed (%s)", type(error).__name__)
        # Telegram retries failures; form IDs make saving entries idempotent.
        return JSONResponse({"error": "Please retry"}, status_code=503)
    return {"ok": True}
