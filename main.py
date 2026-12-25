from __future__ import annotations

import asyncio
import logging
import ssl
from datetime import datetime
from typing import Any, Dict, Optional

import aiohttp
from aiohttp import web

from bot import config
from bot.db import Database
from bot.handlers import BotRouter
from bot.max_api import MaxClient
from bot.scheduler import reminder_loop

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
log = logging.getLogger("maxipro")


def _make_ssl_context() -> Optional[ssl.SSLContext]:
    if config.CA_BUNDLE_PATH.is_file():
        ctx = ssl.create_default_context()
        ctx.load_verify_locations(cafile=str(config.CA_BUNDLE_PATH))
        return ctx
    return None


def make_webhook_app(
    session: aiohttp.ClientSession,
    router: BotRouter,
) -> web.Application:
    app = web.Application()

    async def health(_req: web.Request) -> web.Response:
        now_local = datetime.now(config.TZ)
        return web.json_response({
            "status": "ok",
            "bot": config.BRAND_NAME,
            "tz": config.TIMEZONE_NAME,
            "local_now": now_local.isoformat(timespec="seconds"),
            "min_booking_lead_minutes": config.MIN_BOOKING_LEAD_MINUTES,
        })

    async def webhook_handler(request: web.Request) -> web.Response:
        if config.WEBHOOK_SECRET:
            got = request.headers.get("X-Webhook-Secret", "")
            if got != config.WEBHOOK_SECRET:
                return web.Response(status=403, text="Forbidden")
        try:
            update: Dict[str, Any] = await request.json()
        except Exception:
            return web.Response(status=400, text="Bad JSON")
        asyncio.create_task(_safe_handle(router, session, update))
        return web.Response(status=200, text="OK")

    app.router.add_get("/health", health)
    app.router.add_post(config.WEBHOOK_PATH, webhook_handler)
    return app


async def _safe_handle(router: BotRouter, session: aiohttp.ClientSession, update: Dict[str, Any]) -> None:
    try:
        await router.handle_update(session, update)
    except Exception:
        log.exception("Ошибка при обработке обновления MAX")


async def _polling_loop(db: Database, client: MaxClient, router: BotRouter, session: aiohttp.ClientSession) -> None:
    await client.unsubscribe_all(session)
    raw_marker = db.get_meta("polling_marker")
    marker: Optional[int] = int(raw_marker) if raw_marker and raw_marker.isdigit() else None
    log.info("Запущен long polling (marker=%s)", marker)
    while True:
        data = await client.get_updates(session, marker=marker, limit=100, timeout=30)
        if not data:
            continue
        updates = data.get("updates") or []
        for upd in updates:
            await _safe_handle(router, session, upd)
        new_marker = data.get("marker")
        if new_marker is not None:
            marker = int(new_marker)
            db.set_meta("polling_marker", str(marker))


async def run_bot() -> None:
    if not config.BOT_TOKEN:
        raise RuntimeError("Не задан MAX_BOT_TOKEN в .env")

    db = Database(config.DATABASE_PATH)
    client = MaxClient(token=config.BOT_TOKEN, base_url=config.MAX_API_URL)
    router = BotRouter(db=db, client=client)

    ssl_ctx = _make_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_ctx) if ssl_ctx else aiohttp.TCPConnector()

    async with aiohttp.ClientSession(connector=connector) as session:
        me = await client.get_me(session)
        log.info(
            "Бот авторизован: user_id=%s username=%s name=%s (БД: %s, TZ=%s, now=%s, lead=%s мин)",
            me.get("user_id"),
            me.get("username"),
            me.get("first_name"),
            db.db_path,
            config.TIMEZONE_NAME,
            datetime.now(config.TZ).isoformat(timespec="seconds"),
            config.MIN_BOOKING_LEAD_MINUTES,
        )

        rem_task = asyncio.create_task(reminder_loop(db, session, client, interval_sec=60))
        try:
            if config.BOT_MODE == "webhook":
                if not config.WEBHOOK_HOST:
                    raise RuntimeError("Для BOT_MODE=webhook нужно указать WEBHOOK_HOST")
                wh_url = f"{config.WEBHOOK_HOST}{config.WEBHOOK_PATH}"
                await client.register_webhook(session, wh_url, secret=config.WEBHOOK_SECRET)
                log.info("Webhook зарегистрирован: %s", wh_url)
                app = make_webhook_app(session, router)
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, config.WEBAPP_HOST, config.WEBAPP_PORT)
                await site.start()
                log.info("Webhook сервер запущен на %s:%s", config.WEBAPP_HOST, config.WEBAPP_PORT)
                await asyncio.Event().wait()
            else:
                await _polling_loop(db, client, router, session)
        finally:
            rem_task.cancel()
            try:
                await rem_task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        log.info("Бот остановлен.")
