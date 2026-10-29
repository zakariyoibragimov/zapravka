"""Мойка и магазин на лендинге: прайс-лист мойки, акции магазина, часы работы и загруженность мойки."""
from __future__ import annotations

import re
from datetime import datetime, time
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ShopPromo, WashService
from app.services.app_settings import get_setting, get_settings, set_setting
from app.utils.datetime import local_now, to_local_datetime

WASH_STATUSES = ("free", "queue", "closed")
WASH_STATUS_KEY = "wash_status"
WASH_QUEUE_KEY = "wash_queue_minutes"
SHOP_HOURS_KEY = "shop_hours"
WASH_HOURS_KEY = "wash_hours"
# Запись на мойку из приложения включает только администратор; по умолчанию выключена
WASH_BOOKING_KEY = "wash_booking_enabled"
ALWAYS_OPEN = "24/7"
_HOURS_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})\s*$")


class VenueError(ValueError):
    pass


def normalize_hours(value: Optional[str]) -> str:
    """'' — часы не указаны, '24/7' — круглосуточно, иначе 'ЧЧ:ММ–ЧЧ:ММ'."""
    text = (value or "").strip()
    if not text:
        return ""
    if text.replace(" ", "").lower() in {"24/7", "24x7", "круглосуточно"}:
        return ALWAYS_OPEN
    match = _HOURS_RE.match(text)
    if not match:
        raise VenueError("Часы работы: укажите «24/7» или интервал вида 08:00–22:00")
    h1, m1, h2, m2 = (int(part) for part in match.groups())
    if not (0 <= h1 <= 23 and 0 <= h2 <= 24 and 0 <= m1 <= 59 and 0 <= m2 <= 59) or (h2 == 24 and m2 != 0):
        raise VenueError("Часы работы: неверное время")
    return f"{h1:02d}:{m1:02d}–{h2:02d}:{m2:02d}"


def is_open_now(hours: str, now: Optional[datetime] = None) -> Optional[bool]:
    """None — часы не указаны. Поддерживает работу через полночь (например 20:00–08:00)."""
    if not hours:
        return None
    if hours == ALWAYS_OPEN:
        return True
    match = _HOURS_RE.match(hours)
    if not match:
        return None
    h1, m1, h2, m2 = (int(part) for part in match.groups())
    opens = time(h1, m1)
    closes = time(0, 0) if h2 == 24 else time(h2, m2)
    current = (now or local_now()).time()
    if opens == closes or (h2 == 24 and h1 == 0 and m1 == 0):
        return True
    if opens < closes:
        return opens <= current < closes
    return current >= opens or current < closes


def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else f"{value:.2f}"


def _wash_status_from(status: Optional[str], minutes_raw: Optional[str]) -> dict[str, Any]:
    status = status if status in WASH_STATUSES else "free"
    minutes = int(minutes_raw) if minutes_raw and minutes_raw.isdigit() else None
    return {"status": status, "queue_minutes": minutes if status == "queue" else None}


async def get_wash_status(session: AsyncSession) -> dict[str, Any]:
    stored = await get_settings(session, [WASH_STATUS_KEY, WASH_QUEUE_KEY])
    return _wash_status_from(stored.get(WASH_STATUS_KEY), stored.get(WASH_QUEUE_KEY))


async def set_wash_status(session: AsyncSession, status: str, queue_minutes: Optional[int] = None) -> dict[str, Any]:
    if status not in WASH_STATUSES:
        raise VenueError("Неизвестный статус мойки")
    if status == "queue":
        if queue_minutes is None or not (1 <= queue_minutes <= 600):
            raise VenueError("Укажите время ожидания от 1 до 600 минут")
        await set_setting(session, WASH_QUEUE_KEY, str(queue_minutes))
    await set_setting(session, WASH_STATUS_KEY, status)
    await session.commit()
    return await get_wash_status(session)


async def get_booking_enabled(session: AsyncSession) -> bool:
    return (await get_setting(session, WASH_BOOKING_KEY)) == "1"


