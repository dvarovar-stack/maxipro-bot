from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp

from bot import config
from bot.db import Database, is_slot_bookable_time
from bot.max_api import MaxClient

log = logging.getLogger(__name__)

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

STATUS_LABELS = {
    "pending": "⏳ Ожидает подтверждения",
    "accepted": "✅ Принят в работу",
    "completed": "🏁 Выполнен",
    "cancelled": "❌ Отменён",
}

CLIENT_CANCEL_REASONS = [
    "Изменились планы",
    "Уже решили задачу",
    "Передумал",
]

MASTER_CANCEL_REASONS = [
    "Занято / накладка по времени",
    "Не выполняю этот вид работ",
    "По договорённости с клиентом",
]

RESCHEDULE_REASONS = [
    "Не успеваю ко времени",
    "Удобнее другой день",
    "По договорённости",
]


def _fmt_date_short(slot_date: str) -> str:
    dt = datetime.strptime(slot_date, "%Y-%m-%d")
    wd = WEEKDAYS_RU[dt.weekday()]
    return f"{dt.strftime('%d.%m')} ({wd})"


def _fmt_date_full(slot_date: str) -> str:
    dt = datetime.strptime(slot_date, "%Y-%m-%d")
    wd = WEEKDAYS_RU[dt.weekday()]
    return f"{dt.strftime('%d.%m.%Y')} ({wd})"


def _fmt_duration(minutes: Optional[int]) -> str:
    if not minutes:
        return "не указано"
    m = int(minutes)
    if m < 60:
        return f"{m} мин"
    h, rem = divmod(m, 60)
    return f"{h} ч" if rem == 0 else f"{h} ч {rem} мин"


def _client_display(name: str, username: str, user_id: str) -> str:
    n = (name or "").strip() or "Без имени"
    un = (username or "").strip().lstrip("@")
    if un:
        return f"{n} (@{un}, ID {user_id})"
    return f"{n} (ID {user_id})"


def _profile_buttons(username: str) -> List[Dict[str, str]]:
    un = (username or "").strip().lstrip("@")
    if un:
        return [{"text": f"👤 Профиль (@{un})", "url": f"https://max.ru/{un}"}]
    return []


def _extract_sender_fields(u_obj: Any, fallback_id: str) -> Tuple[str, str, str]:
    if not isinstance(u_obj, dict):
        return fallback_id, "", ""
    uid = str(u_obj.get("user_id") or fallback_id).strip()
    fn = (u_obj.get("first_name") or "").strip()
    ln = (u_obj.get("last_name") or "").strip()
    nm = (u_obj.get("name") or "").strip() or f"{fn} {ln}".strip()
    un = (u_obj.get("username") or "").strip().lstrip("@")
    return uid, nm, un


def _extract_images(attachments: Any) -> List[str]:
    if not isinstance(attachments, list):
        return []
    tokens: List[str] = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        if att.get("type") == "image":
            pl = att.get("payload") or {}
            tok = (pl.get("token") or "").strip()
            if tok:
                tokens.append(tok)
    return tokens


def _main_client_menu(is_admin: bool = False) -> Tuple[str, List[List[Dict[str, str]]]]:
    text = (
        "**Макси.Про | «Мастер на дом»**\n\n"
        "«Муж на час» ежедневно 08:00–20:00. В экстренных случаях — **по договорённости**.\n\n"
        "**Выезд:** 350–500 ₽ (зависит от района).\n\n"
        "**Скидки:** пенсионерам — **5 %**, ветеранам — **10 %**.\n\n"
        "① Сборка и разборка мебели\n"
        "② Работы по сантехнике\n"
        "③ Мелкая электрика\n"
        "④ Доставка - Другие задачи\n"
        "⑤ Фото- и видеомонтаж, ИИ, ролики, озвучки"
    )
    buttons: List[List[Dict[str, str]]] = [
        [
            {"text": "💬 Запрос цены", "payload": "cli:inq"},
            {"text": "📅 Записаться", "payload": "cli:book"},
        ],
        [
            {"text": "📋 Мои заявки", "payload": "cli:orders"},
            {"text": "✉️ Написать", "payload": "cli:chat"},
        ],
    ]
    if is_admin:
        buttons.append([{"text": "🔧 Кабинет мастера", "payload": "adm:home"}])
    return text, buttons


def _master_home_menu(db: Database, now_dt: datetime) -> Tuple[str, List[List[Dict[str, str]]]]:
    today_str = now_dt.strftime("%Y-%m-%d")
    active = db.list_active_orders(limit=50)
    pending_cnt = sum(1 for o in active if o["status"] == "pending")
    accepted_cnt = sum(1 for o in active if o["status"] == "accepted")
    open_inq = len(db.list_open_inquiries(limit=50))
    today_free = len(db.get_free_hours(today_str, now_dt=now_dt))

    text = (
        f"🔧 **Кабинет Мастера ({config.BRAND_NAME})**\n\n"
        f"• Новых заявок: {pending_cnt}\n"
        f"• Принято в работе: {accepted_cnt}\n"
        f"• Запросов цены без ответа: {open_inq}\n"
        f"• Свободных окон сегодня: {today_free}"
    )
    buttons = [
        [
            {"text": f"📥 Заявки ({len(active)})", "payload": "adm:orders"},
            {"text": "📅 Расписание", "payload": f"adm:day:{today_str}"},
        ],
        [
            {"text": f"💬 Диалоги ({open_inq})", "payload": "adm:dialogs"},
            {"text": "📊 Сводка", "payload": "adm:sum:today"},
        ],
        [
            {"text": "🚫 Выходные", "payload": "adm:closed"},
            {"text": "👁 Меню клиента", "payload": "cli:home"},
        ],
    ]
    return text, buttons


def _order_card_for_master(db: Database, o: Dict[str, Any]) -> Tuple[str, List[List[Dict[str, str]]]]:
    oid = o["id"]
    buf = db.has_order_buffer(oid)
    buf_txt = " (+1 ч запас занят)" if buf else ""
    lines = [
        f"Заказ #{oid} — {STATUS_LABELS.get(o['status'], o['status'])}",
        f"Услуга: {o['service_title']}",
        f"Дата и время: {_fmt_date_full(o['slot_date'])}, {int(o['slot_hour']):02d}:00{buf_txt}",
        f"Клиент: {_client_display(o['client_name'], o['client_username'], o['client_user_id'])}",
        f"Телефон: {o['phone'] or '-'}",
        f"Адрес: {o['address'] or '-'}",
        f"Задача: {o['description']}",
    ]
    if o.get("reschedule_reason"):
        lines.append(f"Причина переноса: {o['reschedule_reason']}")
    if o["status"] == "cancelled":
        who = "мастером" if o.get("cancelled_by") == "master" else "клиентом"
        lines.append(f"Отменён {who}: {o.get('cancel_reason') or '-'}")
    if o["status"] == "completed":
        lines.append(f"Время выполнения: {_fmt_duration(o.get('duration_minutes'))}")

    buttons: List[List[Dict[str, str]]] = []
    if o["status"] == "pending":
        buttons.append(
            [
                {"text": "✅ Принять", "payload": f"adm:acc:{oid}"},
                {"text": "❌ Отменить", "payload": f"adm:can:{oid}"},
            ]
        )
        buttons.append([{"text": "🔄 Перенести", "payload": f"adm:res:{oid}"}])
    elif o["status"] == "accepted":
        buttons.append(
            [
                {"text": "🏁 Закончить", "payload": f"adm:fin:{oid}"},
                {"text": "🔄 Перенести", "payload": f"adm:res:{oid}"},
            ]
        )
        row2 = [{"text": "❌ Отменить", "payload": f"adm:can:{oid}"}]
        if buf:
            row2.insert(0, {"text": "🔓 Снять запас", "payload": f"adm:freebuf:{oid}"})
        buttons.append(row2)
    elif o["status"] == "completed" and buf:
        buttons.append([{"text": "🔓 Освободить запас (+1ч)", "payload": f"adm:freebuf:{oid}"}])

    msg_row: List[Dict[str, str]] = [{"text": "💬 Ответить клиенту", "payload": f"adm:msg:{o['client_user_id']}:{oid}"}]
    msg_row.extend(_profile_buttons(o.get("client_username", "")))
    buttons.append(msg_row)
    buttons.append(
        [
            {"text": "📅 К этому дню", "payload": f"adm:day:{o['slot_date']}:{oid}"},
            {"text": "⬅️ К заявкам", "payload": "adm:orders"},
        ]
    )
    return "\n".join(lines), buttons


def _order_card_for_client(o: Dict[str, Any]) -> Tuple[str, List[List[Dict[str, str]]]]:
    oid = o["id"]
    lines = [
        f"Заказ #{oid} — {STATUS_LABELS.get(o['status'], o['status'])}",
        f"Услуга: {o['service_title']}",
        f"Когда: {_fmt_date_full(o['slot_date'])}, {int(o['slot_hour']):02d}:00",
        f"Адрес: {o['address']}",
        f"Телефон: {o['phone']}",
        f"Задача: {o['description']}",
    ]
    if o["status"] == "completed":
        lines.append(f"Выполнено за: {_fmt_duration(o.get('duration_minutes'))}")
    if o["status"] == "cancelled" and o.get("cancel_reason"):
        lines.append(f"Причина отмены: {o['cancel_reason']}")

    buttons: List[List[Dict[str, str]]] = []
    if o["status"] in ("pending", "accepted"):
        buttons.append(
            [
                {"text": "🔄 Перенести", "payload": f"cli:resch:{oid}"},
                {"text": "❌ Отменить", "payload": f"cli:cancel:{oid}"},
            ]
        )
    buttons.append(
        [
            {"text": "✉️ Написать", "payload": f"cli:chat_ord:{oid}"},
            {"text": "🏠 В меню", "payload": "cli:home"},
        ]
    )
    return "\n".join(lines), buttons


