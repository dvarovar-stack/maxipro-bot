from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo


def _load_dotenv_safe(env_path: Path) -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
        return
    except ImportError:
        pass
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


PACKAGE_ROOT = Path(__file__).resolve().parent.parent
_load_dotenv_safe(PACKAGE_ROOT / ".env")


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _resolve_database_path() -> Path:
    override = (os.getenv("BOT_DATABASE_PATH") or os.getenv("DATABASE_PATH") or "").strip()
    data_dir = (os.getenv("DATA_DIR") or "").strip()
    if override:
        p = Path(os.path.expanduser(override))
        if not p.is_absolute():
            p = PACKAGE_ROOT / p
    elif data_dir:
        d = Path(os.path.expanduser(data_dir))
        if not d.is_absolute():
            d = PACKAGE_ROOT / d
        p = d / "maxipro.sqlite"
    else:
        p = PACKAGE_ROOT / "data" / "maxipro.sqlite"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p.resolve()


@dataclass(frozen=True)
class ServiceItem:
    id: str
    title: str
    short_title: str
    hint: str
    direct_contact: bool = False


SERVICES: List[ServiceItem] = [
    ServiceItem(
        id="furniture",
        title="Сборка/разборка мебели",
        short_title="Мебель",
        hint="Замена деталей, фурнитура, сборка и разборка",
    ),
    ServiceItem(
        id="plumbing",
        title="Работы по сантехнике",
        short_title="Сантехника",
        hint="Установка, замена, чистка и мелкий ремонт",
    ),
    ServiceItem(
        id="electric",
        title="Мелкая электрика",
        short_title="Электрика",
        hint="Замена розеток, выключателей, ремонт переносок и т.д.",
    ),
    ServiceItem(
        id="delivery",
        title="Доставка",
        short_title="Доставка",
        hint="Доставка по городу — опишите, что и куда нужно отвезти",
    ),
    ServiceItem(
        id="media",
        title="Фото- и видеомонтаж, ИИ, ролики, озвучки",
        short_title="Фото/видео и ИИ",
        hint="Опишите задачу — мастер свяжется и обсудит сроки и стоимость без записи на дату",
        direct_contact=True,
    ),
    ServiceItem(
        id="other",
        title="Другие задачи",
        short_title="Другие задачи",
        hint="Другие бытовые задачи — опишите подробнее",
    ),
]

SERVICES_BY_ID: Dict[str, ServiceItem] = {s.id: s for s in SERVICES}

BOT_TOKEN: str = (os.getenv("MAX_BOT_TOKEN") or "").strip()
MAX_API_URL: str = (os.getenv("MAX_API_URL") or "https://platform-api.max.ru").strip().rstrip("/")
BOT_MODE: str = (os.getenv("BOT_MODE") or "polling").strip().lower()
WEBHOOK_HOST: str = (os.getenv("WEBHOOK_HOST") or "").strip().rstrip("/")
WEBHOOK_PATH: str = (os.getenv("WEBHOOK_PATH") or "/webhook").strip()
WEBHOOK_SECRET: str = (os.getenv("WEBHOOK_SECRET") or "").strip()
WEBAPP_HOST: str = (os.getenv("WEBAPP_HOST") or "0.0.0.0").strip()
WEBAPP_PORT: int = _int_env("WEBAPP_PORT", 8080)

BRAND_NAME: str = (os.getenv("BRAND_NAME") or "Макси.Про").strip()
WORK_START_HOUR: int = _int_env("WORK_START_HOUR", 8)
WORK_END_HOUR: int = _int_env("WORK_END_HOUR", 20)
BUFFER_HOURS: int = max(0, _int_env("BUFFER_HOURS", 1))
MIN_BOOKING_LEAD_MINUTES: int = max(0, _int_env("MIN_BOOKING_LEAD_MINUTES", 60))
BOOKING_DAYS_AHEAD: int = max(1, _int_env("BOOKING_DAYS_AHEAD", 14))
REMINDER_MINUTES: int = max(5, _int_env("REMINDER_MINUTES", 60))

TIMEZONE_NAME: str = (os.getenv("TIMEZONE") or "Europe/Moscow").strip()
TZ = ZoneInfo(TIMEZONE_NAME)

ADMIN_IDS = {x.strip() for x in (os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID") or "").split(",") if x.strip()}
ADMIN_BIND_CODE: str = (os.getenv("ADMIN_BIND_CODE") or "maxipro2026").strip()

CA_BUNDLE_PATH: Path = PACKAGE_ROOT / "certs" / "bundle.pem"
DATABASE_PATH: Path = _resolve_database_path()
