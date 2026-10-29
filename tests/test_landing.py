from __future__ import annotations

from datetime import date
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AccrualRule, AccrualType, ClientLevel, FuelPrice, Location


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
