"""Fatherhood Reels Bot - V0.1

Text a thought. Get a Reel back. That is the whole application.
"""

import asyncio
import hmac
import json
import logging
import time
from http import HTTPStatus

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import config
import db
from pipeline import run_pipeline

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if message is None or not message.text:
        return

    # Whitelist. Anyone else gets silence, not an error message.
    if message.chat_id != config.ALLOWED_CHAT_ID:
        log.warning("Ignoring message from chat_id %s", message.chat_id)
        return

    # Cost guard. Set DAILY_JOB_CAP=0 to switch this off.
    if config.DAILY_JOB_CAP > 0:
        used_today = await db.count_jobs_today(message.chat_id)
        if used_today >= config.DAILY_JOB_CAP:
            await message.reply_text(
                f"Daily limit reached ({config.DAILY_JOB_CAP} Reels today). "
                "Try again tomorrow."
            )
            return

    # Idempotency. If Telegram redelivers this update, the unique constraint
    # on telegram_update_id rejects it and insert_job returns None.
    job = await db.insert_job(update.update_id, message.chat_id, message.text.strip())
    if job is None:
        log.info("Duplicate delivery of update %s ignored", update.update_id)
        return

    await message.reply_text("🎬 Making your Reel...")
    context.application.create_task(run_pipeline(job, context.bot))


async def on_startup(application: Application):
    """Restart anything the last process was in the middle of."""
    try:
        stuck = await db.get_stuck_jobs()
    except Exception:
        log.exception("Startup recovery could not query the database")
        return

    if not stuck:
        log.info("Startup recovery: nothing to resume")
        return

    log.info("Startup recovery: resuming %d job(s)", len(stuck))
    for job in stuck:
        application.create_task(run_pipeline(job, application.bot))


async def amain():
    application = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .updater(None)
        .post_init(on_startup)
        .build()
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    async def telegram(request: Request) -> Response:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != config.WEBHOOK_SECRET:
            return Response(status_code=HTTPStatus.FORBIDDEN)
        try:
            data = json.loads(await request.body())
            update = Update.de_json(data, application.bot)
        except Exception:
            return Response(status_code=HTTPStatus.BAD_REQUEST)
        if update is not None:
            await application.update_queue.put(update)
        return Response(status_code=HTTPStatus.OK)

    async def generate(request: Request) -> JSONResponse:
        if not config.GENERATE_SECRET:
            return JSONResponse({"error": "trigger disabled"}, status_code=503)
        if not hmac.compare_digest(
            request.headers.get("x-generate-secret", ""), config.GENERATE_SECRET
        ):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid json"}, status_code=400)
        text = str(data.get("text", "")).strip()
        if not text or len(text) > 4000:
            return JSONResponse(
                {"error": "text required, max 4000 chars"}, status_code=400
            )
        chat_id = config.ALLOWED_CHAT_ID
        if config.DAILY_JOB_CAP > 0 and await db.count_jobs_today(chat_id) >= config.DAILY_JOB_CAP:
            return JSONResponse({"error": "daily limit reached"}, status_code=429)
        job = await db.insert_job(int(time.time() * 1000), chat_id, text)
        if job is None:
            return JSONResponse({"error": "duplicate"}, status_code=409)
        await application.bot.send_message(chat_id=chat_id, text="🎬 Making your Reel...")
        application.create_task(run_pipeline(job, application.bot))
        job_id = job.get("id") if isinstance(job, dict) else None
        return JSONResponse({"job_id": job_id, "status": "queued"}, status_code=202)

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    starlette_app = Starlette(
        routes=[
            Route(f"/{config.WEBHOOK_PATH}", telegram, methods=["POST"]),
            Route("/generate", generate, methods=["POST"]),
            Route("/healthcheck", health, methods=["GET"]),
        ]
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app=starlette_app, host="0.0.0.0", port=config.PORT, access_log=False
        )
    )

    await application.bot.set_webhook(
        url=f"{config.BASE_URL}/{config.WEBHOOK_PATH}",
        secret_token=config.WEBHOOK_SECRET,
        drop_pending_updates=True,
    )
    async with application:
        await application.start()
        await server.serve()
        await application.stop()


def main():
    if not config.BASE_URL:
        raise SystemExit(
            "RENDER_EXTERNAL_URL is not set. This app must run as a Render "
            "web service."
        )
    asyncio.run(amain())


if __name__ == "__main__":
    main()
