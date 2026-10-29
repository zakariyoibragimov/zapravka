from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import Client, WashBooking, WashService
from app.services.app_settings import set_setting
from app.services.auth import create_access_token
from app.services.transactions import normalize_phone
from app.services.venue import WASH_BOOKING_KEY, WASH_HOURS_KEY
from app.utils.datetime import local_now
from tests.test_api_cash import _cashier_headers


@pytest_asyncio.fixture(autouse=True)
async def booking_enabled(db_session: AsyncSession):
    """Администратор включил запись на мойку (по умолчанию она выключена)."""
    await set_setting(db_session, WASH_BOOKING_KEY, "1")
    await db_session.commit()


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/admin/login",
        json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
    )
    assert resp.status_code == 200


async def _client_headers(session: AsyncSession, phone: str = "+992901234567") -> dict[str, str]:
    phone = normalize_phone(phone)
    session.add(Client(phone=phone, first_name="Рустам"))
    await session.commit()
    return {"Authorization": f"Bearer {create_access_token(phone)}"}


async def _service(session: AsyncSession, minutes: int = 40) -> WashService:
    service = WashService(name="Комплекс", duration_minutes=minutes, price_sedan=Decimal("60"), is_active=True)
    session.add(service)
    await session.commit()
    return service


def _at(hours: float) -> str:
    """Время АЗС через N часов, как его отправляет поле datetime-local."""
    return (local_now() + timedelta(hours=hours)).replace(second=0, microsecond=0, tzinfo=None).isoformat(timespec="minutes")


async def test_client_request_is_confirmed_by_cashier_and_blocks_the_time(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    bob = await _client_headers(db_session, "+79001234567")
    cashier = await _cashier_headers(client, db_session)

    created = await client.post(
        "/api/mobile/wash-bookings",
        json={"service_id": service.id, "desired_at": _at(3), "comment": "Белая Camry"},
        headers=alice,
    )
    assert created.status_code == 200, created.text
    booking = created.json()["bookings"][0]
    assert booking["status"] == "pending" and booking["service_name"] == "Комплекс" and booking["price"] == "60.00"

    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    assert overview["pending_count"] == 1
    assert overview["pending"][0]["client_name"] == "Рустам"
    assert overview["pending"][0]["comment"] == "Белая Camry"

    confirmed = await client.post(f"/api/venue/wash-bookings/{booking['id']}/confirm", headers=cashier)
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "confirmed"
    assert confirmed.json()["handled_by"] == "Тестовый кассир"

    mine = (await client.get("/api/mobile/wash-bookings", headers=alice)).json()
    assert mine["bookings"][0]["status"] == "confirmed"

    # Другой клиент видит занятое время и не может записаться внахлёст
    other = (await client.get("/api/mobile/wash-bookings", headers=bob)).json()
    assert len(other["busy"]) == 1 and "client_phone" not in other["busy"][0]
    overlap = await client.post(
        "/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(3.5)}, headers=bob
    )
    assert overlap.status_code == 409
    assert "занято" in overlap.json()["detail"]
    later = await client.post(
        "/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(5)}, headers=bob
    )
    assert later.status_code == 200


async def test_cashier_answers_busy_and_client_sees_it(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    cashier = await _cashier_headers(client, db_session)
    booking_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(2)}, headers=alice)
    ).json()["bookings"][0]["id"]

    rejected = await client.post(
        f"/api/venue/wash-bookings/{booking_id}/reject", json={"note": "Свободно с 16:00"}, headers=cashier
    )
    assert rejected.status_code == 200

    mine = (await client.get("/api/mobile/wash-bookings", headers=alice)).json()["bookings"][0]
    assert mine["status"] == "rejected" and mine["staff_note"] == "Свободно с 16:00"
    assert mine["can_cancel"] is False
    # Ответ уже дан — повторно обработать нельзя
    again = await client.post(f"/api/venue/wash-bookings/{booking_id}/confirm", headers=cashier)
    assert again.status_code == 409
    # После отказа можно отправить новую заявку
    retry = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(4)}, headers=alice)
    assert retry.status_code == 200


async def test_one_active_request_per_client_and_cancel(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    first = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(2)}, headers=alice)
    second = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(6)}, headers=alice)
    assert second.status_code == 409

    booking_id = first.json()["bookings"][0]["id"]
    cancelled = await client.post(f"/api/mobile/wash-bookings/{booking_id}/cancel", headers=alice)
    assert cancelled.json()["bookings"][0]["status"] == "cancelled"
    assert (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(6)}, headers=alice)
    ).status_code == 200


