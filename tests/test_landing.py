from __future__ import annotations

from datetime import date
from decimal import Decimal

import re

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AccrualRule, AccrualType, ClientLevel, FuelPrice, Location


async def _seed_fuel_and_rule(db_session: AsyncSession) -> int:
    fuel = FuelPrice(code="AI92", name="АИ-92", price_per_liter=Decimal("11.40"), is_active=True)
    db_session.add(fuel)
    db_session.add(AccrualRule(
        location=Location.fuel,
        client_level=ClientLevel.gold,
        accrual_type=AccrualType.percent,
        accrual_value=Decimal("5.0000"),
        min_purchase=Decimal("0"),
        active_from=date(2020, 1, 1),
        active_to=None,
    ))
    await db_session.commit()
    return fuel.id


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/admin/login",
        json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
    )
    assert resp.status_code == 200


async def test_bonus_preview_by_liters_matches_cashier_rule(client: AsyncClient, db_session: AsyncSession):
    fuel_id = await _seed_fuel_and_rule(db_session)

    resp = await client.get("/api/public/bonus-preview", params={"fuel_id": fuel_id, "liters": "10"})

    assert resp.status_code == 200
    # 10 л × 11.40 = 114.00; 5% от оплаты деньгами = 5.70
    assert resp.json() == {"liters": "10.00", "amount": "114.00", "bonus": "5.70"}


async def test_bonus_preview_by_amount_derives_liters(client: AsyncClient, db_session: AsyncSession):
    fuel_id = await _seed_fuel_and_rule(db_session)

    resp = await client.get("/api/public/bonus-preview", params={"fuel_id": fuel_id, "amount": "200"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["amount"] == "200.00"
    assert body["liters"] == "17.54"
    assert body["bonus"] == "10.00"


async def test_bonus_preview_rejects_bad_input(client: AsyncClient, db_session: AsyncSession):
    fuel_id = await _seed_fuel_and_rule(db_session)

    both = await client.get("/api/public/bonus-preview", params={"fuel_id": fuel_id, "liters": "1", "amount": "1"})
    neither = await client.get("/api/public/bonus-preview", params={"fuel_id": fuel_id})
    too_many_liters = await client.get("/api/public/bonus-preview", params={"fuel_id": fuel_id, "liters": "300"})
    unknown_fuel = await client.get("/api/public/bonus-preview", params={"fuel_id": 9999, "liters": "10"})

    assert both.status_code == 400
    assert neither.status_code == 400
    assert too_many_liters.status_code == 400
    assert unknown_fuel.status_code == 404


async def test_admin_can_hide_calculator_on_landing(client: AsyncClient, db_session: AsyncSession):
    await _seed_fuel_and_rule(db_session)
    calc_tag = re.compile(r'<section[^>]*id="calc"[^>]*>')

    assert calc_tag.search((await client.get("/")).text).group(0).count(" hidden") == 0

    anonymous = await client.put("/api/admin/settings/calculator", json={"enabled": False})
    assert anonymous.status_code == 401

    await _login_admin(client)
    off = await client.put("/api/admin/settings/calculator", json={"enabled": False})
    assert off.status_code == 200 and off.json() == {"enabled": False}
    assert (await client.get("/api/admin/settings/calculator")).json() == {"enabled": False}
    assert " hidden" in calc_tag.search((await client.get("/")).text).group(0)

    on = await client.put("/api/admin/settings/calculator", json={"enabled": True})
    assert on.status_code == 200
    assert calc_tag.search((await client.get("/")).text).group(0).count(" hidden") == 0


async def test_landing_is_public_and_shows_live_data(client: AsyncClient, db_session: AsyncSession):
    db_session.add(FuelPrice(code="AI92", name="АИ-92", price_per_liter=Decimal("11.40"), is_active=True))
    db_session.add(FuelPrice(code="OLD", name="Снятое топливо", price_per_liter=Decimal("9.00"), is_active=False))
    db_session.add(AccrualRule(
        location=Location.fuel,
        client_level=ClientLevel.gold,
        accrual_type=AccrualType.percent,
        accrual_value=Decimal("5.0000"),
        min_purchase=Decimal("0"),
        active_from=date(2020, 1, 1),
        active_to=None,
    ))
    await db_session.commit()

    resp = await client.get("/", follow_redirects=False)

    assert resp.status_code == 200
    html = resp.text
    assert "RAVIL" in html
    assert "АИ-92" in html and "11.40" in html
    assert "Снятое топливо" not in html
    assert 'data-count="5">5</span>%' in html
    assert 'href="/mobile"' in html
    assert 'href="/staff-login"' in html
