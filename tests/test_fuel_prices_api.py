from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from tests.test_api_cash import _cashier_headers

NEW_FUEL = {"code": "AI95", "name": "АИ-95", "price_per_liter": "12.50"}


async def test_fuel_price_changes_require_staff(client: AsyncClient):
    create_resp = await client.post("/api/fuel-prices", json=NEW_FUEL)
    patch_resp = await client.patch("/api/fuel-prices/1", json={"price_per_liter": "1.00"})
    delete_resp = await client.delete("/api/fuel-prices/1")

    assert create_resp.status_code == 401
    assert patch_resp.status_code == 401
    assert delete_resp.status_code == 401


async def test_fuel_price_list_stays_public(client: AsyncClient):
    resp = await client.get("/api/fuel-prices")
    assert resp.status_code == 200


async def test_cashier_can_manage_fuel_prices(client: AsyncClient, db_session: AsyncSession):
    headers = await _cashier_headers(client, db_session)
    client.cookies.clear()

    create_resp = await client.post("/api/fuel-prices", json=NEW_FUEL, headers=headers)
    assert create_resp.status_code == 200
    fuel_id = create_resp.json()["id"]

    patch_resp = await client.patch(f"/api/fuel-prices/{fuel_id}", json={"price_per_liter": "13.00"}, headers=headers)
    assert patch_resp.status_code == 200
    assert patch_resp.json()["price_per_liter"] == "13.00"

    delete_resp = await client.delete(f"/api/fuel-prices/{fuel_id}", headers=headers)
    assert delete_resp.status_code == 200


async def test_admin_session_can_manage_fuel_prices(client: AsyncClient):
    login_resp = await client.post(
        "/api/admin/login",
        json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
    )
    assert login_resp.status_code == 200

    create_resp = await client.post("/api/fuel-prices", json=NEW_FUEL)
    assert create_resp.status_code == 200
