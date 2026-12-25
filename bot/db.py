from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bot import config


def _normalize_now(now_dt: Optional[datetime] = None) -> datetime:
    dt = now_dt or datetime.now(config.TZ)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=config.TZ)
    return dt.astimezone(config.TZ)


def is_slot_bookable_time(
    slot_date: str,
    slot_hour: int,
    now_dt: Optional[datetime] = None,
    min_lead_minutes: Optional[int] = None,
) -> bool:
    """Return True if slot_date/slot_hour is still open with the configured lead time.

    With min_lead_minutes=60, slot 20:00 stays open through 19:00:59 and closes at 19:01:00.
    With min_lead_minutes=0, slot 20:00 stays open through 19:59:59 and closes at 20:00:00.
    """
    now = _normalize_now(now_dt)
    lead_min = config.MIN_BOOKING_LEAD_MINUTES if min_lead_minutes is None else max(0, int(min_lead_minutes))
    try:
        slot_start = datetime.strptime(f"{slot_date} {int(slot_hour):02d}:00", "%Y-%m-%d %H:%M").replace(
            tzinfo=config.TZ
        )
    except ValueError:
        return False
    if lead_min <= 0:
        return slot_start > now
    now_min = now.replace(second=0, microsecond=0)
    return slot_start >= now_min + timedelta(minutes=lead_min)


def _now_iso(now_dt: Optional[datetime] = None) -> str:
    return _normalize_now(now_dt).isoformat(timespec="seconds")