async def test_booking_time_is_validated(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)

    async def book(when: str) -> int:
        resp = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": when}, headers=alice)
        return resp.status_code

    assert await book(_at(-1)) == 400
    assert await book(_at(24 * 20)) == 400
    assert (await client.post("/api/mobile/wash-bookings", json={"service_id": 999, "desired_at": _at(2)}, headers=alice)).status_code == 404

    # Ночью мойка закрыта
    await set_setting(db_session, WASH_HOURS_KEY, "08:00–20:00")
    await db_session.commit()
    night = (local_now() + timedelta(days=1)).replace(hour=23, minute=0, second=0, microsecond=0, tzinfo=None)
    assert await book(night.isoformat(timespec="minutes")) == 400


async def test_two_bays_allow_parallel_bookings(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    monkeypatch.setattr(settings, "WASH_BAYS", 2)
    service = await _service(db_session)
    cashier = await _cashier_headers(client, db_session)
    ids = []
    for phone in ("+992901111111", "+992902222222", "+992903333333"):
        headers = await _client_headers(db_session, phone)
        resp = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(3)}, headers=headers)
        assert resp.status_code == 200
        ids.append(resp.json()["bookings"][0]["id"])

    assert (await client.post(f"/api/venue/wash-bookings/{ids[0]}/confirm", headers=cashier)).status_code == 200
    assert (await client.post(f"/api/venue/wash-bookings/{ids[1]}/confirm", headers=cashier)).status_code == 200
    # Оба поста заняты — третью подтвердить нельзя, кассир отвечает «Занято»
    assert (await client.post(f"/api/venue/wash-bookings/{ids[2]}/confirm", headers=cashier)).status_code == 409


async def test_bookings_require_auth_and_are_private(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    bob = await _client_headers(db_session, "+79001234567")
    booking_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(2)}, headers=alice)
    ).json()["bookings"][0]["id"]

    assert (await client.get("/api/venue/wash-bookings")).status_code == 401
    assert (await client.get("/api/venue/wash-bookings", headers=alice)).status_code == 401
    assert (await client.post(f"/api/mobile/wash-bookings/{booking_id}/cancel", headers=bob)).status_code == 404


async def test_account_deletion_cancels_bookings(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    await client.post(
        "/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(2), "comment": "мой номер"}, headers=alice
    )
    resp = await client.request("DELETE", "/api/mobile/account", json={"confirm": True}, headers=alice)
    assert resp.status_code == 200

    db_session.expire_all()
    booking = (await db_session.execute(select(WashBooking))).scalar_one()
    assert booking.status == "cancelled" and booking.comment is None


async def test_booking_is_disabled_by_default(client: AsyncClient, db_session: AsyncSession):
    await set_setting(db_session, WASH_BOOKING_KEY, "")
    await db_session.commit()
    service = await _service(db_session)
    alice = await _client_headers(db_session)

    landing = (await client.get("/api/public/landing")).json()
    assert landing["wash"]["booking_enabled"] is False
    assert (await client.get("/api/mobile/wash-bookings", headers=alice)).json()["enabled"] is False
    resp = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(2)}, headers=alice)
    assert resp.status_code == 403


async def test_only_admin_can_toggle_booking(client: AsyncClient, db_session: AsyncSession):
    cashier = await _cashier_headers(client, db_session)
    assert (await client.put("/api/admin/venue/booking", json={"enabled": False}, headers=cashier)).status_code in (401, 403)
    client.cookies.clear()
    assert (await client.put("/api/admin/venue/booking", json={"enabled": False})).status_code in (401, 403)

    await _login_admin(client)
    assert (await client.get("/api/admin/venue")).json()["booking_enabled"] is True
    resp = await client.put("/api/admin/venue/booking", json={"enabled": False})
    assert resp.status_code == 200 and resp.json()["enabled"] is False
    assert (await client.get("/api/public/landing")).json()["wash"]["booking_enabled"] is False


async def test_disabling_answers_pending_requests_and_keeps_confirmed(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    bob = await _client_headers(db_session, "+79001234567")
    cashier = await _cashier_headers(client, db_session)
    first = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(2)}, headers=alice)
    ).json()["bookings"][0]["id"]
    await client.post(f"/api/venue/wash-bookings/{first}/confirm", headers=cashier)
    second = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(5)}, headers=bob)
    ).json()["bookings"][0]["id"]

    await _login_admin(client)
    resp = await client.put("/api/admin/venue/booking", json={"enabled": False})
    assert resp.json()["closed_pending"] == 1

    bob_view = (await client.get("/api/mobile/wash-bookings", headers=bob)).json()
    assert bob_view["bookings"][0]["status"] == "rejected"
    assert bob_view["bookings"][0]["staff_note"] == "Запись на мойку временно отключена"
    assert (await client.get("/api/mobile/wash-bookings", headers=alice)).json()["bookings"][0]["status"] == "confirmed"

    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    assert overview["enabled"] is False and overview["pending_count"] == 0 and len(overview["confirmed"]) == 1
    assert second


