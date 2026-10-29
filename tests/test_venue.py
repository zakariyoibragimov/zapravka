from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.venue import VenueError, is_open_now, normalize_hours
from app.utils.datetime import local_now
from tests.test_api_cash import _cashier_headers


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/admin/login",
        json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
    )
    assert resp.status_code == 200


def test_hours_normalization_and_overnight_schedule():
    assert normalize_hours("") == ""
    assert normalize_hours("круглосуточно") == "24/7"
    assert normalize_hours("8:00-22:00") == "08:00–22:00"
    with pytest.raises(VenueError):
        normalize_hours("с утра до вечера")

    noon = datetime(2026, 10, 20, 12, 0)
    night = datetime(2026, 10, 20, 2, 0)
    assert is_open_now("08:00–22:00", noon) is True
    assert is_open_now("08:00–22:00", night) is False
    assert is_open_now("20:00–08:00", night) is True
    assert is_open_now("20:00–08:00", noon) is False
    assert is_open_now("24/7", night) is True
    assert is_open_now("", noon) is None


async def test_admin_manages_price_list_and_landing_shows_it(client: AsyncClient):
    await _login_admin(client)

    no_price = await client.post("/api/admin/wash-services", json={"name": "Экспресс"})
    assert no_price.status_code == 422

    express = await client.post("/api/admin/wash-services", json={
        "name": "Экспресс", "duration_minutes": 20, "price": "30.00", "sort_order": 1,
    })
    assert express.status_code == 201
    hidden = await client.post("/api/admin/wash-services", json={
        "name": "Скрытая", "price": "10.00", "is_active": False,
    })
    assert hidden.status_code == 201

    future = (local_now() + timedelta(days=2)).replace(tzinfo=None).isoformat(timespec="minutes")
    past = (local_now() - timedelta(days=1)).replace(tzinfo=None).isoformat(timespec="minutes")
    await client.post("/api/admin/shop-promos", json={"title": "Кофе + хот-дог", "price": "25.00", "ends_at": future})
    await client.post("/api/admin/shop-promos", json={"title": "Прошедшая акция", "ends_at": past})

    hours = await client.put("/api/admin/venue/hours", json={"shop": "24/7", "wash": "00:00-24:00"})
    assert hours.status_code == 200
    bad_hours = await client.put("/api/admin/venue/hours", json={"shop": "всегда", "wash": ""})
    assert bad_hours.status_code == 400

    data = (await client.get("/api/public/landing")).json()
    assert [s["name"] for s in data["wash"]["services"]] == ["Экспресс"]
    assert data["wash"]["services"][0]["price"] == "30.00"
    assert "contacts" in data and "photos" in data
    assert [p["title"] for p in data["shop"]["promos"]] == ["Кофе + хот-дог"]
    assert data["shop"]["open_now"] is True

    service_id = express.json()["id"]
    updated = await client.put(f"/api/admin/wash-services/{service_id}", json={
        "name": "Экспресс", "price": "35.00",
    })
    assert updated.json()["price"] == "35.00"
    # Новая цена сразу в публичных данных (их читают и сайт, и мобильное приложение)
    assert (await client.get("/api/public/landing")).json()["wash"]["services"][0]["price"] == "35.00"
    assert (await client.delete(f"/api/admin/wash-services/{service_id}")).status_code == 204


async def test_cashier_switches_wash_status(client: AsyncClient, db_session: AsyncSession):
    anon = await client.put("/api/venue/wash-status", json={"status": "closed"})
    assert anon.status_code == 401

    headers = await _cashier_headers(client, db_session)
    bad = await client.put("/api/venue/wash-status", json={"status": "queue"}, headers=headers)
    assert bad.status_code == 400

    queue = await client.put("/api/venue/wash-status", json={"status": "queue", "queue_minutes": 15}, headers=headers)
    assert queue.json() == {"status": "queue", "queue_minutes": 15}

    data = (await client.get("/api/public/landing")).json()
    assert data["wash"]["status"] == "queue"
    assert data["wash"]["queue_minutes"] == 15


async def test_promo_end_time_is_shown_in_station_time(client: AsyncClient):
    """Админка видит время окончания акции по часам АЗС, как его и ввели."""
    await _login_admin(client)
    created = await client.post("/api/admin/shop-promos", json={"title": "Ночная акция", "ends_at": "2030-05-01T20:00"})
    assert created.status_code == 201
    assert created.json()["ends_at_local"] == "2030-05-01T20:00"
    listed = (await client.get("/api/admin/venue")).json()["shop_promos"]
    assert listed[0]["ends_at_local"] == "2030-05-01T20:00"