class Database:
    """Thread-safe SQLite store for Maxi-Pro bookings, schedule slots, inquiries, and chats."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or config.DATABASE_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def _conn(self, write: bool = False):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        if write:
            conn.execute("BEGIN IMMEDIATE;")
        try:
            yield conn
            if write:
                conn.execute("COMMIT;")
        except Exception:
            if write:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    address TEXT NOT NULL DEFAULT '',
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fsm_states (
                    user_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    data_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_user_id TEXT NOT NULL,
                    client_chat_id TEXT NOT NULL,
                    client_name TEXT NOT NULL DEFAULT '',
                    client_username TEXT NOT NULL DEFAULT '',
                    service_id TEXT NOT NULL,
                    service_title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    address TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    slot_date TEXT NOT NULL,
                    slot_hour INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    cancelled_by TEXT NOT NULL DEFAULT '',
                    cancel_reason TEXT NOT NULL DEFAULT '',
                    reschedule_reason TEXT NOT NULL DEFAULT '',
                    duration_minutes INTEGER,
                    reminded_at TEXT,
                    accepted_at TEXT,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_orders_date_hour ON orders(slot_date, slot_hour);
                CREATE INDEX IF NOT EXISTS idx_orders_client ON orders(client_user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, slot_date);

                CREATE TABLE IF NOT EXISTS slot_blocks (
                    slot_date TEXT NOT NULL,
                    slot_hour INTEGER NOT NULL,
                    block_type TEXT NOT NULL,
                    order_id INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (slot_date, slot_hour),
                    FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS inquiries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_user_id TEXT NOT NULL,
                    client_chat_id TEXT NOT NULL,
                    client_name TEXT NOT NULL DEFAULT '',
                    client_username TEXT NOT NULL DEFAULT '',
                    service_id TEXT NOT NULL DEFAULT '',
                    service_title TEXT NOT NULL DEFAULT '',
                    question TEXT NOT NULL,
                    media_tokens_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'open',
                    reply_text TEXT NOT NULL DEFAULT '',
                    replied_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_user_id TEXT NOT NULL,
                    sender_role TEXT NOT NULL,
                    order_id INTEGER,
                    inquiry_id INTEGER,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS closed_days (
                    slot_date TEXT PRIMARY KEY,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )

    # --- kv meta (polling marker, etc.) ---

    def get_meta(self, key: str) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute(
                "INSERT INTO kv_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- users & admin ---

    def upsert_user(
        self,
        user_id: str,
        chat_id: str,
        name: str = "",
        username: str = "",
        now_dt: Optional[datetime] = None,
    ) -> None:
        ts = _now_iso(now_dt)
        uid = str(user_id).strip()
        cid = str(chat_id).strip() or uid
        clean_name = (name or "").strip()
        clean_un = (username or "").strip().lstrip("@")
        with self._conn(write=True) as conn:
            row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO users(user_id, chat_id, name, username, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (uid, cid, clean_name, clean_un, ts, ts),
                )
            else:
                conn.execute(
                    "UPDATE users SET chat_id = ?, "
                    "name = CASE WHEN ? != '' THEN ? ELSE name END, "
                    "username = CASE WHEN ? != '' THEN ? ELSE username END, "
                    "updated_at = ? WHERE user_id = ?",
                    (cid, clean_name, clean_name, clean_un, clean_un, ts, uid),
                )

    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (str(user_id),)).fetchone()
            return dict(row) if row else None

    def save_user_contact(self, user_id: str, phone: Optional[str] = None, address: Optional[str] = None) -> None:
        ts = _now_iso()
        with self._conn(write=True) as conn:
            if phone is not None:
                conn.execute(
                    "UPDATE users SET phone = ?, updated_at = ? WHERE user_id = ?",
                    (phone.strip(), ts, str(user_id)),
                )
            if address is not None:
                conn.execute(
                    "UPDATE users SET address = ?, updated_at = ? WHERE user_id = ?",
                    (address.strip(), ts, str(user_id)),
                )

    def grant_admin(self, user_id: str, chat_id: Optional[str] = None) -> None:
        uid = str(user_id).strip()
        ts = _now_iso()
        with self._conn(write=True) as conn:
            row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO users(user_id, chat_id, is_admin, created_at, updated_at) "
                    "VALUES(?, ?, 1, ?, ?)",
                    (uid, (chat_id or uid), ts, ts),
                )
            else:
                conn.execute(
                    "UPDATE users SET is_admin = 1, updated_at = ? WHERE user_id = ?",
                    (ts, uid),
                )

    def is_admin(self, user_id: str, env_admin_ids: Optional[Iterable[str]] = None) -> bool:
        uid = str(user_id).strip()
        allowed = set(env_admin_ids if env_admin_ids is not None else config.ADMIN_IDS)
        if uid in allowed:
            return True
        with self._conn() as conn:
            row = conn.execute("SELECT is_admin FROM users WHERE user_id = ?", (uid,)).fetchone()
            return bool(row and row["is_admin"])

    def list_admin_targets(self, env_admin_ids: Optional[Iterable[str]] = None) -> List[Dict[str, str]]:
        env_ids = {str(x).strip() for x in (env_admin_ids if env_admin_ids is not None else config.ADMIN_IDS) if str(x).strip()}
        seen: Set[str] = set()
        out: List[Dict[str, str]] = []
        with self._conn() as conn:
            rows = conn.execute("SELECT user_id, chat_id FROM users WHERE is_admin = 1").fetchall()
            for r in rows:
                uid = str(r["user_id"])
                seen.add(uid)
                out.append({"user_id": uid, "chat_id": str(r["chat_id"] or uid)})
            for uid in sorted(env_ids):
                if uid in seen:
                    continue
                r = conn.execute("SELECT chat_id FROM users WHERE user_id = ?", (uid,)).fetchone()
                out.append({"user_id": uid, "chat_id": str(r["chat_id"] if r and r["chat_id"] else uid)})
        return out

    # --- FSM ---

    def get_state(self, user_id: str) -> Tuple[str, Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT state, data_json FROM fsm_states WHERE user_id = ?", (str(user_id),)).fetchone()
            if not row:
                return "", {}
            try:
                data = json.loads(row["data_json"] or "{}")
            except ValueError:
                data = {}
            return str(row["state"] or ""), data if isinstance(data, dict) else {}

    def set_state(self, user_id: str, state: str, data: Optional[Dict[str, Any]] = None) -> None:
        ts = _now_iso()
        payload = json.dumps(data or {}, ensure_ascii=False)
        with self._conn(write=True) as conn:
            conn.execute(
                "INSERT INTO fsm_states(user_id, state, data_json, updated_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET state = excluded.state, "
                "data_json = excluded.data_json, updated_at = excluded.updated_at",
                (str(user_id), state, payload, ts),
            )

    def clear_state(self, user_id: str) -> None:
        with self._conn(write=True) as conn:
            conn.execute("DELETE FROM fsm_states WHERE user_id = ?", (str(user_id),))

    # --- Schedule & slots ---

    def get_day_schedule(
        self,
        slot_date: str,
        start_hour: Optional[int] = None,
        end_hour: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        sh = config.WORK_START_HOUR if start_hour is None else start_hour
        eh = config.WORK_END_HOUR if end_hour is None else end_hour
        with self._conn() as conn:
            blocks = conn.execute(
                "SELECT sb.*, o.status AS order_status, o.service_title, o.client_name, "
                "o.duration_minutes, o.description AS order_desc "
                "FROM slot_blocks sb "
                "LEFT JOIN orders o ON o.id = sb.order_id "
                "WHERE sb.slot_date = ?",
                (slot_date,),
            ).fetchall()
            by_hour: Dict[int, Dict[str, Any]] = {int(r["slot_hour"]): dict(r) for r in blocks}

            out: List[Dict[str, Any]] = []
            for h in range(sh, eh + 1):
                blk = by_hour.get(h)
                if not blk:
                    out.append({"hour": h, "block_type": "free", "order_id": None, "note": ""})
                else:
                    out.append(
                        {
                            "hour": h,
                            "block_type": blk["block_type"],
                            "order_id": blk["order_id"],
                            "order_status": blk.get("order_status"),
                            "service_title": blk.get("service_title") or "",
                            "client_name": blk.get("client_name") or "",
                            "duration_minutes": blk.get("duration_minutes"),
                            "note": blk.get("note") or "",
                        }
                    )
            return out

    def get_free_hours(
        self,
        slot_date: str,
        now_dt: Optional[datetime] = None,
        start_hour: Optional[int] = None,
        end_hour: Optional[int] = None,
        min_lead_minutes: Optional[int] = None,
    ) -> List[int]:
        sh = config.WORK_START_HOUR if start_hour is None else start_hour
        eh = config.WORK_END_HOUR if end_hour is None else end_hour
        now = _normalize_now(now_dt)

        with self._conn() as conn:
            closed = conn.execute(
                "SELECT 1 FROM closed_days WHERE slot_date = ?",
                (slot_date,),
            ).fetchone()
            if closed is not None:
                return []
            rows = conn.execute(
                "SELECT slot_hour FROM slot_blocks WHERE slot_date = ?",
                (slot_date,),
            ).fetchall()
            taken = {int(r["slot_hour"]) for r in rows}

        free: List[int] = []
        for h in range(sh, eh + 1):
            if h in taken:
                continue
            if not is_slot_bookable_time(slot_date, h, now_dt=now, min_lead_minutes=min_lead_minutes):
                continue
            free.append(h)
        return free

    def book_order_atomic(
        self,
        client_user_id: str,
        client_chat_id: str,
        client_name: str,
        client_username: str,
        service_id: str,
        service_title: str,
        description: str,
        address: str,
        phone: str,
        slot_date: str,
        slot_hour: int,
        work_end_hour: Optional[int] = None,
        buffer_hours: Optional[int] = None,
        now_dt: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        eh = config.WORK_END_HOUR if work_end_hour is None else work_end_hour
        buf = config.BUFFER_HOURS if buffer_hours is None else buffer_hours
        now = _normalize_now(now_dt)
        if not is_slot_bookable_time(slot_date, slot_hour, now_dt=now):
            return None
        if slot_hour < config.WORK_START_HOUR or slot_hour > eh:
            return None

        ts = _now_iso(now)
        with self._conn(write=True) as conn:
            closed = conn.execute(
                "SELECT 1 FROM closed_days WHERE slot_date = ?",
                (slot_date,),
            ).fetchone()
            if closed is not None:
                return None
            existing = conn.execute(
                "SELECT 1 FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                (slot_date, slot_hour),
            ).fetchone()
            if existing is not None:
                return None

            cur = conn.execute(
                "INSERT INTO orders("
                "client_user_id, client_chat_id, client_name, client_username, "
                "service_id, service_title, description, address, phone, "
                "slot_date, slot_hour, status, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    str(client_user_id),
                    str(client_chat_id),
                    client_name.strip(),
                    client_username.strip().lstrip("@"),
                    service_id,
                    service_title,
                    description.strip(),
                    address.strip(),
                    phone.strip(),
                    slot_date,
                    slot_hour,
                    ts,
                    ts,
                ),
            )
            order_id = cur.lastrowid
            conn.execute(
                "INSERT INTO slot_blocks(slot_date, slot_hour, block_type, order_id, note, created_at) "
                "VALUES(?, ?, 'order', ?, ?, ?)",
                (slot_date, slot_hour, order_id, service_title, ts),
            )

            buffer_added = False
            for offset in range(1, buf + 1):
                bh = slot_hour + offset
                if bh > eh:
                    break
                occ = conn.execute(
                    "SELECT 1 FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                    (slot_date, bh),
                ).fetchone()
                if occ is None:
                    conn.execute(
                        "INSERT INTO slot_blocks(slot_date, slot_hour, block_type, order_id, note, created_at) "
                        "VALUES(?, ?, 'buffer', ?, ?, ?)",
                        (slot_date, bh, order_id, f"Запас по заказу #{order_id}", ts),
                    )
                    buffer_added = True

            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            out = dict(row)
            out["buffer_added"] = buffer_added
            return out

    def release_slot(self, slot_date: str, slot_hour: int) -> Tuple[bool, str]:
        with self._conn(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                (slot_date, slot_hour),
            ).fetchone()
            if row is None:
                return False, "Слот уже свободен."
            btype = row["block_type"]
            if btype == "order" and row["order_id"]:
                ord_row = conn.execute(
                    "SELECT status FROM orders WHERE id = ?", (row["order_id"],)
                ).fetchone()
                if ord_row and ord_row["status"] in ("pending", "accepted"):
                    return False, "На этот час стоит активный заказ. Отмените или перенесите его."
            conn.execute(
                "DELETE FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                (slot_date, slot_hour),
            )
            return True, "Слот освобождён."

    def release_order_buffer(self, order_id: int) -> int:
        with self._conn(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM slot_blocks WHERE order_id = ? AND block_type = 'buffer'",
                (order_id,),
            )
            return int(cur.rowcount or 0)

    def has_order_buffer(self, order_id: int) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM slot_blocks WHERE order_id = ? AND block_type = 'buffer'",
                (order_id,),
            ).fetchone()
            return row is not None

    def manual_block_slot(
        self,
        slot_date: str,
        slot_hour: int,
        note: str = "Прямая запись",
        with_buffer: bool = False,
        work_end_hour: Optional[int] = None,
    ) -> Tuple[bool, str]:
        eh = config.WORK_END_HOUR if work_end_hour is None else work_end_hour
        ts = _now_iso()
        clean_note = (note or "Прямая запись").strip()[:120]
        with self._conn(write=True) as conn:
            row = conn.execute(
                "SELECT 1 FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                (slot_date, slot_hour),
            ).fetchone()
            if row is not None:
                return False, "Этот час уже занят."
            conn.execute(
                "INSERT INTO slot_blocks(slot_date, slot_hour, block_type, order_id, note, created_at) "
                "VALUES(?, ?, 'manual', NULL, ?, ?)",
                (slot_date, slot_hour, clean_note, ts),
            )
            if with_buffer and slot_hour + 1 <= eh:
                nxt = conn.execute(
                    "SELECT 1 FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                    (slot_date, slot_hour + 1),
                ).fetchone()
                if nxt is None:
                    conn.execute(
                        "INSERT INTO slot_blocks(slot_date, slot_hour, block_type, order_id, note, created_at) "
                        "VALUES(?, ?, 'buffer', NULL, ?, ?)",
                        (slot_date, slot_hour + 1, f"Запас: {clean_note}", ts),
                    )
            return True, "Слот занят."

    def get_closed_day(self, slot_date: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM closed_days WHERE slot_date = ?",
                (slot_date,),
            ).fetchone()
            return dict(row) if row else None

    def list_closed_days(self, from_date: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            if from_date:
                rows = conn.execute(
                    "SELECT * FROM closed_days WHERE slot_date >= ? ORDER BY slot_date ASC",
                    (from_date,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM closed_days ORDER BY slot_date ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def close_day_range(
        self,
        start_date: str,
        end_date: str,
        note: str = "Выходной",
        now_dt: Optional[datetime] = None,
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        d1 = datetime.strptime(start_date, "%Y-%m-%d").date()
        d2 = datetime.strptime(end_date, "%Y-%m-%d").date()
        if d2 < d1:
            raise ValueError("Конечная дата раньше начальной.")
        span = (d2 - d1).days + 1
        if span > 90:
            raise ValueError("За один раз можно закрыть не более 90 дней.")
        clean_note = (note or "Выходной").strip()[:120]
        ts = _now_iso(now_dt)
        dates = [(d1 + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(span)]
        with self._conn(write=True) as conn:
            for sd in dates:
                conn.execute(
                    "INSERT INTO closed_days(slot_date, note, created_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(slot_date) DO UPDATE SET note = excluded.note, created_at = excluded.created_at",
                    (sd, clean_note, ts),
                )
            active_rows = conn.execute(
                "SELECT * FROM orders WHERE status IN ('pending', 'accepted') "
                "AND slot_date BETWEEN ? AND ? ORDER BY slot_date ASC, slot_hour ASC",
                (start_date, end_date),
            ).fetchall()
        return dates, [dict(r) for r in active_rows]

    def open_day_range(self, start_date: str, end_date: str) -> int:
        with self._conn(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM closed_days WHERE slot_date BETWEEN ? AND ?",
                (start_date, end_date),
            )
            return int(cur.rowcount or 0)

    def open_day(self, slot_date: str) -> bool:
        return self.open_day_range(slot_date, slot_date) > 0

    # --- Orders lifecycle ---

    def get_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def list_orders_for_client(self, client_user_id: str, limit: int = 10) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE client_user_id = ? "
                "ORDER BY CASE status WHEN 'accepted' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, "
                "slot_date DESC, slot_hour DESC LIMIT ?",
                (str(client_user_id), limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_active_orders(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status IN ('pending', 'accepted') "
                "ORDER BY slot_date ASC, slot_hour ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def accept_order(self, order_id: int, now_dt: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        ts = _now_iso(now_dt)
        with self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not row or row["status"] != "pending":
                return None
            conn.execute(
                "UPDATE orders SET status = 'accepted', accepted_at = ?, updated_at = ? WHERE id = ?",
                (ts, ts, order_id),
            )
            return dict(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())

    def cancel_order(
        self,
        order_id: int,
        cancelled_by: str,
        reason: str,
        now_dt: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        ts = _now_iso(now_dt)
        with self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not row or row["status"] not in ("pending", "accepted"):
                return None
            conn.execute(
                "UPDATE orders SET status = 'cancelled', cancelled_by = ?, cancel_reason = ?, updated_at = ? "
                "WHERE id = ?",
                (cancelled_by, (reason or "").strip(), ts, order_id),
            )
            conn.execute("DELETE FROM slot_blocks WHERE order_id = ?", (order_id,))
            return dict(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())

    def reschedule_order(
        self,
        order_id: int,
        new_date: str,
        new_hour: int,
        reason: str,
        work_end_hour: Optional[int] = None,
        buffer_hours: Optional[int] = None,
        now_dt: Optional[datetime] = None,
        min_lead_minutes: Optional[int] = None,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        eh = config.WORK_END_HOUR if work_end_hour is None else work_end_hour
        buf = config.BUFFER_HOURS if buffer_hours is None else buffer_hours
        now = _normalize_now(now_dt)
        lead_used = config.MIN_BOOKING_LEAD_MINUTES if min_lead_minutes is None else max(0, int(min_lead_minutes))
        if not is_slot_bookable_time(new_date, new_hour, now_dt=now, min_lead_minutes=lead_used):
            if lead_used > 0:
                return None, f"Запись на этот час уже закрыта (нужно минимум за {lead_used} мин)."
            return None, "Это время уже прошло."
        if new_hour < config.WORK_START_HOUR or new_hour > eh:
            return None, "Выбран час вне рабочего графика."

        ts = _now_iso(now)
        with self._conn(write=True) as conn:
            closed = conn.execute(
                "SELECT 1 FROM closed_days WHERE slot_date = ?",
                (new_date,),
            ).fetchone()
            if closed is not None:
                return None, "Этот день закрыт для записи."
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not row or row["status"] not in ("pending", "accepted"):
                return None, "Этот заказ нельзя перенести."

            conflict = conn.execute(
                "SELECT order_id FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                (new_date, new_hour),
            ).fetchone()
            if conflict is not None and conflict["order_id"] != order_id:
                return None, "Новое время уже занято."

            conn.execute("DELETE FROM slot_blocks WHERE order_id = ?", (order_id,))
            conn.execute(
                "UPDATE orders SET slot_date = ?, slot_hour = ?, reschedule_reason = ?, "
                "reminded_at = NULL, updated_at = ? WHERE id = ?",
                (new_date, new_hour, (reason or "").strip(), ts, order_id),
            )
            conn.execute(
                "INSERT INTO slot_blocks(slot_date, slot_hour, block_type, order_id, note, created_at) "
                "VALUES(?, ?, 'order', ?, ?, ?)",
                (new_date, new_hour, order_id, row["service_title"], ts),
            )
            for offset in range(1, buf + 1):
                bh = new_hour + offset
                if bh > eh:
                    break
                occ = conn.execute(
                    "SELECT 1 FROM slot_blocks WHERE slot_date = ? AND slot_hour = ?",
                    (new_date, bh),
                ).fetchone()
                if occ is None:
                    conn.execute(
                        "INSERT INTO slot_blocks(slot_date, slot_hour, block_type, order_id, note, created_at) "
                        "VALUES(?, ?, 'buffer', ?, ?, ?)",
                        (new_date, bh, order_id, f"Запас по заказу #{order_id}", ts),
                    )
            updated = dict(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
            return updated, "OK"

    def estimate_duration_minutes(self, order: Dict[str, Any], now_dt: Optional[datetime] = None) -> int:
        now = now_dt or datetime.now(config.TZ)
        if now.tzinfo is None:
            now = now.replace(tzinfo=config.TZ)
        slot_start = datetime.strptime(f"{order['slot_date']} {int(order['slot_hour']):02d}:00", "%Y-%m-%d %H:%M").replace(
            tzinfo=config.TZ
        )
        base_dt = slot_start
        if order.get("accepted_at"):
            try:
                acc_dt = datetime.fromisoformat(order["accepted_at"])
                if acc_dt.tzinfo is None:
                    acc_dt = acc_dt.replace(tzinfo=config.TZ)
                if acc_dt > slot_start:
                    base_dt = acc_dt
            except ValueError:
                pass
        diff_min = int((now - base_dt).total_seconds() // 60)
        if diff_min <= 0:
            return 60
        return max(5, min(diff_min, 720))

    def complete_order(
        self,
        order_id: int,
        duration_minutes: Optional[int] = None,
        now_dt: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        now = now_dt or datetime.now(config.TZ)
        ts = _now_iso(now)
        with self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not row or row["status"] not in ("pending", "accepted"):
                return None
            order_dict = dict(row)
            dur = duration_minutes if duration_minutes is not None else self.estimate_duration_minutes(order_dict, now)
            dur = max(1, int(dur))
            conn.execute(
                "UPDATE orders SET status = 'completed', completed_at = ?, duration_minutes = ?, updated_at = ? "
                "WHERE id = ?",
                (ts, dur, ts, order_id),
            )
            return dict(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())

    # --- Inquiries & messages ---

    def create_inquiry(
        self,
        client_user_id: str,
        client_chat_id: str,
        client_name: str,
        client_username: str,
        service_id: str,
        service_title: str,
        question: str,
        media_tokens: Optional[List[str]] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        ts = _now_iso(now_dt)
        with self._conn(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO inquiries("
                "client_user_id, client_chat_id, client_name, client_username, "
                "service_id, service_title, question, media_tokens_json, status, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)",
                (
                    str(client_user_id),
                    str(client_chat_id),
                    client_name.strip(),
                    client_username.strip().lstrip("@"),
                    service_id,
                    service_title,
                    question.strip(),
                    json.dumps(media_tokens or [], ensure_ascii=False),
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM inquiries WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def get_inquiry(self, inquiry_id: int) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
            return dict(row) if row else None

    def list_open_inquiries(self, limit: int = 15) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM inquiries WHERE status = 'open' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_inquiry_replied(self, inquiry_id: int, reply_text: str, now_dt: Optional[datetime] = None) -> None:
        ts = _now_iso(now_dt)
        with self._conn(write=True) as conn:
            conn.execute(
                "UPDATE inquiries SET status = 'replied', reply_text = ?, replied_at = ? WHERE id = ?",
                (reply_text.strip(), ts, inquiry_id),
            )

    def log_message(
        self,
        client_user_id: str,
        sender_role: str,
        text: str,
        order_id: Optional[int] = None,
        inquiry_id: Optional[int] = None,
        now_dt: Optional[datetime] = None,
    ) -> None:
        ts = _now_iso(now_dt)
        with self._conn(write=True) as conn:
            conn.execute(
                "INSERT INTO messages_log(client_user_id, sender_role, order_id, inquiry_id, text, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (str(client_user_id), sender_role, order_id, inquiry_id, text.strip(), ts),
            )

    def list_recent_dialogs(self, limit: int = 12) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT u.user_id, u.chat_id, u.name, u.username, u.phone, "
                "MAX(m.created_at) AS last_at, "
                "(SELECT m2.text FROM messages_log m2 WHERE m2.client_user_id = u.user_id ORDER BY m2.id DESC LIMIT 1) AS last_text "
                "FROM users u "
                "JOIN messages_log m ON m.client_user_id = u.user_id "
                "GROUP BY u.user_id "
                "ORDER BY last_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Summary & Reminders ---

    def get_summary(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        with self._conn() as conn:
            if date_from is None or date_to is None:
                completed = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM orders WHERE status = 'completed' "
                        "ORDER BY slot_date DESC, slot_hour DESC"
                    ).fetchall()
                ]
                cancelled = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM orders WHERE status = 'cancelled' "
                        "ORDER BY slot_date DESC, slot_hour DESC"
                    ).fetchall()
                ]
                active = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM orders WHERE status IN ('pending', 'accepted') "
                        "ORDER BY slot_date ASC, slot_hour ASC"
                    ).fetchall()
                ]
                return {"completed": completed, "cancelled": cancelled, "active": active}

            completed = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM orders WHERE status = 'completed' "
                    "AND ((slot_date >= ? AND slot_date <= ?) "
                    "OR (completed_at IS NOT NULL AND substr(completed_at, 1, 10) >= ? AND substr(completed_at, 1, 10) <= ?)) "
                    "ORDER BY slot_date ASC, slot_hour ASC",
                    (date_from, date_to, date_from, date_to),
                ).fetchall()
            ]
            cancelled = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM orders WHERE status = 'cancelled' "
                    "AND ((slot_date >= ? AND slot_date <= ?) "
                    "OR (substr(updated_at, 1, 10) >= ? AND substr(updated_at, 1, 10) <= ?)) "
                    "ORDER BY slot_date ASC, slot_hour ASC",
                    (date_from, date_to, date_from, date_to),
                ).fetchall()
            ]
            active = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM orders WHERE status IN ('pending', 'accepted') "
                    "AND slot_date >= ? AND slot_date <= ? ORDER BY slot_date ASC, slot_hour ASC",
                    (date_from, date_to),
                ).fetchall()
            ]
            return {"completed": completed, "cancelled": cancelled, "active": active}

    def list_due_reminders(self, now_dt: Optional[datetime] = None, window_minutes: int = 60) -> List[Dict[str, Any]]:
        now = now_dt or datetime.now(config.TZ)
        if now.tzinfo is None:
            now = now.replace(tzinfo=config.TZ)
        horizon = now + timedelta(minutes=window_minutes)
        dates = {now.strftime("%Y-%m-%d"), horizon.strftime("%Y-%m-%d")}
        placeholders = ",".join("?" for _ in dates)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM orders WHERE status IN ('pending', 'accepted') "
                f"AND reminded_at IS NULL AND slot_date IN ({placeholders})",
                tuple(sorted(dates)),
            ).fetchall()
        due: List[Dict[str, Any]] = []
        for r in rows:
            start_dt = datetime.strptime(f"{r['slot_date']} {int(r['slot_hour']):02d}:00", "%Y-%m-%d %H:%M").replace(
                tzinfo=config.TZ
            )
            if now < start_dt <= horizon:
                due.append(dict(r))
        return due

    def mark_reminded(self, order_id: int, now_dt: Optional[datetime] = None) -> None:
        ts = _now_iso(now_dt)
        with self._conn(write=True) as conn:
            conn.execute(
                "UPDATE orders SET reminded_at = ?, updated_at = ? WHERE id = ?",
                (ts, ts, order_id),
            )