async def test_history_for_admin_cashier_and_client(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session, minutes=20)
    alice = await _client_headers(db_session)
    bob = await _client_headers(db_session, "+79001234567")
    cashier = await _cashier_headers(client, db_session)

    # Алиса: выполненная мойка; Боб: отказ «занято»
    a_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(1)}, headers=alice)
    ).json()["bookings"][0]["id"]
    await client.post(f"/api/venue/wash-bookings/{a_id}/confirm", headers=cashier)
    await client.post(f"/api/venue/wash-bookings/{a_id}/done", headers=cashier)
    b_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(1)}, headers=bob)
    ).json()["bookings"][0]["id"]
    await client.post(f"/api/venue/wash-bookings/{b_id}/reject", json={"note": "Позже"}, headers=cashier)

    # Касса: выполненные сегодня (если «через час» ещё сегодня по времени АЗС)
    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    if (local_now() + timedelta(hours=1)).date() == local_now().date():
        assert [b["id"] for b in overview["done_today"]] == [a_id]

    # Клиент: полная история
    history = (await client.get("/api/mobile/wash-bookings?limit=50", headers=alice)).json()
    assert [b["status"] for b in history["bookings"]] == ["done"]
    assert (await client.get("/api/mobile/wash-bookings?limit=500", headers=alice)).status_code == 422

    # Админка: история, фильтры, счётчики, выгрузка
    await _login_admin(client)
    data = (await client.get("/api/admin/wash-bookings")).json()
    assert data["total"] == 2
    assert data["stats"]["done"] == 1 and data["stats"]["rejected"] == 1 and data["stats"]["all"] == 2
    assert data["stats"]["done_revenue"] == "60.00"
    assert data["items"][0]["handled_by"] == "Тестовый кассир"

    done = (await client.get("/api/admin/wash-bookings?status=done")).json()
    assert [i["id"] for i in done["items"]] == [a_id]
    by_phone = (await client.get("/api/admin/wash-bookings?q=7900123")).json()
    assert [i["id"] for i in by_phone["items"]] == [b_id]
    by_name = (await client.get("/api/admin/wash-bookings?q=Рустам")).json()
    assert by_name["total"] == 2  # оба клиента в тесте — «Рустам»
    tomorrow = (local_now() + timedelta(days=3)).date().isoformat()
    assert (await client.get(f"/api/admin/wash-bookings?date_from={tomorrow}")).json()["total"] == 0
    assert (await client.get("/api/admin/wash-bookings?status=bogus")).status_code == 400

    export = await client.get("/api/admin/wash-bookings/export")
    assert export.status_code == 200
    assert "spreadsheetml" in export.headers["content-type"]


async def test_admin_history_requires_admin(client: AsyncClient, db_session: AsyncSession):
    cashier = await _cashier_headers(client, db_session)
    client.cookies.clear()
    assert (await client.get("/api/admin/wash-bookings", headers=cashier)).status_code in (401, 403)
    assert (await client.get("/api/admin/wash-bookings/export")).status_code in (401, 403)


async def test_admin_bookings_page(client: AsyncClient):
    assert (await client.get("/admin/wash-bookings", follow_redirects=False)).status_code in (302, 303, 307)
    await _login_admin(client)
    page = await client.get("/admin/wash-bookings")
    assert page.status_code == 200 and 'id="wbStats"' in page.text
    assert 'href="/admin/wash-bookings"' in page.text


async def test_cashier_sees_cancelled_and_declined_bookings(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session)
    alice = await _client_headers(db_session)
    bob = await _client_headers(db_session, "+79001234567")
    cashier = await _cashier_headers(client, db_session)

    a_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(3)}, headers=alice)
    ).json()["bookings"][0]["id"]
    await client.post(f"/api/venue/wash-bookings/{a_id}/confirm", headers=cashier)
    await client.post(f"/api/mobile/wash-bookings/{a_id}/cancel", headers=alice)
    b_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": _at(5)}, headers=bob)
    ).json()["bookings"][0]["id"]
    # «Занято» без комментария тоже работает
    resp = await client.post(f"/api/venue/wash-bookings/{b_id}/reject", json={"note": None}, headers=cashier)
    assert resp.status_code == 200 and resp.json()["status"] == "rejected"

    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    assert overview["confirmed"] == [] and overview["pending"] == []
    by_id = {b["id"]: b["status"] for b in overview["cancelled"]}
    assert by_id == {a_id: "cancelled", b_id: "rejected"}


