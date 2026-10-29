"""Публичные данные для лендинга: цены на топливо, валюта и курсы. Без авторизации."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FuelPrice
from app.db.session import get_db
from app.services.app_settings import get_app_currency
from app.services.fx_rates import fx_payload, refresh_fx_rates
from app.services.venue import public_venue_data
from app.services.contacts import admin_contacts, get_admin_phone
from app.services.shop import public_catalog
from app.services.showcase import get_photo_credits, get_showcase_photos

router = APIRouter(prefix="/api/public", tags=["public"])


def fuel_badge(name: str) -> str:
    # «АИ-92» -> «92», «Дизель» -> «ДИ»
    digits = re.search(r"\d{2,3}", name or "")
    return digits.group(0) if digits else (name or "?")[:2].upper()


async def active_fuels(db: AsyncSession) -> list[dict]:
    fuels = (
        await db.execute(select(FuelPrice).where(FuelPrice.is_active.is_(True)).order_by(FuelPrice.id))
    ).scalars().all()
    return [
        {"id": fp.id, "name": fp.name, "price": f"{fp.price_per_liter:.2f}", "badge": fuel_badge(fp.name)}
        for fp in fuels
    ]


@router.get("/landing")
async def public_landing_data(response: Response, db: AsyncSession = Depends(get_db)):
    """Лендинг опрашивает этот адрес, чтобы цены и курсы обновлялись без перезагрузки страницы."""
    response.headers["Cache-Control"] = "no-store"
    photos = await get_showcase_photos(db)
    return {
        "currency": await get_app_currency(db),
        "fuels": await active_fuels(db),
        "fx": fx_payload(await refresh_fx_rates(db)),
        **await public_venue_data(db),
        # Для мобильного приложения: фото витрины и контакты для записи на мойку
        "photos": {slot: [item["url"] for item in items] for slot, items in photos.items()},
        "photo_credits": get_photo_credits({"wash": photos.get("wash", [])}),
        "contacts": admin_contacts(await get_admin_phone(db)),
        # Каталог магазина (None, пока администратор не включил раздел)
        "catalog": await public_catalog(db),
    }
