"""Публичные данные для лендинга: цены на топливо, валюта и курсы. Без авторизации."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FuelPrice, Location
from app.db.session import get_db
from app.services.accrual import calculate_accrual
from app.services.app_settings import get_app_currency
from app.services.fx_rates import fx_payload, refresh_fx_rates
from app.services.venue import public_venue_data
from app.services.contacts import load_admin_contacts
from app.services.shop import public_catalog, public_product_item
from app.services.showcase import get_photo_credits, get_showcase_photos
from app.utils.datetime import local_now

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
        "contacts": await load_admin_contacts(db),
        # Каталог магазина (None, пока администратор не включил раздел)
        "catalog": await public_catalog(db),
    }


@router.get("/catalog")
async def public_catalog_page(page: int = Query(1, ge=1, le=10000), db: AsyncSession = Depends(get_db)):
    """Следующие страницы каталога магазина (None, пока раздел выключен)."""
    catalog = await public_catalog(db, page)
    if catalog is None:
        raise HTTPException(status_code=404, detail="Магазин не включён")
    return catalog


@router.get("/bonus-preview")
async def public_bonus_preview(
    fuel_id: int,
    liters: Optional[Decimal] = None,
    amount: Optional[Decimal] = None,
    db: AsyncSession = Depends(get_db),
):
    """Калькулятор лендинга: считает бонусы той же функцией, что и касса."""
    if (liters is None) == (amount is None):
        raise HTTPException(status_code=400, detail="Укажите литры или сумму")
    fuel = (
        await db.execute(select(FuelPrice).where(FuelPrice.id == fuel_id, FuelPrice.is_active.is_(True)))
    ).scalar_one_or_none()
    if fuel is None or fuel.price_per_liter <= 0:
        raise HTTPException(status_code=404, detail="Топливо не найдено")

    price = Decimal(fuel.price_per_liter)
    if liters is not None:
        liters = liters.quantize(Decimal("0.01"))
        amount = (liters * price).quantize(Decimal("0.01"))
    else:
        amount = amount.quantize(Decimal("0.01"))
        liters = (amount / price).quantize(Decimal("0.01"))
    if liters <= 0 or liters > 200 or amount <= 0:
        raise HTTPException(status_code=400, detail="Некорректное количество")

    bonus = await calculate_accrual(
        db,
        location=Location.fuel,
        purchase_amount=amount,
        cash_amount=amount,
        fuel_liters=liters,
        now=local_now(),
    )
    return {"liters": str(liters), "amount": str(amount), "bonus": str(bonus)}