async def test_app_page_and_service_worker_are_not_cached(client: AsyncClient):
    assert (await client.get("/mobile")).headers["cache-control"] == "no-cache"
    assert (await client.get("/sw.js")).headers["cache-control"] == "no-cache"


async def test_admin_sets_phone_for_call_button(client: AsyncClient, db_session: AsyncSession):
    from app.services.contacts import ContactError, normalize_admin_phone

    assert normalize_admin_phone("+992 (90) 123-45-67") == "+992901234567"
    assert normalize_admin_phone("") == ""
    for bad in ("12", "+992 90 abc", "1" * 16):
        try:
            normalize_admin_phone(bad)
        except ContactError:
            pass
        else:
            raise AssertionError(bad)

    assert "phone" not in (await client.get("/api/public/landing")).json()["contacts"]
    cashier = await _cashier_headers(client, db_session)
    assert (await client.put("/api/admin/venue/phone", json={"phone": "+992901234567"}, headers=cashier)).status_code in (401, 403)

    await _login_admin(client)
    assert (await client.put("/api/admin/venue/phone", json={"phone": "звоните"})).status_code == 400
    saved = await client.put("/api/admin/venue/phone", json={"phone": "+992 90 123 45 67"})
    assert saved.json() == {"phone": "+992901234567"}
    assert (await client.get("/api/admin/venue")).json()["admin_phone"] == "+992901234567"
    assert (await client.get("/api/public/landing")).json()["contacts"]["phone"] == "+992901234567"

    # Пустое значение убирает кнопку
    await client.put("/api/admin/venue/phone", json={"phone": ""})
    assert "phone" not in (await client.get("/api/public/landing")).json()["contacts"]


async def _done_booking(client: AsyncClient, db_session: AsyncSession, cashier: dict, headers: dict, service_id: int) -> dict:
    booking_id = (
        await client.post("/api/mobile/wash-bookings", json={"service_id": service_id, "desired_at": _at(2)}, headers=headers)
    ).json()["bookings"][0]["id"]
    await client.post(f"/api/venue/wash-bookings/{booking_id}/confirm", headers=cashier)
    resp = await client.post(f"/api/venue/wash-bookings/{booking_id}/done", headers=cashier)
    assert resp.status_code == 200
    return resp.json()


async def test_wash_bonus_is_configured_by_admin_and_accrued_on_done(client: AsyncClient, db_session: AsyncSession):
    from app.db.models import Transaction

    service = await _service(db_session)  # 60.00
    alice = await _client_headers(db_session)
    cashier = await _cashier_headers(client, db_session)

    # По умолчанию выключено — бонусов нет
    first = await _done_booking(client, db_session, cashier, alice, service.id)
    assert first["bonus_amount"] is None
    assert (await client.get("/api/public/landing")).json()["wash"]["bonus"] is None

    # Настраивать может только администратор
    assert (await client.put("/api/admin/venue/wash-bonus", json={"enabled": True, "mode": "percent", "value": "10"},
                             headers=cashier)).status_code in (401, 403)
    await _login_admin(client)
    assert (await client.put("/api/admin/venue/wash-bonus", json={"enabled": True, "mode": "percent", "value": "150"})).status_code == 400
    assert (await client.put("/api/admin/venue/wash-bonus", json={"enabled": True, "mode": "percent", "value": "0"})).status_code == 400
    saved = await client.put("/api/admin/venue/wash-bonus", json={"enabled": True, "mode": "percent", "value": "10"})
    assert saved.json() == {"enabled": True, "mode": "percent", "value": "10.00"}
    assert (await client.get("/api/admin/venue")).json()["wash_bonus"]["enabled"] is True
    assert (await client.get("/api/public/landing")).json()["wash"]["bonus"] == {"mode": "percent", "value": "10.00"}
    client.cookies.clear()

    # 10% от 60 = 6 бонусов: в заявке, в балансе, в истории клиента и с кассиром в операции
    done = await _done_booking(client, db_session, cashier, alice, service.id)
    assert done["bonus_amount"] == "6.00"
    card = (await client.get("/api/mobile/client-card", headers=alice)).json()
    assert Decimal(str(card["bonus_balance"])) == Decimal("6.00")
    wash_tx = [h for h in card["history"] if h.get("location") == "wash"]
    assert len(wash_tx) == 1 and Decimal(wash_tx[0]["amount_bonus"]) == Decimal("6.00")
    assert (await client.get("/api/mobile/wash-bookings", headers=alice)).json()["bookings"][0]["bonus_amount"] == "6.00"
    tx = (await db_session.execute(select(Transaction).where(Transaction.check_id == f"wash-{done['id']}"))).scalar_one()
    assert tx.cashier_id is not None

    # Фиксированная сумма за мойку
    await _login_admin(client)
    await client.put("/api/admin/venue/wash-bonus", json={"enabled": True, "mode": "fixed", "value": "15"})
    client.cookies.clear()
    fixed = await _done_booking(client, db_session, cashier, alice, service.id)
    assert fixed["bonus_amount"] == "15.00"

    # Повторно «Выполнено» не начисляет второй раз
    again = await client.post(f"/api/venue/wash-bookings/{fixed['id']}/done", headers=cashier)
    assert again.status_code == 409
    card = (await client.get("/api/mobile/client-card", headers=alice)).json()
    assert Decimal(str(card["bonus_balance"])) == Decimal("21.00")


