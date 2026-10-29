from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FuelPrice
from app.services import fx_rates
from app.services.app_settings import set_setting

SOURCE_PAYLOAD = {
    "result": "success",
    "time_last_update_unix": 1792368152,
    "rates": {"USD": 1, "TJS": 9.23, "RUB": 83.2, "EUR": 0.9},
}


class _FakeClient:
    calls = 0
    payload = SOURCE_PAYLOAD
    fail = False

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        _FakeClient.calls += 1
        if _FakeClient.fail:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json=_FakeClient.payload, request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def fake_source(monkeypatch):
    _FakeClient.calls = 0
    _FakeClient.fail = False
    monkeypatch.setattr(fx_rates, "_last_failure_at", None)
    monkeypatch.setattr(fx_rates.httpx, "AsyncClient", _FakeClient)


async def test_refresh_stores_rates_and_reuses_fresh_cache(db_session: AsyncSession):
    first = await fx_rates.refresh_fx_rates(db_session)
    second = await fx_rates.refresh_fx_rates(db_session)

    assert first["rates"] == {"TJS": 9.23, "RUB": 83.2, "USD": 1.0}
    assert second["rates"] == first["rates"]
    assert _FakeClient.calls == 1


async def test_stale_rates_are_refreshed(db_session: AsyncSession):
    old = {
        "rates": {"TJS": 10.0, "RUB": 90.0, "USD": 1.0},
        "updated_at": "2026-01-01T00:00:00+00:00",
        "fetched_at": (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),
    }
    await set_setting(db_session, fx_rates.FX_SETTING_KEY, json.dumps(old))
    await db_session.commit()

    fresh = await fx_rates.refresh_fx_rates(db_session)

    assert fresh["rates"]["TJS"] == 9.23
    assert _FakeClient.calls == 1


async def test_source_failure_keeps_last_known_rates(db_session: AsyncSession):
    await fx_rates.refresh_fx_rates(db_session)
    _FakeClient.fail = True

    kept = await fx_rates.refresh_fx_rates(db_session, force=True)

    assert kept["rates"]["TJS"] == 9.23


async def test_public_landing_api_returns_live_prices_and_rates(client: AsyncClient, db_session: AsyncSession):
    db_session.add(FuelPrice(code="AI92", name="АИ-92", price_per_liter=Decimal("11.40"), is_active=True))
    db_session.add(FuelPrice(code="OLD", name="Снятое", price_per_liter=Decimal("9.00"), is_active=False))
    await db_session.commit()

    resp = await client.get("/api/public/landing")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    data = resp.json()
    assert [f["name"] for f in data["fuels"]] == ["АИ-92"]
    assert data["fuels"][0]["price"] == "11.40"
    assert data["fuels"][0]["badge"] == "92"
    assert data["fx"]["rates"]["TJS"] == 9.23
    assert data["fx"]["source"] == "ExchangeRate-API"


async def test_landing_has_no_levels_section(client: AsyncClient):
    html = (await client.get("/")).text
    assert 'id="levels"' not in html
    assert "Серебро" not in html and "Золото" not in html