async def get_hours(session: AsyncSession) -> dict[str, str]:
    return {
        "shop": await get_setting(session, SHOP_HOURS_KEY) or "",
        "wash": await get_setting(session, WASH_HOURS_KEY) or "",
    }


async def set_hours(session: AsyncSession, shop: Optional[str], wash: Optional[str]) -> dict[str, str]:
    await set_setting(session, SHOP_HOURS_KEY, normalize_hours(shop))
    await set_setting(session, WASH_HOURS_KEY, normalize_hours(wash))
    await session.commit()
    return await get_hours(session)


def wash_service_price(service: WashService) -> Optional[Decimal]:
    """Одна цена услуги. Хранится в price_sedan; для старых записей — первая заполненная."""
    for value in (service.price_sedan, service.price_crossover, service.price_suv):
        if value is not None:
            return value
    return None


def wash_service_payload(service: WashService) -> dict[str, Any]:
    return {
        "id": service.id,
        "name": service.name,
        "description": service.description,
        "duration_minutes": service.duration_minutes,
        "price": _money(wash_service_price(service)),
        "sort_order": service.sort_order,
        "is_active": service.is_active,
    }


def shop_promo_payload(promo: ShopPromo) -> dict[str, Any]:
    return {
        "id": promo.id,
        "title": promo.title,
        "description": promo.description,
        "price": _money(promo.price),
        "ends_at": promo.ends_at.isoformat() if promo.ends_at else None,
        # Время АЗС «как на часах» — для формы админки, независимо от часового пояса браузера
        "ends_at_local": to_local_datetime(promo.ends_at).strftime("%Y-%m-%dT%H:%M") if promo.ends_at else None,
        "sort_order": promo.sort_order,
        "is_active": promo.is_active,
    }


async def public_venue_data(session: AsyncSession) -> dict[str, Any]:
    """Данные для лендинга: только активные услуги и действующие акции."""
    now = local_now()
    services = (
        await session.execute(
            select(WashService).where(WashService.is_active.is_(True)).order_by(WashService.sort_order, WashService.id)
        )
    ).scalars().all()
    promos = (
        await session.execute(
            select(ShopPromo)
            .where(ShopPromo.is_active.is_(True))
            .where(or_(ShopPromo.ends_at.is_(None), ShopPromo.ends_at > now))
            .order_by(ShopPromo.sort_order, ShopPromo.id)
        )
    ).scalars().all()
    stored = await get_settings(
        session, [WASH_STATUS_KEY, WASH_QUEUE_KEY, SHOP_HOURS_KEY, WASH_HOURS_KEY, WASH_BOOKING_KEY]
    )
    hours = {"shop": stored.get(SHOP_HOURS_KEY) or "", "wash": stored.get(WASH_HOURS_KEY) or ""}
    wash_status = _wash_status_from(stored.get(WASH_STATUS_KEY), stored.get(WASH_QUEUE_KEY))
    from app.services.wash_bonus import get_wash_bonus_config, public_wash_bonus

    wash_bonus = public_wash_bonus(await get_wash_bonus_config(session))
    wash_open = is_open_now(hours["wash"], now)
    if wash_open is False:
        wash_status = {"status": "closed", "queue_minutes": None}
    return {
        "wash": {
            **wash_status,
            "hours": hours["wash"],
            "open_now": wash_open,
            "booking_enabled": stored.get(WASH_BOOKING_KEY) == "1",
            "bonus": wash_bonus,
            "services": [
                {key: value for key, value in wash_service_payload(s).items() if key not in {"sort_order", "is_active"}}
                for s in services
            ],
        },
        "shop": {
            "hours": hours["shop"],
            "open_now": is_open_now(hours["shop"], now),
            "promos": [
                {key: value for key, value in shop_promo_payload(p).items() if key not in {"sort_order", "is_active", "ends_at_local"}}
                for p in promos
            ],
        },
    }