def test_wash_bonus_rounding():
    from app.services.wash_bonus import wash_bonus_for

    assert wash_bonus_for({"enabled": True, "mode": "percent", "value": "7"}, Decimal("33.33")) == Decimal("2.33")
    assert wash_bonus_for({"enabled": True, "mode": "percent", "value": "5"}, None) == Decimal("0.00")
    assert wash_bonus_for({"enabled": False, "mode": "fixed", "value": "10"}, Decimal("50")) == Decimal("0.00")


async def test_admin_sets_bays_and_cashier_sees_conflicts_and_free_slots(client: AsyncClient, db_session: AsyncSession):
    service = await _service(db_session, minutes=30)
    cashier = await _cashier_headers(client, db_session)
    # Завтра в 12:00 по времени АЗС — подальше от текущего часа и границы суток
    noon = (local_now() + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0, tzinfo=None)
    when = noon.isoformat(timespec="minutes")

    ids = []
    for phone in ("+992901111111", "+992902222222"):
        headers = await _client_headers(db_session, phone)
        resp = await client.post("/api/mobile/wash-bookings", json={"service_id": service.id, "desired_at": when}, headers=headers)
        assert resp.status_code == 200
        ids.append(resp.json()["bookings"][0]["id"])

    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    first, second = overview["pending"]
    assert [o["id"] for o in first["overlaps"]] == [second["id"]]
    assert first["blocked"] is False and first["desired_date"] == noon.date().isoformat()
    assert overview["today"] == local_now().date().isoformat()
    assert "wash_hours" in overview

    # Подтвердили первого — второй помечен «занято», и ему предложено ближайшее свободное время
    await client.post(f"/api/venue/wash-bookings/{ids[0]}/confirm", headers=cashier)
    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    other = overview["pending"][0]
    assert other["blocked"] is True
    assert other["free_slots"][0] == "12:30"
    assert "12:00" not in other["free_slots"] and len(other["free_slots"]) == 3

    # Администратор добавил второй пост — время больше не занято
    assert (await client.put("/api/admin/venue/wash-bays", json={"bays": 2}, headers=cashier)).status_code in (401, 403)
    await _login_admin(client)
    assert (await client.put("/api/admin/venue/wash-bays", json={"bays": 0})).status_code == 422
    assert (await client.put("/api/admin/venue/wash-bays", json={"bays": 2})).json() == {"bays": 2}
    assert (await client.get("/api/admin/venue")).json()["wash_bays"] == 2
    client.cookies.clear()
    overview = (await client.get("/api/venue/wash-bookings", headers=cashier)).json()
    assert overview["bays"] == 2 and overview["pending"][0]["blocked"] is False
    assert (await client.post(f"/api/venue/wash-bookings/{ids[1]}/confirm", headers=cashier)).status_code == 200


def test_free_slots_respect_opening_hours():
    from types import SimpleNamespace

    from app.services.wash_bookings import free_slots
    from app.utils.datetime import app_timezone

    tz = app_timezone()
    day = (local_now() + timedelta(days=1)).date()
    at = lambda h, m=0: datetime.combine(day, time(h, m), tz)  # noqa: E731
    wanted = SimpleNamespace(id=99, desired_at=at(21, 0), duration_minutes=30)
    busy = [SimpleNamespace(id=1, desired_at=at(21, 0), duration_minutes=60)]
    # Мойка работает до 22:00: после 21:00 места нет, предлагаем более раннее время
    slots = free_slots(wanted, busy, 1, "08:00–22:00", local_now())
    assert slots == ["20:00", "20:15", "20:30"]
