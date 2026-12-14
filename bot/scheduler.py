from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

import aiohttp

from bot import config
from bot.db import Database
from bot.max_api import MaxClient

log = logging.getLogger(__name__)


def _format_date_ru(slot_date: str) -> str:
    dt = datetime.strptime(slot_date, "%Y-%m-%d")
    return dt.strftime("%d.%m.%Y")


async def run_due_reminders_once(
    db: Database,
    session: aiohttp.ClientSession,
    client: MaxClient,
    now_dt: Optional[datetime] = None,
) -> int:
    now = now_dt or datetime.now(config.TZ)
    due = db.list_due_reminders(now_dt=now, window_minutes=config.REMINDER_MINUTES)
    sent = 0
    for order in due:
        oid = order["id"]
        date_ru = _format_date_ru(order["slot_date"])
        hour_str = f"{int(order['slot_hour']):02d}:00"

        client_text = (
            f"Напоминание от {config.BRAND_NAME}\n\n"
            f"Заказ #{oid} сегодня, {date_ru} в {hour_str}.\n"
            f"Услуга: {order['service_title']}\n"
            f"Адрес: {order['address']}\n\n"
            "Если планы изменились, напишите мастеру или перенесите запись."
        )
        client_buttons = [
            [{"text": "✉️ Написать мастеру", "payload": f"cli:chat_ord:{oid}"}],
            [
                {"text": "🔄 Перенести", "payload": f"cli:resch:{oid}"},
                {"text": "❌ Отменить", "payload": f"cli:cancel:{oid}"},
            ],
        ]
        await client.send_message(
            session,
            chat_id=order["client_chat_id"],
            user_id=order["client_user_id"],
            text=client_text,
            buttons=client_buttons,
        )

        client_label = order["client_name"] or f"ID {order['client_user_id']}"
        if order.get("client_username"):
            client_label += f" (@{order['client_username']})"
        master_text = (
            f"⏰ Скоро заказ #{oid} ({hour_str})\n"
            f"Клиент: {client_label}\n"
            f"Телефон: {order['phone']}\n"
            f"Адрес: {order['address']}\n"
            f"Услуга: {order['service_title']}\n"
            f"Задача: {order['description']}"
        )
        master_buttons = [
            [
                {"text": "💬 Ответить", "payload": f"adm:msg:{order['client_user_id']}:{oid}"},
                {"text": "📋 Карточка", "payload": f"adm:ord:{oid}"},
            ]
        ]
        for adm in db.list_admin_targets():
            await client.send_message(
                session,
                chat_id=adm["chat_id"],
                user_id=adm["user_id"],
                text=master_text,
                buttons=master_buttons,
            )

        db.mark_reminded(oid, now_dt=now)
        sent += 1
    return sent


async def reminder_loop(
    db: Database,
    session: aiohttp.ClientSession,
    client: MaxClient,
    interval_sec: int = 60,
) -> None:
    while True:
        try:
            count = await run_due_reminders_once(db, session, client)
            if count:
                log.info("Отправлено напоминаний: %s", count)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("Ошибка цикла напоминаний: %s", e)
        await asyncio.sleep(interval_sec)