def _has_any_free_slot(db: Database, now_dt: datetime) -> bool:
    for offset in range(config.BOOKING_DAYS_AHEAD):
        d = (now_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
        if db.get_free_hours(d, now_dt=now_dt):
            return True
    return False


def _parse_date_part(token: str, default_year: int) -> Tuple[datetime.date, bool]:
    parts = token.strip().split(".")
    day = int(parts[0])
    month = int(parts[1])
    has_year = len(parts) == 3 and bool(parts[2])
    year = int(parts[2]) if has_year else default_year
    if year < 100:
        year += 2000
    return datetime(year, month, day).date(), has_year


def _parse_date_range(raw: str, ref_dt: datetime) -> Tuple[str, str, str]:
    txt = (raw or "").strip()
    if not txt:
        raise ValueError("Введите дату или диапазон дат.")
    if txt.lower().startswith("с "):
        txt = txt[2:].strip()

    m = re.match(
        r"^(\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)\s*(?:(?:[-–—]+|по)\s*(\d{1,2}\.\d{1,2}(?:\.\d{2,4})?))?\s*(.*)$",
        txt,
        flags=re.IGNORECASE,
    )
    if not m:
        raise ValueError(
            "Не понял формат дат.\n"
            "Примеры: `01.01.2027 - 03.01.2027` или `25.12.2026 Выходной`."
        )

    tok1, tok2, note_raw = m.group(1), m.group(2), (m.group(3) or "").strip(" -–—:;,")
    ref_date = ref_dt.date()
    try:
        d1, has_y1 = _parse_date_part(tok1, ref_date.year)
        if not has_y1 and d1 < ref_date:
            d1 = _parse_date_part(tok1, ref_date.year + 1)[0]
        if tok2:
            d2, has_y2 = _parse_date_part(tok2, d1.year)
            if not has_y2 and d2 < d1:
                d2 = _parse_date_part(tok2, d1.year + 1)[0]
        else:
            d2 = d1
    except ValueError:
        raise ValueError("Проверьте правильность числа и месяца.")

    if d2 < d1:
        raise ValueError("Конечная дата не может быть раньше начальной.")
    if (d2 - d1).days + 1 > 90:
        raise ValueError("За один раз можно закрыть максимум 90 дней.")

    note = note_raw[:120] if note_raw else "Выходной"
    return d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d"), note


def _group_closed_ranges(rows: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    if not rows:
        return []
    groups: List[Dict[str, str]] = []
    cur_start = str(rows[0]["slot_date"])
    cur_end = cur_start
    cur_note = str(rows[0].get("note") or "Выходной")
    for r in rows[1:]:
        sd = str(r["slot_date"])
        note = str(r.get("note") or "Выходной")
        prev_d = datetime.strptime(cur_end, "%Y-%m-%d").date()
        this_d = datetime.strptime(sd, "%Y-%m-%d").date()
        if (this_d - prev_d).days == 1 and note == cur_note:
            cur_end = sd
        else:
            groups.append({"start": cur_start, "end": cur_end, "note": cur_note})
            cur_start = cur_end = sd
            cur_note = note
    groups.append({"start": cur_start, "end": cur_end, "note": cur_note})
    return groups


def _day_dates_buttons(prefix: str, db: Database, now_dt: datetime, for_admin: bool = False) -> List[List[Dict[str, str]]]:
    rows: List[List[Dict[str, str]]] = []
    cur_row: List[Dict[str, str]] = []
    for offset in range(config.BOOKING_DAYS_AHEAD):
        d = (now_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
        free_cnt = len(db.get_free_hours(d, now_dt=now_dt))
        label = _fmt_date_short(d)
        if not for_admin:
            if free_cnt == 0:
                if offset == 0:
                    busy_lbl = "Сегодня: занято"
                elif offset == 1:
                    busy_lbl = "Завтра: занято"
                else:
                    busy_lbl = f"{d[8:10]}.{d[5:7]}: занято"
                if prefix.startswith("cli:resdt:"):
                    oid = prefix.split(":")[2]
                    busy_payload = f"cli:res_busy:{oid}:{d}"
                else:
                    busy_payload = f"cli:dt_busy:{d}"
                cur_row.append({"text": busy_lbl, "payload": busy_payload})
            else:
                if offset == 0:
                    label = f"Сегодня ({free_cnt})"
                elif offset == 1:
                    label = f"Завтра ({free_cnt})"
                else:
                    label = f"{label} · {free_cnt}"
                cur_row.append({"text": label, "payload": f"{prefix}{d}"})
        else:
            is_closed = db.get_closed_day(d) is not None
            if offset == 0:
                label = f"Сегодня {label[:5]}"
            elif offset == 1:
                label = f"Завтра {label[:5]}"
            if is_closed:
                label = f"🚫 {label}"
            cur_row.append({"text": label, "payload": f"{prefix}{d}"})
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)
    return rows


class BotRouter:
    def __init__(
        self,
        db: Database,
        client: MaxClient,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        self.client = client
        self._now_provider = now_provider or (lambda: datetime.now(config.TZ))

    def now(self) -> datetime:
        dt = self._now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=config.TZ)
        return dt.astimezone(config.TZ)

    async def notify_admins(
        self,
        session: aiohttp.ClientSession,
        text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
        media_tokens: Optional[List[str]] = None,
    ) -> None:
        targets = self.db.list_admin_targets()
        for adm in targets:
            await self.client.send_message(
                session,
                chat_id=adm["chat_id"],
                user_id=adm["user_id"],
                text=text,
                buttons=buttons,
                media_tokens=media_tokens,
            )

    async def handle_update(self, session: aiohttp.ClientSession, update: Dict[str, Any]) -> None:
        if not isinstance(update, dict):
            return
        utype = update.get("update_type") or update.get("type")

        if utype == "bot_started":
            chat_id = str(update.get("chat_id") or "")
            u_obj = update.get("user") or {}
            uid, name, username = _extract_sender_fields(u_obj, chat_id)
            if not uid:
                return
            self.db.upsert_user(uid, chat_id or uid, name=name, username=username, now_dt=self.now())
            self.db.clear_state(uid)
            await self._send_home(session, uid, chat_id or uid)

        elif utype == "message_created":
            msg = update.get("message") or {}
            rec = msg.get("recipient") or {}
            chat_id = str(rec.get("chat_id") or "")
            sender = msg.get("sender") or {}
            uid, name, username = _extract_sender_fields(sender, chat_id)
            if not uid or rec.get("chat_type") in ("channel",):
                return
            self.db.upsert_user(uid, chat_id or uid, name=name, username=username, now_dt=self.now())
            body = msg.get("body") if isinstance(msg.get("body"), dict) else {}
            text = (body.get("text") or "").strip()
            images = _extract_images(body.get("attachments"))
            await self._on_message(session, uid, chat_id or uid, text, images)

        elif utype in ("message_callback", "message_callback_button_pressed", "callback_query"):
            cb = update.get("callback") or {}
            cid = str(cb.get("callback_id") or "")
            payload = str(cb.get("payload") or cb.get("data") or "")
            msg = update.get("message") or {}
            rec = msg.get("recipient") or {}
            chat_id = str(rec.get("chat_id") or cb.get("chat_id") or "")
            mid = str((msg.get("body") or {}).get("mid") or msg.get("message_id") or "")
            u_obj = cb.get("user") or {}
            uid, name, username = _extract_sender_fields(u_obj, chat_id)
            if not uid:
                await self.client.answer_callback(session, cid, notification="Ошибка определения пользователя")
                return
            self.db.upsert_user(uid, chat_id or uid, name=name, username=username, now_dt=self.now())
            await self._on_callback(session, cid, uid, chat_id or uid, mid, payload)

    async def _send_home(self, session: aiohttp.ClientSession, uid: str, chat_id: str, force_client: bool = False) -> None:
        is_adm = self.db.is_admin(uid)
        if is_adm and not force_client:
            text, buttons = _master_home_menu(self.db, self.now())
        else:
            text, buttons = _main_client_menu(is_admin=is_adm)
        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text=text,
            buttons=buttons,
            parse_mode="markdown",
        )

    async def _reply(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
        parse_mode: Optional[str] = None,
    ) -> None:
        if mid:
            res = await self.client.edit_message(
                session,
                message_id=mid,
                chat_id=chat_id,
                text=text,
                buttons=buttons,
                parse_mode=parse_mode,
            )
            if res is not None:
                return
        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text=text,
            buttons=buttons,
            parse_mode=parse_mode,
        )

    # --- Messages & FSM ---

    async def _on_message(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        text: str,
        images: List[str],
    ) -> None:
        lower = text.lower()
        if lower in ("/start", "старт", "меню", "/menu"):
            self.db.clear_state(uid)
            await self._send_home(session, uid, chat_id)
            return

        if lower.startswith("/admin"):
            parts = text.split(maxsplit=1)
            code = parts[1].strip() if len(parts) > 1 else ""
            if self.db.is_admin(uid):
                self.db.clear_state(uid)
                await self._send_home(session, uid, chat_id)
                return
            if code and code == config.ADMIN_BIND_CODE:
                self.db.grant_admin(uid, chat_id=chat_id)
                self.db.clear_state(uid)
                await self.client.send_message(
                    session,
                    chat_id=chat_id,
                    user_id=uid,
                    text="Кабинет мастера активирован. Теперь все заявки и вопросы будут приходить сюда.",
                )
                await self._send_home(session, uid, chat_id)
                return
            await self.client.send_message(
                session,
                chat_id=chat_id,
                user_id=uid,
                text="Неверный код доступа. Для активации введите /admin <код>.",
            )
            return

        state, data = self.db.get_state(uid)

        # Master text input states
        if state.startswith("adm_") and not self.db.is_admin(uid):
            self.db.clear_state(uid)
            await self.client.send_message(session, chat_id=chat_id, user_id=uid, text="Доступ только для мастера.")
            return

        if state == "adm_reply_msg":
            await self._handle_admin_reply_text(session, uid, chat_id, data, text, images)
            return
        if state == "adm_manual_note":
            await self._handle_admin_manual_block_note(session, uid, chat_id, data, text)
            return
        if state == "adm_cancel_reason":
            await self._finish_admin_cancel(session, uid, chat_id, "", int(data["order_id"]), text)
            return
        if state == "adm_res_reason":
            await self._finish_admin_reschedule(session, uid, chat_id, "", data, text)
            return
        if state == "adm_fin_dur":
            await self._handle_admin_custom_duration(session, uid, chat_id, data, text)
            return
        if state == "adm_close_range":
            await self._handle_admin_close_range(session, uid, chat_id, text)
            return

        # Client text input states
        if state == "cli_inq_desc":
            await self._handle_client_inquiry_submit(session, uid, chat_id, data, text, images)
            return
        if state == "cli_book_desc":
            await self._handle_client_book_desc(session, uid, chat_id, data, text)
            return
        if state == "cli_book_addr":
            await self._handle_client_book_addr(session, uid, chat_id, data, text)
            return
        if state == "cli_book_phone":
            await self._handle_client_book_phone(session, uid, chat_id, data, text)
            return
        if state == "cli_cancel_reason":
            await self._finish_client_cancel(session, uid, chat_id, "", int(data["order_id"]), text)
            return
        if state == "cli_res_reason":
            await self._finish_client_reschedule(session, uid, chat_id, "", data, text)
            return

        # Default or explicit client chat: forward message directly to master
        if not text and not images:
            await self._send_home(session, uid, chat_id)
            return

        if self.db.is_admin(uid) and not state:
            await self.client.send_message(
                session,
                chat_id=chat_id,
                user_id=uid,
                text="Чтобы ответить клиенту, нажмите «💬 Ответить» под его сообщением или откройте «💬 Диалоги».",
                buttons=[[{"text": "🔧 Кабинет мастера", "payload": "adm:home"}]],
            )
            return

        order_id = data.get("order_id") if state == "cli_chat" else None
        inquiry_id = data.get("inquiry_id") if state == "cli_chat" else None
        msg_body = text or "[Фото]"
        self.db.log_message(uid, "client", msg_body, order_id=order_id, inquiry_id=inquiry_id, now_dt=self.now())

        user = self.db.get_user(uid) or {}
        who = _client_display(user.get("name", ""), user.get("username", ""), uid)
        if inquiry_id:
            hdr = f"✉️ Сообщение от клиента (запрос #{inquiry_id})"
            btns = [
                [{"text": "💬 Ответить", "payload": f"adm:reply_inq:{inquiry_id}"}] + _profile_buttons(user.get("username", ""))
            ]
        elif order_id:
            hdr = f"✉️ Сообщение от клиента (заказ #{order_id})"
            btns = [
                [{"text": "💬 Ответить", "payload": f"adm:msg:{uid}:{order_id}"}] + _profile_buttons(user.get("username", ""))
            ]
            btns.append([{"text": f"📋 Заказ #{order_id}", "payload": f"adm:ord:{order_id}"}])
        else:
            hdr = "✉️ Сообщение от клиента"
            btns = [
                [{"text": "💬 Ответить", "payload": f"adm:msg:{uid}:0"}] + _profile_buttons(user.get("username", ""))
            ]
        to_master = f"{hdr}\nОт: {who}\n\n{msg_body}"
        await self.notify_admins(session, to_master, buttons=btns, media_tokens=images)

        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text=f"Сообщение передано мастеру {config.BRAND_NAME}. Скоро ответим прямо сюда.",
            buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]],
        )

    # --- Admin FSM text handlers ---

    async def _handle_admin_reply_text(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
        images: List[str],
    ) -> None:
        target_uid = str(data.get("target_uid") or "")
        order_id = int(data.get("order_id") or 0) or None
        inquiry_id = int(data.get("inquiry_id") or 0) or None
        target = self.db.get_user(target_uid)
        if not target:
            self.db.clear_state(uid)
            await self.client.send_message(session, chat_id=chat_id, user_id=uid, text="Клиент не найден в базе.")
            return

        msg_text = text or "[Фото]"
        self.db.log_message(target_uid, "master", msg_text, order_id=order_id, inquiry_id=inquiry_id, now_dt=self.now())

        if inquiry_id:
            self.db.mark_inquiry_replied(inquiry_id, msg_text, now_dt=self.now())
            inq = self.db.get_inquiry(inquiry_id)
            svc_tag = inq["service_id"] if inq and inq.get("service_id") else ""
            svc_obj = config.SERVICES_BY_ID.get(svc_tag)
            if svc_obj and svc_obj.direct_contact:
                client_btns = [
                    [{"text": "💬 Ответить", "payload": f"cli:chat_inq:{inquiry_id}"}],
                    [{"text": "🏠 В меню", "payload": "cli:home"}],
                ]
            else:
                client_btns = [
                    [
                        {"text": "📅 Записаться", "payload": f"cli:book_inq:{inquiry_id}"},
                        {"text": "💬 Ответить", "payload": f"cli:chat_inq:{inquiry_id}"},
                    ],
                    [{"text": "🏠 В меню", "payload": "cli:home"}],
                ]
            hdr = f"{config.BRAND_NAME} (ответ по запросу #{inquiry_id}):"
        elif order_id:
            client_btns = [
                [{"text": "💬 Ответить", "payload": f"cli:chat_ord:{order_id}"}],
                [{"text": f"📋 Заказ #{order_id}", "payload": f"cli:ord:{order_id}"}],
            ]
            hdr = f"{config.BRAND_NAME} (по заказу #{order_id}):"
        else:
            client_btns = [
                [
                    {"text": "📅 Записаться", "payload": "cli:book"},
                    {"text": "💬 Ответить", "payload": "cli:chat"},
                ]
            ]
            hdr = f"{config.BRAND_NAME}:"

        await self.client.send_message(
            session,
            chat_id=target["chat_id"],
            user_id=target_uid,
            text=f"{hdr}\n\n{msg_text}",
            buttons=client_btns,
            media_tokens=images,
        )
        self.db.clear_state(uid)
        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text=f"✅ Ответ от лица «{config.BRAND_NAME}» отправлен клиенту.",
            buttons=[[{"text": "🔧 Кабинет мастера", "payload": "adm:home"}]],
        )

    async def _handle_admin_manual_block_note(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
    ) -> None:
        slot_date = data["slot_date"]
        slot_hour = int(data["slot_hour"])
        with_buf = bool(data.get("with_buf"))
        note = "Прямая запись" if text == "-" else text
        ok, msg = self.db.manual_block_slot(slot_date, slot_hour, note=note, with_buffer=with_buf)
        self.db.clear_state(uid)
        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text=("🔒 " + msg) if ok else ("⚠️ " + msg),
            buttons=[[{"text": f"📅 Вернуться к {_fmt_date_short(slot_date)}", "payload": f"adm:day:{slot_date}"}]],
        )

    async def _handle_admin_custom_duration(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
    ) -> None:
        m = re.search(r"(\d+)", text)
        if not m:
            await self.client.send_message(
                session,
                chat_id=chat_id,
                user_id=uid,
                text="Напишите число минут, например 45 или 90.",
            )
            return
        dur = max(1, min(int(m.group(1)), 720))
        await self._finish_admin_complete(session, uid, chat_id, "", int(data["order_id"]), dur)

    async def _handle_admin_close_range(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        text: str,
    ) -> None:
        try:
            start_d, end_d, note = _parse_date_range(text, self.now())
            dates, active_orders = self.db.close_day_range(start_d, end_d, note=note, now_dt=self.now())
        except ValueError as e:
            await self.client.send_message(
                session,
                chat_id=chat_id,
                user_id=uid,
                text=(
                    f"⚠️ {e}\n\n"
                    "Напишите период или одну дату, например:\n"
                    "• 01.01.2027 - 03.01.2027\n"
                    "• 01.01.2027 - 03.01.2027 Новогодние\n"
                    "• 25.12.2026 Выходной"
                ),
                buttons=[[{"text": "⬅️ Назад", "payload": "adm:closed"}]],
            )
            return

        self.db.clear_state(uid)
        span_txt = (
            _fmt_date_full(start_d)
            if start_d == end_d
            else f"{_fmt_date_full(start_d)} — {_fmt_date_full(end_d)} ({len(dates)} дн.)"
        )
        msg_lines = [f"🚫 Закрыто: {span_txt}", f"Причина: {note}"]
        if active_orders:
            msg_lines.append(
                f"\n⚠️ Внимание: на эти даты уже есть активные заказы ({len(active_orders)} шт.) — при необходимости отмените или перенесите их вручную."
            )
        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text="\n".join(msg_lines),
            buttons=[
                [{"text": "🚫 Выходные дни", "payload": "adm:closed"}],
                [
                    {"text": "📅 Расписание", "payload": "adm:daymenu"},
                    {"text": "🏠 Кабинет", "payload": "adm:home"},
                ],
            ],
        )

    # --- Client FSM text handlers ---

    async def _handle_client_inquiry_submit(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
        images: List[str],
    ) -> None:
        svc_id = data.get("service_id") or ""
        svc_title = data.get("service_title") or "Уточнение цены"
        is_direct = data.get("mode") == "direct"
        q_text = text or "[Фото задачи без текста]"
        user = self.db.get_user(uid) or {}
        inq = self.db.create_inquiry(
            client_user_id=uid,
            client_chat_id=chat_id,
            client_name=user.get("name", ""),
            client_username=user.get("username", ""),
            service_id=svc_id,
            service_title=svc_title,
            question=q_text,
            media_tokens=images,
            now_dt=self.now(),
        )
        log_prefix = "Заявка на связь" if is_direct else "Запрос цены"
        self.db.log_message(uid, "client", f"[{log_prefix} #{inq['id']}] {q_text}", inquiry_id=inq["id"], now_dt=self.now())
        self.db.clear_state(uid)

        svc_obj = config.SERVICES_BY_ID.get(svc_id)
        no_calendar = is_direct or bool(svc_obj and svc_obj.direct_contact)
        if is_direct:
            client_text = (
                f"Заявка #{inq['id']} передана мастеру {config.BRAND_NAME}.\n\n"
                "Мастер свяжется с вами прямо в этом чате."
            )
            m_header = f"📩 Новая заявка на связь #{inq['id']}"
            m_q_label = "Задача"
            m_btn_text = "💬 Ответить"
        elif no_calendar:
            client_text = (
                f"Запрос цены #{inq['id']} отправлен мастеру {config.BRAND_NAME}.\n\n"
                "Мастер посмотрит задачу и ответит вам прямо в этом чате."
            )
            m_header = f"💰 Новый запрос цены #{inq['id']}"
            m_q_label = "Вопрос"
            m_btn_text = "💬 Ответить ценой"
        else:
            client_text = (
                f"Запрос цены #{inq['id']} отправлен мастеру {config.BRAND_NAME}.\n\n"
                "Мастер посмотрит задачу и ответит вам прямо в этом чате, после ответа сразу сможете записаться."
            )
            m_header = f"💰 Новый запрос цены #{inq['id']}"
            m_q_label = "Вопрос"
            m_btn_text = "💬 Ответить ценой"

        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text=client_text,
            buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]],
        )

        who = _client_display(user.get("name", ""), user.get("username", ""), uid)
        m_text = (
            f"{m_header}\n"
            f"Категория: {svc_title}\n"
            f"Клиент: {who}\n\n"
            f"{m_q_label}:\n{q_text}"
        )
        m_btns = [
            [{"text": m_btn_text, "payload": f"adm:reply_inq:{inq['id']}"}] + _profile_buttons(user.get("username", ""))
        ]
        await self.notify_admins(session, m_text, buttons=m_btns, media_tokens=images)

    async def _handle_client_book_desc(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
    ) -> None:
        if not text:
            await self.client.send_message(
                session, chat_id=chat_id, user_id=uid, text="Напишите текстом, что нужно сделать (например: поменять смеситель)."
            )
            return
        data["description"] = text[:800]
        user = self.db.get_user(uid) or {}
        saved_addr = (user.get("address") or "").strip()
        self.db.set_state(uid, "cli_book_addr", data)
        btns: List[List[Dict[str, str]]] = []
        if saved_addr:
            btns.append([{"text": f"📍 Оставить: {saved_addr[:35]}", "payload": "cli:use_addr"}])
        btns.append([{"text": "❌ Отмена", "payload": "cli:home"}])
        await self.client.send_message(
            session,
            chat_id=chat_id,
            user_id=uid,
            text="Напишите адрес (улица, дом, квартира/подъезд):",
            buttons=btns,
        )

    async def _handle_client_book_addr(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
    ) -> None:
        if len(text) < 3:
            await self.client.send_message(session, chat_id=chat_id, user_id=uid, text="Укажите адрес чуть подробнее.")
            return
        data["address"] = text[:250]
        self.db.save_user_contact(uid, address=data["address"])
        await self._ask_client_phone(session, uid, chat_id, "", data)

    async def _ask_client_phone(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        data: Dict[str, Any],
    ) -> None:
        user = self.db.get_user(uid) or {}
        saved_phone = (user.get("phone") or "").strip()
        self.db.set_state(uid, "cli_book_phone", data)
        btns: List[List[Dict[str, str]]] = []
        if saved_phone:
            btns.append([{"text": f"📞 Оставить: {saved_phone}", "payload": "cli:use_phone"}])
        btns.append([{"text": "❌ Отмена", "payload": "cli:home"}])
        await self._reply(
            session,
            uid,
            chat_id,
            mid,
            "Укажите номер телефона для связи (например +7 999 123-45-67):",
            buttons=btns,
        )

    async def _handle_client_book_phone(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        data: Dict[str, Any],
        text: str,
    ) -> None:
        digits = re.sub(r"\D", "", text)
        if len(digits) < 6:
            await self.client.send_message(session, chat_id=chat_id, user_id=uid, text="Не похоже на номер телефона. Введите номер полностью:")
            return
        data["phone"] = text[:40]
        self.db.save_user_contact(uid, phone=data["phone"])
        await self._show_client_confirm(session, uid, chat_id, "", data)

    async def _show_client_confirm(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        data: Dict[str, Any],
    ) -> None:
        self.db.set_state(uid, "cli_book_confirm", data)
        txt = (
            "Проверьте заявку перед отправкой:\n\n"
            f"Услуга: {data['service_title']}\n"
            f"Когда: {_fmt_date_full(data['slot_date'])}, {int(data['slot_hour']):02d}:00\n"
            f"Адрес: {data['address']}\n"
            f"Телефон: {data['phone']}\n"
            f"Задача: {data['description']}"
        )
        btns = [
            [{"text": "✅ Подтвердить запись", "payload": "cli:confirm_book"}],
            [
                {"text": "🕐 Другое время", "payload": f"cli:dt:{data['slot_date']}"},
                {"text": "❌ Отмена", "payload": "cli:home"},
            ],
        ]
        await self._reply(session, uid, chat_id, mid, txt, buttons=btns)

    # --- Callbacks ---

    async def _on_callback(
        self,
        session: aiohttp.ClientSession,
        cid: str,
        uid: str,
        chat_id: str,
        mid: str,
        payload: str,
    ) -> None:
        if payload.startswith("adm:") and not self.db.is_admin(uid):
            await self.client.answer_callback(session, cid, notification="Доступ только для мастера")
            return

        if payload == "cli:home":
            self.db.clear_state(uid)
            await self.client.answer_callback(session, cid)
            text, btns = _main_client_menu(is_admin=self.db.is_admin(uid))
            await self._reply(session, uid, chat_id, mid, text, buttons=btns, parse_mode="markdown")
            return

        if payload.startswith("cli:"):
            await self._on_client_callback(session, cid, uid, chat_id, mid, payload)
        elif payload.startswith("adm:"):
            await self._on_admin_callback(session, cid, uid, chat_id, mid, payload)
        else:
            await self.client.answer_callback(session, cid)

    async def _on_client_callback(
        self,
        session: aiohttp.ClientSession,
        cid: str,
        uid: str,
        chat_id: str,
        mid: str,
        payload: str,
    ) -> None:
        parts = payload.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "inq":
            await self.client.answer_callback(session, cid)
            btns = [[{"text": s.title, "payload": f"cli:inq_svc:{s.id}"}] for s in config.SERVICES]
            btns.append([{"text": "⬅️ Назад", "payload": "cli:home"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                "Выберите категорию для расчёта цены:",
                buttons=btns,
            )
            return

        if action == "inq_svc" and len(parts) >= 3:
            svc_id = parts[2]
            svc = config.SERVICES_BY_ID.get(svc_id)
            title = svc.title if svc else "Доставка - Другие задачи"
            self.db.set_state(uid, "cli_inq_desc", {"service_id": svc_id, "service_title": title})
            await self.client.answer_callback(session, cid)
            prompt = (
                f"**Категория: {title}**\n\nОпишите задачу (можно прикрепить фото или ссылку). Мастер оценит объём и ответит прямо в этом чате:"
                if (svc and svc.direct_contact)
                else f"**Категория: {title}**\n\nОпишите, что нужно сделать (можно прикрепить фото). Мастер оценит объём и ответит ценой:"
            )
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                prompt,
                buttons=[[{"text": "❌ Отмена", "payload": "cli:home"}]],
                parse_mode="markdown",
            )
            return

        if action == "book":
            await self.client.answer_callback(session, cid)
            self.db.clear_state(uid)
            btns = [[{"text": s.title, "payload": f"cli:svc:{s.id}"}] for s in config.SERVICES]
            btns.append([{"text": "⬅️ Назад", "payload": "cli:home"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                "Выберите услугу для записи:",
                buttons=btns,
            )
            return

        if action == "book_inq" and len(parts) >= 3:
            inq = self.db.get_inquiry(int(parts[2]))
            await self.client.answer_callback(session, cid)
            if inq and inq.get("service_id") in config.SERVICES_BY_ID:
                svc = config.SERVICES_BY_ID[inq["service_id"]]
                if svc.direct_contact:
                    self.db.set_state(uid, "cli_chat", {"inquiry_id": inq["id"]})
                    await self._reply(
                        session,
                        uid,
                        chat_id,
                        mid,
                        f"**{svc.title}**\n\nПо этой услуге выбор даты и времени не нужен. Напишите сообщение или отправьте фото — мастер ответит прямо сюда:",
                        buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]],
                        parse_mode="markdown",
                    )
                    return
                self.db.set_state(
                    uid,
                    "cli_book_date",
                    {
                        "service_id": svc.id,
                        "service_title": svc.title,
                        "preset_desc": inq["question"],
                    },
                )
                if not _has_any_free_slot(self.db, self.now()):
                    await self._reply(
                        session,
                        uid,
                        chat_id,
                        mid,
                        "На ближайшие 14 дней свободных окон пока нет. Напишите мастеру, постараемся найти окно.",
                        buttons=[[{"text": "✉️ Написать", "payload": "cli:chat"}], [{"text": "🏠 В меню", "payload": "cli:home"}]],
                    )
                    return
                btns = _day_dates_buttons("cli:dt:", self.db, self.now(), for_admin=False)
                btns.append([{"text": "❌ Отмена", "payload": "cli:home"}])
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    f"**Услуга: {svc.title}**\nВыберите удобный день:",
                    buttons=btns,
                    parse_mode="markdown",
                )
            else:
                btns = [[{"text": s.title, "payload": f"cli:svc:{s.id}"}] for s in config.SERVICES]
                btns.append([{"text": "⬅️ Назад", "payload": "cli:home"}])
                await self._reply(session, uid, chat_id, mid, "Выберите услугу для записи:", buttons=btns)
            return

        if action == "svc" and len(parts) >= 3:
            svc = config.SERVICES_BY_ID.get(parts[2])
            if not svc:
                await self.client.answer_callback(session, cid, notification="Услуга не найдена")
                return
            await self.client.answer_callback(session, cid)
            if svc.direct_contact:
                self.db.set_state(
                    uid,
                    "cli_inq_desc",
                    {"service_id": svc.id, "service_title": svc.title, "mode": "direct"},
                )
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    f"**{svc.title}**\n\nЗдесь без календаря и времени — просто опишите задачу (можно прикрепить фото или ссылку). Передам мастеру, он свяжется с вами прямо в этом чате:",
                    buttons=[[{"text": "⬅️ Выбрать услугу", "payload": "cli:book"}, {"text": "❌ Отмена", "payload": "cli:home"}]],
                    parse_mode="markdown",
                )
                return
            self.db.set_state(uid, "cli_book_date", {"service_id": svc.id, "service_title": svc.title})
            if not _has_any_free_slot(self.db, self.now()):
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    "На ближайшие 14 дней свободных окон пока нет. Напишите мастеру, постараемся найти окно.",
                    buttons=[[{"text": "✉️ Написать", "payload": "cli:chat"}], [{"text": "🏠 В меню", "payload": "cli:home"}]],
                )
                return
            btns = _day_dates_buttons("cli:dt:", self.db, self.now(), for_admin=False)
            btns.append([{"text": "⬅️ Выбрать услугу", "payload": "cli:book"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"**Услуга: {svc.title}**\n{svc.hint}\n\nВыберите дату:",
                buttons=btns,
                parse_mode="markdown",
            )
            return

        if action == "dates":
            await self.client.answer_callback(session, cid)
            _, data = self.db.get_state(uid)
            svc_id = data.get("service_id")
            svc = config.SERVICES_BY_ID.get(svc_id) if svc_id else None
            if not svc:
                btns = [[{"text": s.title, "payload": f"cli:svc:{s.id}"}] for s in config.SERVICES]
                btns.append([{"text": "⬅️ Назад", "payload": "cli:home"}])
                await self._reply(session, uid, chat_id, mid, "Выберите услугу для записи:", buttons=btns)
                return
            if svc.direct_contact:
                self.db.set_state(
                    uid,
                    "cli_inq_desc",
                    {"service_id": svc.id, "service_title": svc.title, "mode": "direct"},
                )
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    f"**{svc.title}**\n\nЗдесь без календаря и времени — просто опишите задачу (можно прикрепить фото или ссылку). Передам мастеру, он свяжется с вами прямо в этом чате:",
                    buttons=[[{"text": "⬅️ Выбрать услугу", "payload": "cli:book"}, {"text": "❌ Отмена", "payload": "cli:home"}]],
                    parse_mode="markdown",
                )
                return
            self.db.set_state(uid, "cli_book_date", data)
            btns = _day_dates_buttons("cli:dt:", self.db, self.now(), for_admin=False)
            btns.append([{"text": "⬅️ Выбрать услугу", "payload": "cli:book"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"**Услуга: {svc.title}**\n{svc.hint}\n\nВыберите дату:",
                buttons=btns,
                parse_mode="markdown",
            )
            return

        if action == "dt_busy" and len(parts) >= 3:
            slot_date = parts[2]
            await self.client.answer_callback(session, cid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"**Дата: {_fmt_date_full(slot_date)}**\n\n"
                "На этот день свободного времени нет — запись закрыта.\n"
                "Выберите другую дату или напишите мастеру:",
                buttons=[
                    [{"text": "⬅️ Другая дата", "payload": "cli:dates"}],
                    [
                        {"text": "✉️ Написать", "payload": "cli:chat"},
                        {"text": "🏠 В меню", "payload": "cli:home"},
                    ],
                ],
                parse_mode="markdown",
            )
            return

        if action == "res_busy" and len(parts) >= 4:
            oid = parts[2]
            slot_date = parts[3]
            await self.client.answer_callback(session, cid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"**Дата: {_fmt_date_full(slot_date)}**\n\n"
                "На этот день свободного времени нет — запись закрыта.\n"
                "Выберите другую дату или напишите мастеру:",
                buttons=[
                    [{"text": "⬅️ Другая дата", "payload": f"cli:resch:{oid}"}],
                    [
                        {"text": "✉️ Написать", "payload": f"cli:chat_ord:{oid}"},
                        {"text": "🏠 В меню", "payload": "cli:home"},
                    ],
                ],
                parse_mode="markdown",
            )
            return

        if action == "dt" and len(parts) >= 3:
            slot_date = parts[2]
            _, data = self.db.get_state(uid)
            if not data.get("service_id"):
                await self.client.answer_callback(session, cid, notification="Начните запись заново")
                return
            free_hours = self.db.get_free_hours(slot_date, now_dt=self.now())
            await self.client.answer_callback(session, cid)
            if not free_hours:
                btns = _day_dates_buttons("cli:dt:", self.db, self.now(), for_admin=False)
                btns.append([{"text": "🏠 В меню", "payload": "cli:home"}])
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    f"На {_fmt_date_full(slot_date)} свободных часов уже нет. Выберите другой день:",
                    buttons=btns,
                )
                return
            data["slot_date"] = slot_date
            self.db.set_state(uid, "cli_book_hour", data)
            btns = []
            row: List[Dict[str, str]] = []
            for h in free_hours:
                row.append({"text": f"{h:02d}:00", "payload": f"cli:hr:{slot_date}:{h:02d}"})
                if len(row) == 3:
                    btns.append(row)
                    row = []
            if row:
                btns.append(row)
            btns.append([{"text": "⬅️ Другая дата", "payload": f"cli:svc:{data['service_id']}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Дата: {_fmt_date_full(slot_date)}\nВыберите свободное время:",
                buttons=btns,
            )
            return

        if action == "hr" and len(parts) >= 4:
            slot_date = parts[2]
            slot_hour = int(parts[3])
            _, data = self.db.get_state(uid)
            if not data.get("service_id"):
                await self.client.answer_callback(session, cid, notification="Начните запись заново")
                return
            free = self.db.get_free_hours(slot_date, now_dt=self.now())
            if slot_hour not in free:
                if not is_slot_bookable_time(slot_date, slot_hour, now_dt=self.now()):
                    note = (
                        f"Запись закрыта (нужно минимум за {config.MIN_BOOKING_LEAD_MINUTES} мин)"
                        if config.MIN_BOOKING_LEAD_MINUTES > 0
                        else "Это время уже прошло"
                    )
                    await self.client.answer_callback(session, cid, notification=note)
                else:
                    await self.client.answer_callback(session, cid, notification="Этот час уже занят")
                return
            data["slot_date"] = slot_date
            data["slot_hour"] = slot_hour
            await self.client.answer_callback(session, cid)
            if data.get("preset_desc"):
                data["description"] = str(data.pop("preset_desc"))[:800]
                user = self.db.get_user(uid) or {}
                saved_addr = (user.get("address") or "").strip()
                self.db.set_state(uid, "cli_book_addr", data)
                btns = []
                if saved_addr:
                    btns.append([{"text": f"📍 Оставить: {saved_addr[:35]}", "payload": "cli:use_addr"}])
                btns.append([{"text": "❌ Отмена", "payload": "cli:home"}])
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    f"Время: {_fmt_date_full(slot_date)} в {slot_hour:02d}:00\n\nНапишите адрес (улица, дом, квартира/подъезд):",
                    buttons=btns,
                )
            else:
                self.db.set_state(uid, "cli_book_desc", data)
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    f"Время: {_fmt_date_full(slot_date)} в {slot_hour:02d}:00\n\nОпишите, что именно нужно сделать:",
                    buttons=[[{"text": "❌ Отмена", "payload": "cli:home"}]],
                )
            return

        if action == "use_addr":
            _, data = self.db.get_state(uid)
            user = self.db.get_user(uid) or {}
            addr = (user.get("address") or "").strip()
            if not addr:
                await self.client.answer_callback(session, cid, notification="Сохранённого адреса нет")
                return
            data["address"] = addr
            await self.client.answer_callback(session, cid)
            await self._ask_client_phone(session, uid, chat_id, mid, data)
            return

        if action == "use_phone":
            _, data = self.db.get_state(uid)
            user = self.db.get_user(uid) or {}
            phone = (user.get("phone") or "").strip()
            if not phone:
                await self.client.answer_callback(session, cid, notification="Сохранённого телефона нет")
                return
            data["phone"] = phone
            await self.client.answer_callback(session, cid)
            await self._show_client_confirm(session, uid, chat_id, mid, data)
            return

        if action == "confirm_book":
            state, data = self.db.get_state(uid)
            if state != "cli_book_confirm":
                await self.client.answer_callback(session, cid, notification="Черновик заявки не найден")
                return
            user = self.db.get_user(uid) or {}
            order = self.db.book_order_atomic(
                client_user_id=uid,
                client_chat_id=chat_id,
                client_name=user.get("name", ""),
                client_username=user.get("username", ""),
                service_id=data["service_id"],
                service_title=data["service_title"],
                description=data["description"],
                address=data["address"],
                phone=data["phone"],
                slot_date=data["slot_date"],
                slot_hour=int(data["slot_hour"]),
                now_dt=self.now(),
            )
            if order is None:
                expired = not is_slot_bookable_time(data["slot_date"], int(data["slot_hour"]), now_dt=self.now())
                note = "Запись на это время уже закрыта" if expired else "Это время только что заняли"
                body_msg = (
                    "Запись на это время уже закрыта. Выберите другой день или час:"
                    if expired
                    else "Это окно только что заняли. Выберите другой день или час:"
                )
                await self.client.answer_callback(session, cid, notification=note)
                btns = _day_dates_buttons("cli:dt:", self.db, self.now(), for_admin=False)
                btns.append([{"text": "🏠 В меню", "payload": "cli:home"}])
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    body_msg,
                    buttons=btns,
                )
                return

            self.db.clear_state(uid)
            await self.client.answer_callback(session, cid, notification="Заявка отправлена!")
            c_txt, c_btns = _order_card_for_client(order)
            await self._reply(session, uid, chat_id, mid, f"Заявка создана!\n\n{c_txt}", buttons=c_btns)

            m_txt, m_btns = _order_card_for_master(self.db, order)
            await self.notify_admins(session, f"🆕 Новая заявка!\n\n{m_txt}", buttons=m_btns)
            return

        if action == "orders":
            await self.client.answer_callback(session, cid)
            orders = self.db.list_orders_for_client(uid, limit=10)
            if not orders:
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    "У вас пока нет заявок.",
                    buttons=[[{"text": "📅 Записаться", "payload": "cli:book"}, {"text": "🏠 В меню", "payload": "cli:home"}]],
                )
                return
            btns = [
                [
                    {
                        "text": f"#{o['id']} · {_fmt_date_short(o['slot_date'])} {int(o['slot_hour']):02d}:00 · {o['service_title'][:18]}",
                        "payload": f"cli:ord:{o['id']}",
                    }
                ]
                for o in orders
            ]
            btns.append([{"text": "🏠 В меню", "payload": "cli:home"}])
            await self._reply(session, uid, chat_id, mid, "Ваши заявки:", buttons=btns)
            return

        if action == "ord" and len(parts) >= 3:
            o = self.db.get_order(int(parts[2]))
            await self.client.answer_callback(session, cid)
            if not o or str(o["client_user_id"]) != uid:
                await self._reply(session, uid, chat_id, mid, "Заявка не найдена.", buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]])
                return
            txt, btns = _order_card_for_client(o)
            await self._reply(session, uid, chat_id, mid, txt, buttons=btns)
            return

        if action in ("chat", "chat_ord", "chat_inq"):
            ctx: Dict[str, Any] = {}
            if action == "chat_ord" and len(parts) >= 3:
                ctx["order_id"] = int(parts[2])
            if action == "chat_inq" and len(parts) >= 3:
                ctx["inquiry_id"] = int(parts[2])
            self.db.set_state(uid, "cli_chat", ctx)
            await self.client.answer_callback(session, cid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                "Напишите сообщение или отправьте фото — мастер получит его в боте и ответит вам прямо сюда.",
                buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]],
            )
            return

        if action == "cancel" and len(parts) >= 3:
            oid = int(parts[2])
            o = self.db.get_order(oid)
            if not o or str(o["client_user_id"]) != uid or o["status"] not in ("pending", "accepted"):
                await self.client.answer_callback(session, cid, notification="Эту заявку уже нельзя отменить")
                return
            self.db.set_state(uid, "cli_cancel_reason", {"order_id": oid})
            await self.client.answer_callback(session, cid)
            btns = [[{"text": r, "payload": f"cli:canr:{oid}:{idx}"}] for idx, r in enumerate(CLIENT_CANCEL_REASONS)]
            btns.append([{"text": "⬅️ Назад", "payload": f"cli:ord:{oid}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Укажите причину отмены заказа #{oid} (выберите кнопку или напишите текстом):",
                buttons=btns,
            )
            return

        if action == "canr" and len(parts) >= 4:
            oid = int(parts[2])
            reason = CLIENT_CANCEL_REASONS[int(parts[3])]
            await self.client.answer_callback(session, cid)
            await self._finish_client_cancel(session, uid, chat_id, mid, oid, reason)
            return

        if action == "resch" and len(parts) >= 3:
            oid = int(parts[2])
            o = self.db.get_order(oid)
            if not o or str(o["client_user_id"]) != uid or o["status"] not in ("pending", "accepted"):
                await self.client.answer_callback(session, cid, notification="Этот заказ нельзя перенести")
                return
            await self.client.answer_callback(session, cid)
            btns = _day_dates_buttons(f"cli:resdt:{oid}:", self.db, self.now(), for_admin=False)
            btns.append([{"text": "⬅️ Назад", "payload": f"cli:ord:{oid}"}])
            await self._reply(session, uid, chat_id, mid, f"Перенос заказа #{oid}. Выберите новую дату:", buttons=btns)
            return

        if action == "resdt" and len(parts) >= 4:
            oid = int(parts[2])
            new_date = parts[3]
            free = self.db.get_free_hours(new_date, now_dt=self.now())
            await self.client.answer_callback(session, cid)
            btns = []
            row: List[Dict[str, str]] = []
            for h in free:
                row.append({"text": f"{h:02d}:00", "payload": f"cli:reshr:{oid}:{new_date}:{h:02d}"})
                if len(row) == 3:
                    btns.append(row)
                    row = []
            if row:
                btns.append(row)
            btns.append([{"text": "⬅️ Другая дата", "payload": f"cli:resch:{oid}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Перенос заказа #{oid} на {_fmt_date_full(new_date)}. Выберите время:",
                buttons=btns,
            )
            return

        if action == "reshr" and len(parts) >= 5:
            oid = int(parts[2])
            new_date = parts[3]
            new_hour = int(parts[4])
            if new_hour not in self.db.get_free_hours(new_date, now_dt=self.now()):
                note = (
                    "Запись на это время уже закрыта"
                    if not is_slot_bookable_time(new_date, new_hour, now_dt=self.now())
                    else "Этот час уже занят"
                )
                await self.client.answer_callback(session, cid, notification=note)
                return
            self.db.set_state(uid, "cli_res_reason", {"order_id": oid, "new_date": new_date, "new_hour": new_hour})
            await self.client.answer_callback(session, cid)
            btns = [[{"text": r, "payload": f"cli:resr:{idx}"}] for idx, r in enumerate(RESCHEDULE_REASONS)]
            btns.append([{"text": "⬅️ Назад", "payload": f"cli:ord:{oid}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Перенос #{oid} на {_fmt_date_full(new_date)} {new_hour:02d}:00.\nУкажите причину переноса (кнопка или текстом):",
                buttons=btns,
            )
            return

        if action == "resr" and len(parts) >= 3:
            _, data = self.db.get_state(uid)
            reason = RESCHEDULE_REASONS[int(parts[2])]
            await self.client.answer_callback(session, cid)
            await self._finish_client_reschedule(session, uid, chat_id, mid, data, reason)
            return

        await self.client.answer_callback(session, cid)

    async def _finish_client_cancel(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        oid: int,
        reason: str,
    ) -> None:
        o = self.db.get_order(oid)
        if not o or str(o["client_user_id"]) != uid:
            self.db.clear_state(uid)
            return
        updated = self.db.cancel_order(oid, cancelled_by="client", reason=reason, now_dt=self.now())
        self.db.clear_state(uid)
        if not updated:
            await self._reply(session, uid, chat_id, mid, "Заказ уже закрыт.", buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]])
            return
        await self._reply(
            session,
            uid,
            chat_id,
            mid,
            f"Заказ #{oid} отменён. Причина: {reason}",
            buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]],
        )
        who = _client_display(updated["client_name"], updated["client_username"], uid)
        await self.notify_admins(
            session,
            (
                f"❌ Клиент отменил заказ #{oid}\n"
                f"Было: {_fmt_date_full(updated['slot_date'])}, {int(updated['slot_hour']):02d}:00\n"
                f"Услуга: {updated['service_title']}\n"
                f"Клиент: {who}\n"
                f"Причина: {reason}\n\n"
                "Слот и запас +1 ч автоматически освобождены."
            ),
            buttons=[[{"text": "📅 Расписание", "payload": f"adm:day:{updated['slot_date']}"}]],
        )

    async def _finish_client_reschedule(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        data: Dict[str, Any],
        reason: str,
    ) -> None:
        if "order_id" not in data:
            self.db.clear_state(uid)
            return
        oid = int(data["order_id"])
        old = self.db.get_order(oid)
        if not old or str(old["client_user_id"]) != uid:
            self.db.clear_state(uid)
            return
        updated, msg = self.db.reschedule_order(
            oid, data["new_date"], int(data["new_hour"]), reason=reason, now_dt=self.now()
        )
        self.db.clear_state(uid)
        if not updated:
            await self._reply(session, uid, chat_id, mid, f"Не удалось перенести: {msg}", buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]])
            return
        c_txt, c_btns = _order_card_for_client(updated)
        await self._reply(session, uid, chat_id, mid, f"Запись перенесена!\n\n{c_txt}", buttons=c_btns)
        who = _client_display(updated["client_name"], updated["client_username"], uid)
        m_txt, m_btns = _order_card_for_master(self.db, updated)
        await self.notify_admins(
            session,
            (
                f"🔄 Клиент перенёс заказ #{oid}\n"
                f"Было: {_fmt_date_full(old['slot_date'])}, {int(old['slot_hour']):02d}:00\n"
                f"Стало: {_fmt_date_full(updated['slot_date'])}, {int(updated['slot_hour']):02d}:00\n"
                f"Причина: {reason}\nКлиент: {who}\n\n{m_txt}"
            ),
            buttons=m_btns,
        )

    # --- Admin callbacks ---

    async def _on_admin_callback(
        self,
        session: aiohttp.ClientSession,
        cid: str,
        uid: str,
        chat_id: str,
        mid: str,
        payload: str,
    ) -> None:
        parts = payload.split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "home":
            self.db.clear_state(uid)
            await self.client.answer_callback(session, cid)
            txt, btns = _master_home_menu(self.db, self.now())
            await self._reply(session, uid, chat_id, mid, txt, buttons=btns, parse_mode="markdown")
            return

        if action == "orders":
            self.db.clear_state(uid)
            await self.client.answer_callback(session, cid)
            orders = self.db.list_active_orders(limit=25)
            if not orders:
                await self._reply(
                    session,
                    uid,
                    chat_id,
                    mid,
                    "Активных заявок сейчас нет.",
                    buttons=[[{"text": "📅 Расписание", "payload": f"adm:day:{self.now().strftime('%Y-%m-%d')}"}, {"text": "🏠 Кабинет", "payload": "adm:home"}]],
                )
                return
            btns = [
                [
                    {
                        "text": f"{'⏳' if o['status']=='pending' else '✅'} #{o['id']} · {_fmt_date_short(o['slot_date'])} {int(o['slot_hour']):02d}:00 · {o['service_title'][:16]}",
                        "payload": f"adm:ord:{o['id']}",
                    }
                ]
                for o in orders
            ]
            btns.append([{"text": "🏠 Кабинет", "payload": "adm:home"}])
            await self._reply(session, uid, chat_id, mid, "Активные заявки:", buttons=btns)
            return

        if action == "ord" and len(parts) >= 3:
            o = self.db.get_order(int(parts[2]))
            await self.client.answer_callback(session, cid)
            if not o:
                await self._reply(session, uid, chat_id, mid, "Заказ не найден.", buttons=[[{"text": "🏠 Кабинет", "payload": "adm:home"}]])
                return
            txt, btns = _order_card_for_master(self.db, o)
            await self._reply(session, uid, chat_id, mid, txt, buttons=btns)
            return

        if action == "acc" and len(parts) >= 3:
            oid = int(parts[2])
            updated = self.db.accept_order(oid, now_dt=self.now())
            if not updated:
                await self.client.answer_callback(session, cid, notification="Заказ уже обработан")
                return
            await self.client.answer_callback(session, cid, notification=f"Заказ #{oid} принят")
            txt, btns = _order_card_for_master(self.db, updated)
            await self._reply(session, uid, chat_id, mid, txt, buttons=btns)
            await self.client.send_message(
                session,
                chat_id=updated["client_chat_id"],
                user_id=updated["client_user_id"],
                text=(
                    f"{config.BRAND_NAME}: ваша заявка #{oid} принята!\n\n"
                    f"Услуга: {updated['service_title']}\n"
                    f"Ждите мастера {_fmt_date_full(updated['slot_date'])} в {int(updated['slot_hour']):02d}:00."
                ),
                buttons=[[{"text": f"📋 Заказ #{oid}", "payload": f"cli:ord:{oid}"}]],
            )
            return

        if action == "freebuf" and len(parts) >= 3:
            oid = int(parts[2])
            removed = self.db.release_order_buffer(oid)
            await self.client.answer_callback(
                session,
                cid,
                notification="Запасной слот освобождён" if removed else "Запасной слот уже свободен",
            )
            o = self.db.get_order(oid)
            if o:
                txt, btns = _order_card_for_master(self.db, o)
                await self._reply(session, uid, chat_id, mid, txt, buttons=btns)
            return

        if action == "fin" and len(parts) >= 3:
            oid = int(parts[2])
            o = self.db.get_order(oid)
            if not o or o["status"] not in ("pending", "accepted"):
                await self.client.answer_callback(session, cid, notification="Заказ уже завершён или отменён")
                return
            est = self.db.estimate_duration_minutes(o, self.now())
            await self.client.answer_callback(session, cid)
            btns = [
                [
                    {"text": f"⏱ Авто ({_fmt_duration(est)})", "payload": f"adm:findur:{oid}:{est}"},
                    {"text": "30 мин", "payload": f"adm:findur:{oid}:30"},
                ],
                [
                    {"text": "1 ч", "payload": f"adm:findur:{oid}:60"},
                    {"text": "1 ч 30 мин", "payload": f"adm:findur:{oid}:90"},
                    {"text": "2 ч", "payload": f"adm:findur:{oid}:120"},
                ],
                [{"text": "⌨️ Ввести своё (мин)", "payload": f"adm:fincust:{oid}"}],
                [{"text": "⬅️ Назад", "payload": f"adm:ord:{oid}"}],
            ]
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Завершение заказа #{oid} ({o['service_title']}).\nСколько времени ушло на работу?",
                buttons=btns,
            )
            return

        if action == "findur" and len(parts) >= 4:
            oid = int(parts[2])
            dur = int(parts[3])
            await self.client.answer_callback(session, cid)
            await self._finish_admin_complete(session, uid, chat_id, mid, oid, dur)
            return

        if action == "fincust" and len(parts) >= 3:
            oid = int(parts[2])
            self.db.set_state(uid, "adm_fin_dur", {"order_id": oid})
            await self.client.answer_callback(session, cid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Напишите длительность выполнения заказа #{oid} в минутах (например 45):",
                buttons=[[{"text": "⬅️ Назад", "payload": f"adm:ord:{oid}"}]],
            )
            return

        if action == "can" and len(parts) >= 3:
            oid = int(parts[2])
            self.db.set_state(uid, "adm_cancel_reason", {"order_id": oid})
            await self.client.answer_callback(session, cid)
            btns = [[{"text": r, "payload": f"adm:canr:{oid}:{idx}"}] for idx, r in enumerate(MASTER_CANCEL_REASONS)]
            btns.append([{"text": "⬅️ Назад", "payload": f"adm:ord:{oid}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Укажите причину отмены заказа #{oid} (кнопка или напишите свой текст):",
                buttons=btns,
            )
            return

        if action == "canr" and len(parts) >= 4:
            oid = int(parts[2])
            reason = MASTER_CANCEL_REASONS[int(parts[3])]
            await self.client.answer_callback(session, cid)
            await self._finish_admin_cancel(session, uid, chat_id, mid, oid, reason)
            return

        if action == "res" and len(parts) >= 3:
            oid = int(parts[2])
            await self.client.answer_callback(session, cid)
            btns = _day_dates_buttons(f"adm:resdt:{oid}:", self.db, self.now(), for_admin=True)
            btns.append([{"text": "⬅️ Назад", "payload": f"adm:ord:{oid}"}])
            await self._reply(session, uid, chat_id, mid, f"Перенос заказа #{oid}. Выберите новую дату:", buttons=btns)
            return

        if action == "resdt" and len(parts) >= 4:
            oid = int(parts[2])
            new_date = parts[3]
            # Master can reschedule to any non-past hour without the client 60-min lead cutoff
            free = self.db.get_free_hours(new_date, now_dt=self.now(), min_lead_minutes=0)
            await self.client.answer_callback(session, cid)
            btns = []
            row: List[Dict[str, str]] = []
            for h in free:
                row.append({"text": f"{h:02d}:00", "payload": f"adm:reshr:{oid}:{new_date}:{h:02d}"})
                if len(row) == 3:
                    btns.append(row)
                    row = []
            if row:
                btns.append(row)
            btns.append([{"text": "⬅️ Другая дата", "payload": f"adm:res:{oid}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Перенос заказа #{oid} на {_fmt_date_full(new_date)}. Свободные часы:",
                buttons=btns,
            )
            return

        if action == "reshr" and len(parts) >= 5:
            oid = int(parts[2])
            new_date = parts[3]
            new_hour = int(parts[4])
            self.db.set_state(uid, "adm_res_reason", {"order_id": oid, "new_date": new_date, "new_hour": new_hour})
            await self.client.answer_callback(session, cid)
            btns = [[{"text": r, "payload": f"adm:resr:{idx}"}] for idx, r in enumerate(RESCHEDULE_REASONS)]
            btns.append([{"text": "⬅️ Назад", "payload": f"adm:ord:{oid}"}])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Перенос заказа #{oid} на {_fmt_date_full(new_date)} {new_hour:02d}:00.\nУкажите причину переноса (кнопка или текстом):",
                buttons=btns,
            )
            return

        if action == "resr" and len(parts) >= 3:
            _, data = self.db.get_state(uid)
            reason = RESCHEDULE_REASONS[int(parts[2])]
            await self.client.answer_callback(session, cid)
            await self._finish_admin_reschedule(session, uid, chat_id, mid, data, reason)
            return

        if action == "daymenu":
            await self.client.answer_callback(session, cid)
            btns = _day_dates_buttons("adm:day:", self.db, self.now(), for_admin=True)
            btns.append([{"text": "🚫 Выходные / период", "payload": "adm:closed"}])
            btns.append([{"text": "🏠 Кабинет", "payload": "adm:home"}])
            await self._reply(session, uid, chat_id, mid, "Выберите дату для просмотра расписания:", buttons=btns)
            return

        if action == "closed":
            self.db.clear_state(uid)
            await self.client.answer_callback(session, cid)
            await self._show_admin_closed_days(session, uid, chat_id, mid)
            return

        if action == "close_range":
            self.db.set_state(uid, "adm_close_range", {})
            await self.client.answer_callback(session, cid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                "Напишите период или одну дату, которую нужно закрыть для клиентов:\n\n"
                "Примеры:\n"
                "• 01.01.2027 - 03.01.2027\n"
                "• 01.01.2027 - 03.01.2027 Новогодние выходные\n"
                "• 25.12.2026 Выходной\n\n"
                "Клиенты будут видеть эти даты в календаре как «занято», выбрать время на них не смогут.",
                buttons=[[{"text": "⬅️ Назад", "payload": "adm:closed"}]],
            )
            return

        if action == "unclose" and len(parts) >= 4:
            self.db.open_day_range(parts[2], parts[3])
            await self.client.answer_callback(session, cid, notification="Даты открыты")
            await self._show_admin_closed_days(session, uid, chat_id, mid, notice="🔓 Даты снова открыты для записи.")
            return

        if action == "closeday" and len(parts) >= 3:
            slot_date = parts[2]
            self.db.close_day_range(slot_date, slot_date, note="Выходной", now_dt=self.now())
            await self.client.answer_callback(session, cid, notification="День закрыт")
            await self._show_admin_day(session, uid, chat_id, mid, slot_date)
            return

        if action == "openday" and len(parts) >= 3:
            slot_date = parts[2]
            self.db.open_day(slot_date)
            await self.client.answer_callback(session, cid, notification="День открыт")
            await self._show_admin_day(session, uid, chat_id, mid, slot_date)
            return

        if action == "day" and len(parts) >= 3:
            slot_date = parts[2]
            back_oid = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else None
            await self.client.answer_callback(session, cid)
            await self._show_admin_day(session, uid, chat_id, mid, slot_date, back_order_id=back_oid)
            return

        if action == "slot" and len(parts) >= 4:
            slot_date = parts[2]
            slot_hour = int(parts[3])
            await self.client.answer_callback(session, cid)
            await self._show_admin_slot(session, uid, chat_id, mid, slot_date, slot_hour)
            return

        if action in ("blk1", "blk2") and len(parts) >= 4:
            slot_date = parts[2]
            slot_hour = int(parts[3])
            with_buf = action == "blk2"
            self.db.set_state(
                uid,
                "adm_manual_note",
                {"slot_date": slot_date, "slot_hour": slot_hour, "with_buf": with_buf},
            )
            await self.client.answer_callback(session, cid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Занять {_fmt_date_full(slot_date)} {slot_hour:02d}:00"
                + (" (+1 ч запас)" if with_buf else "")
                + ".\nНапишите заметку (кто записался или адрес), либо «-» без заметки:",
                buttons=[[{"text": "Без заметки", "payload": f"adm:blkfast:{slot_date}:{slot_hour:02d}:{int(with_buf)}"}]],
            )
            return

        if action == "blkfast" and len(parts) >= 5:
            slot_date = parts[2]
            slot_hour = int(parts[3])
            with_buf = parts[4] == "1"
            ok, msg = self.db.manual_block_slot(slot_date, slot_hour, note="Прямая запись", with_buffer=with_buf)
            await self.client.answer_callback(session, cid, notification=msg)
            await self._show_admin_day(session, uid, chat_id, mid, slot_date)
            return

        if action == "unblk" and len(parts) >= 4:
            slot_date = parts[2]
            slot_hour = int(parts[3])
            ok, msg = self.db.release_slot(slot_date, slot_hour)
            await self.client.answer_callback(session, cid, notification=msg)
            await self._show_admin_day(session, uid, chat_id, mid, slot_date)
            return

        if action == "dialogs":
            await self.client.answer_callback(session, cid)
            inqs = self.db.list_open_inquiries(limit=8)
            dlgs = self.db.list_recent_dialogs(limit=8)
            lines = ["💬 Диалоги и запросы цены"]
            btns: List[List[Dict[str, str]]] = []
            if inqs:
                lines.append("\nОткрытые запросы:")
                for q in inqs:
                    svc_obj = config.SERVICES_BY_ID.get(q.get("service_id") or "")
                    is_direct_svc = bool(svc_obj and svc_obj.direct_contact)
                    q_icon = "📩" if is_direct_svc else "💰"
                    lines.append(f"• Запрос #{q['id']} ({q['service_title']}): {q['question'][:60]}")
                    btns.append([{"text": f"{q_icon} Ответить на #{q['id']}", "payload": f"adm:reply_inq:{q['id']}"}])
            if dlgs:
                lines.append("\nНедавние переписки:")
                for d in dlgs:
                    label = d["name"] or d["user_id"]
                    if d["username"]:
                        label += f" (@{d['username']})"
                    lines.append(f"• {label}: {(d['last_text'] or '')[:50]}")
                    btns.append(
                        [{"text": f"💬 Ответить {label[:18]}", "payload": f"adm:msg:{d['user_id']}:0"}]
                        + _profile_buttons(d.get("username", ""))
                    )
            if not inqs and not dlgs:
                lines.append("\nПока сообщений нет.")
            btns.append([{"text": "🏠 Кабинет", "payload": "adm:home"}])
            await self._reply(session, uid, chat_id, mid, "\n".join(lines), buttons=btns)
            return

        if action == "reply_inq" and len(parts) >= 3:
            inq_id = int(parts[2])
            inq = self.db.get_inquiry(inq_id)
            if not inq:
                await self.client.answer_callback(session, cid, notification="Запрос не найден")
                return
            self.db.set_state(
                uid,
                "adm_reply_msg",
                {"target_uid": inq["client_user_id"], "inquiry_id": inq_id, "order_id": 0},
            )
            await self.client.answer_callback(session, cid)
            who = _client_display(inq["client_name"], inq["client_username"], inq["client_user_id"])
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Ответ на запрос #{inq_id} от {who}\nКатегория: {inq['service_title']}\nВопрос: {inq['question']}\n\nНапишите ответ (уйдёт от имени {config.BRAND_NAME}):",
                buttons=[[{"text": "❌ Отмена", "payload": "adm:home"}]],
            )
            return

        if action == "msg" and len(parts) >= 4:
            target_uid = parts[2]
            oid = int(parts[3])
            target = self.db.get_user(target_uid)
            if not target:
                await self.client.answer_callback(session, cid, notification="Клиент не найден")
                return
            self.db.set_state(uid, "adm_reply_msg", {"target_uid": target_uid, "order_id": oid, "inquiry_id": 0})
            await self.client.answer_callback(session, cid)
            who = _client_display(target.get("name", ""), target.get("username", ""), target_uid)
            await self._reply(
                session,
                uid,
                chat_id,
                mid,
                f"Напишите сообщение для {who} (клиент увидит от лица {config.BRAND_NAME}):",
                buttons=[[{"text": "❌ Отмена", "payload": "adm:home"}]],
            )
            return

        if action == "sum" and len(parts) >= 3:
            period = parts[2]
            await self.client.answer_callback(session, cid)
            await self._show_admin_summary(session, uid, chat_id, mid, period)
            return

        await self.client.answer_callback(session, cid)

    async def _finish_admin_complete(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        oid: int,
        dur_minutes: int,
    ) -> None:
        updated = self.db.complete_order(oid, duration_minutes=dur_minutes, now_dt=self.now())
        self.db.clear_state(uid)
        if not updated:
            await self._reply(session, uid, chat_id, mid, "Заказ уже завершён или отменён.", buttons=[[{"text": "🏠 Кабинет", "payload": "adm:home"}]])
            return
        txt, btns = _order_card_for_master(self.db, updated)
        await self._reply(
            session,
            uid,
            chat_id,
            mid,
            f"🏁 Заказ #{oid} завершён ({_fmt_duration(updated['duration_minutes'])}).\nОн уже добавлен в расписание и сводку.\n\n{txt}",
            buttons=btns,
        )
        await self.client.send_message(
            session,
            chat_id=updated["client_chat_id"],
            user_id=updated["client_user_id"],
            text=(
                f"{config.BRAND_NAME}: заказ #{oid} выполнен!\n"
                f"Услуга: {updated['service_title']}\n"
                f"Время работы: {_fmt_duration(updated['duration_minutes'])}\n\n"
                "Спасибо за обращение! Если появятся новые задачи, пишите в этот чат."
            ),
            buttons=[[{"text": "🏠 В меню", "payload": "cli:home"}]],
        )

    async def _finish_admin_cancel(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        oid: int,
        reason: str,
    ) -> None:
        updated = self.db.cancel_order(oid, cancelled_by="master", reason=reason, now_dt=self.now())
        self.db.clear_state(uid)
        if not updated:
            await self._reply(session, uid, chat_id, mid, "Заказ уже закрыт.", buttons=[[{"text": "🏠 Кабинет", "payload": "adm:home"}]])
            return
        await self._reply(
            session,
            uid,
            chat_id,
            mid,
            f"❌ Заказ #{oid} отменён ({reason}). Слот освобождён.",
            buttons=[[{"text": "📅 Расписание", "payload": f"adm:day:{updated['slot_date']}"}, {"text": "🏠 Кабинет", "payload": "adm:home"}]],
        )
        await self.client.send_message(
            session,
            chat_id=updated["client_chat_id"],
            user_id=updated["client_user_id"],
            text=(
                f"{config.BRAND_NAME}: заказ #{oid} ({_fmt_date_full(updated['slot_date'])}, "
                f"{int(updated['slot_hour']):02d}:00) отменён.\n"
                f"Причина: {reason}\n\nВы можете выбрать другое время или написать мастеру."
            ),
            buttons=[
                [
                    {"text": "📅 Записаться на другое время", "payload": "cli:book"},
                    {"text": "💬 Ответить", "payload": f"cli:chat_ord:{oid}"},
                ]
            ],
        )

    async def _finish_admin_reschedule(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        data: Dict[str, Any],
        reason: str,
    ) -> None:
        if "order_id" not in data:
            self.db.clear_state(uid)
            return
        oid = int(data["order_id"])
        old = self.db.get_order(oid)
        updated, msg = self.db.reschedule_order(
            oid, data["new_date"], int(data["new_hour"]), reason=reason, now_dt=self.now(), min_lead_minutes=0
        )
        self.db.clear_state(uid)
        if not updated:
            await self._reply(session, uid, chat_id, mid, f"Не удалось перенести: {msg}", buttons=[[{"text": "🏠 Кабинет", "payload": "adm:home"}]])
            return
        txt, btns = _order_card_for_master(self.db, updated)
        await self._reply(session, uid, chat_id, mid, f"🔄 Заказ #{oid} перенесён!\n\n{txt}", buttons=btns)
        await self.client.send_message(
            session,
            chat_id=updated["client_chat_id"],
            user_id=updated["client_user_id"],
            text=(
                f"{config.BRAND_NAME}: мастер перенёс заказ #{oid}.\n"
                f"Было: {_fmt_date_full(old['slot_date'])}, {int(old['slot_hour']):02d}:00\n"
                f"Новое время: {_fmt_date_full(updated['slot_date'])}, {int(updated['slot_hour']):02d}:00\n"
                f"Причина: {reason}"
            ),
            buttons=[
                [
                    {"text": "💬 Ответить", "payload": f"cli:chat_ord:{oid}"},
                    {"text": "❌ Отменить", "payload": f"cli:cancel:{oid}"},
                ]
            ],
        )

    async def _show_admin_closed_days(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        notice: str = "",
    ) -> None:
        today = self.now().strftime("%Y-%m-%d")
        rows = self.db.list_closed_days(from_date=today)
        ranges = _group_closed_ranges(rows)
        lines: List[str] = []
        if notice:
            lines.append(notice)
            lines.append("")
        lines.append("🚫 Закрытые дни и периоды:")
        btns: List[List[Dict[str, str]]] = []
        if not ranges:
            lines.append("Пока ничего не закрыто — все дни работают по обычному расписанию 08:00–20:00.")
        else:
            for r in ranges[:12]:
                s, e, note = r["start"], r["end"], r["note"]
                if s == e:
                    lines.append(f"• {_fmt_date_full(s)} — {note}")
                    btn_lbl = f"🔓 Открыть {_fmt_date_short(s)}"
                else:
                    s_dt = datetime.strptime(s, "%Y-%m-%d")
                    e_dt = datetime.strptime(e, "%Y-%m-%d")
                    cnt = (e_dt.date() - s_dt.date()).days + 1
                    lines.append(f"• {s_dt.strftime('%d.%m.%Y')}–{e_dt.strftime('%d.%m.%Y')} ({cnt} дн.) — {note}")
                    btn_lbl = f"🔓 Открыть {s_dt.strftime('%d.%m')}–{e_dt.strftime('%d.%m')}"
                btns.append([{"text": btn_lbl[:64], "payload": f"adm:unclose:{s}:{e}"}])

        btns.append([{"text": "➕ Закрыть даты (период)", "payload": "adm:close_range"}])
        btns.append(
            [
                {"text": "📅 Расписание", "payload": "adm:daymenu"},
                {"text": "🏠 Кабинет", "payload": "adm:home"},
            ]
        )
        await self._reply(session, uid, chat_id, mid, "\n".join(lines), buttons=btns)

    async def _show_admin_day(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        slot_date: str,
        back_order_id: Optional[int] = None,
    ) -> None:
        slots = self.db.get_day_schedule(slot_date)
        closed_info = self.db.get_closed_day(slot_date)
        lines = [f"📅 Расписание на {_fmt_date_full(slot_date)} (нажмите на час для управления):"]
        if closed_info is not None:
            lines.append(
                f"🚫 День закрыт целиком ({closed_info.get('note') or 'Выходной'}). Клиенты не могут выбрать время."
            )
        lines.append("")
        btns: List[List[Dict[str, str]]] = []
        row: List[Dict[str, str]] = []
        for s in slots:
            h = s["hour"]
            btype = s["block_type"]
            if btype == "free":
                icon = "🟢"
                desc = "свободно"
            elif btype == "order":
                ost = s.get("order_status")
                if ost == "completed":
                    icon = "🏁"
                    desc = f"выполн. #{s['order_id']} ({_fmt_duration(s.get('duration_minutes'))}) — {s['service_title']}"
                elif ost == "accepted":
                    icon = "✅"
                    desc = f"#{s['order_id']} {s['service_title']} ({s['client_name'] or 'клиент'})"
                else:
                    icon = "⏳"
                    desc = f"#{s['order_id']} {s['service_title']} ({s['client_name'] or 'клиент'})"
            elif btype == "buffer":
                icon = "⏸"
                desc = s["note"] or "запас после заказа"
            else:
                icon = "🔒"
                desc = s["note"] or "занято вручную"
            lines.append(f"{h:02d}:00 {icon} {desc}")
            row.append({"text": f"{icon} {h:02d}:00", "payload": f"adm:slot:{slot_date}:{h:02d}"})
            if len(row) == 3:
                btns.append(row)
                row = []
        if row:
            btns.append(row)
        if back_order_id:
            btns.append([{"text": f"⬅️ К заявке #{back_order_id}", "payload": f"adm:ord:{back_order_id}"}])
        if closed_info is not None:
            btns.append([{"text": "🔓 Открыть весь день", "payload": f"adm:openday:{slot_date}"}])
        else:
            btns.append([{"text": "🚫 Закрыть весь день", "payload": f"adm:closeday:{slot_date}"}])
        btns.append(
            [
                {"text": "📆 Другая дата", "payload": "adm:daymenu"},
                {"text": "🏠 Кабинет", "payload": "adm:home"},
            ]
        )
        await self._reply(session, uid, chat_id, mid, "\n".join(lines), buttons=btns)

    async def _show_admin_slot(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        slot_date: str,
        slot_hour: int,
    ) -> None:
        slots = {s["hour"]: s for s in self.db.get_day_schedule(slot_date)}
        s = slots.get(slot_hour) or {"block_type": "free", "order_id": None, "note": ""}
        btype = s["block_type"]
        if btype == "order" and s.get("order_id"):
            o = self.db.get_order(int(s["order_id"]))
            if o:
                txt, btns = _order_card_for_master(self.db, o)
                await self._reply(session, uid, chat_id, mid, txt, buttons=btns)
                return

        if btype == "free":
            txt = f"Слот {_fmt_date_full(slot_date)} {slot_hour:02d}:00 — 🟢 Свободно\n\nМожно вручную закрыть время (например, под прямой звонок)."
            btns = [
                [{"text": "🔒 Занять этот час", "payload": f"adm:blk1:{slot_date}:{slot_hour:02d}"}],
                [{"text": "🔒 Занять + запас (+1ч)", "payload": f"adm:blk2:{slot_date}:{slot_hour:02d}"}],
                [{"text": "⬅️ К дню", "payload": f"adm:day:{slot_date}"}],
            ]
        else:
            kind = "Запас времени (+1ч)" if btype == "buffer" else "Занято вручную"
            txt = f"Слот {_fmt_date_full(slot_date)} {slot_hour:02d}:00 — {kind}\nЗаметка: {s.get('note') or '-'}"
            btns = [
                [{"text": "🔓 Освободить этот час", "payload": f"adm:unblk:{slot_date}:{slot_hour:02d}"}],
                [{"text": "⬅️ К дню", "payload": f"adm:day:{slot_date}"}],
            ]
        await self._reply(session, uid, chat_id, mid, txt, buttons=btns)

    async def _show_admin_summary(
        self,
        session: aiohttp.ClientSession,
        uid: str,
        chat_id: str,
        mid: str,
        period: str,
    ) -> None:
        now = self.now()
        today = now.strftime("%Y-%m-%d")
        if period == "yday":
            d_from = d_to = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            title = f"за вчера, {_fmt_date_full(d_from)}"
            rep = self.db.get_summary(d_from, d_to)
        elif period == "7d":
            d_from = (now - timedelta(days=6)).strftime("%Y-%m-%d")
            d_to = today
            title = "за 7 дней"
            rep = self.db.get_summary(d_from, d_to)
        elif period == "all":
            title = "за всё время"
            rep = self.db.get_summary(None, None)
        else:
            d_from = d_to = today
            title = f"за сегодня, {_fmt_date_full(today)}"
            rep = self.db.get_summary(d_from, d_to)

        comp = rep["completed"]
        canc = rep["cancelled"]
        act = rep["active"]
        total_min = sum(int(o.get("duration_minutes") or 0) for o in comp)

        lines = [f"📊 Сводка {title}"]
        if comp and total_min > 0:
            lines.append(f"\n🏁 Выполнено: {len(comp)} (всего {_fmt_duration(total_min)})")
        else:
            lines.append(f"\n🏁 Выполнено: {len(comp)}")
        for o in comp[:15]:
            lines.append(
                f"• #{o['id']} {_fmt_date_short(o['slot_date'])} {int(o['slot_hour']):02d}:00 — "
                f"{o['service_title']} ({_fmt_duration(o.get('duration_minutes'))}) · {o['client_name'] or o['client_user_id']}"
            )
        lines.append(f"\n❌ Отменено: {len(canc)}")
        for o in canc[:15]:
            who = "мастером" if o.get("cancelled_by") == "master" else "клиентом"
            lines.append(
                f"• #{o['id']} {_fmt_date_short(o['slot_date'])} {int(o['slot_hour']):02d}:00 — "
                f"{o['service_title']} (отм. {who}: {o.get('cancel_reason') or '-'})"
            )
        lines.append(f"\n⏳ Активных в этом периоде: {len(act)}")

        btns = [
            [
                {"text": "Сегодня", "payload": "adm:sum:today"},
                {"text": "Вчера", "payload": "adm:sum:yday"},
            ],
            [
                {"text": "7 дней", "payload": "adm:sum:7d"},
                {"text": "Всё время", "payload": "adm:sum:all"},
            ],
            [{"text": "🏠 Кабинет", "payload": "adm:home"}],
        ]
        await self._reply(session, uid, chat_id, mid, "\n".join(lines), buttons=btns)
