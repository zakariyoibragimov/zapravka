from __future__ import annotations

import io
from decimal import Decimal

from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AccrualRule, AccrualType, Client, ClientLevel, Location, Transaction
from app.utils.datetime import local_today
from tests.test_shop_catalog import _login_admin
from tests.test_wash_bookings import _client_headers

CARD = {"bank": "Алиф", "number": "4444555566667777", "holder": "Р. Равил"}


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (400, 700), (240, 240, 240)).save(out, format="PNG")
    return out.getvalue()


async def _setup_shop(client: AsyncClient, db_session: AsyncSession, **config) -> dict:
    db_session.add(AccrualRule(location=Location.base, client_level=ClientLevel.bronze, accrual_type=AccrualType.percent,
                               accrual_value=Decimal("3"), min_purchase=0, active_from=local_today()))
    await db_session.commit()
    await _login_admin(client)
    await client.put("/api/admin/shop/enabled", json={"enabled": True})
    cola = (await client.post("/api/admin/shop/products", json={"name": "Кола", "price": "150.00"})).json()
    oil = (await client.post("/api/admin/shop/products", json={"name": "Масло", "price": "300.00"})).json()
    gone = (await client.post("/api/admin/shop/products", json={"name": "Нет", "price": "5", "in_stock": False})).json()
    body = {"enabled": True, "delivery_enabled": True, "delivery_min_total": "400", "delivery_fee": "0",
            "pickup_pay_on_site": True, "cards": [CARD], **config}
    saved = await client.put("/api/admin/shop/orders-config", json=body)
    assert saved.status_code == 200, saved.text
    client.cookies.clear()
    return {"cola": cola["id"], "oil": oil["id"], "gone": gone["id"]}


async def test_orders_hidden_until_admin_enables(client: AsyncClient, db_session: AsyncSession):
    headers = await _client_headers(db_session)
    assert (await client.get("/api/mobile/app-config")).json()["shop_orders"] is None
    resp = await client.post("/api/mobile/shop/orders", headers=headers, json={
        "items": [{"product_id": 1, "quantity": 1}], "delivery_method": "pickup", "payment_method": "on_site"})
    assert resp.status_code == 409

    await _login_admin(client)
    # Нельзя включить без карт и без оплаты на месте
    bad = await client.put("/api/admin/shop/orders-config", json={"enabled": True, "pickup_pay_on_site": False, "cards": []})
    assert bad.status_code == 400


async def test_delivery_threshold_transfer_payment_and_bonus(client: AsyncClient, db_session: AsyncSession):
    ids = await _setup_shop(client, db_session)
    headers = await _client_headers(db_session)

    config = (await client.get("/api/mobile/app-config")).json()["shop_orders"]
    assert config["delivery_min_total"] == "400.00" and "cards" not in config
    assert (await client.get("/api/mobile/shop/orders", headers=headers)).json()["config"]["cards"][0]["number"] == "4444 5555 6666 7777"

    # 150 < 400 — доставки нет, только самовывоз
    small = {"items": [{"product_id": ids["cola"], "quantity": 1}], "delivery_method": "delivery",
             "payment_method": "transfer", "address": "ул. Рудаки 10"}
    resp = await client.post("/api/mobile/shop/orders", headers=headers, json=small)
    assert resp.status_code == 400 and "400" in resp.json()["detail"]
    # Нет в наличии — заказать нельзя
    resp = await client.post("/api/mobile/shop/orders", headers=headers, json={**small, "items": [{"product_id": ids["gone"], "quantity": 1}],
                                                                              "delivery_method": "pickup"})
    assert resp.status_code == 409
    # Доставка — только с переводом
    big = {**small, "items": [{"product_id": ids["cola"], "quantity": 1}, {"product_id": ids["oil"], "quantity": 1}]}
    assert (await client.post("/api/mobile/shop/orders", headers=headers, json={**big, "payment_method": "on_site"})).status_code == 400

    created = await client.post("/api/mobile/shop/orders", headers=headers, json=big)
    assert created.status_code == 200, created.text
    order = created.json()["order"]
    assert order["total"] == "450.00" and order["delivery_method"] == "delivery" and order["status"] == "new"

    # Без чека сообщить об оплате нельзя
    no_receipt = await client.post(f"/api/mobile/shop/orders/{order['id']}/paid", headers=headers)
    assert no_receipt.status_code == 400 and "чек" in no_receipt.json()["detail"]
    # Клиент сообщает об оплате и прикладывает чек
    paid =await client.post(f"/api/mobile/shop/orders/{order['id']}/paid", headers=headers, files={"file": ("p.png", _png(), "image/png")})
    assert paid.status_code == 200 and paid.json()["orders"][0]["has_receipt"] is True
    # Отменить после сообщения об оплате всё ещё можно, пока не принят — но проверим админа
    await _login_admin(client)
    listing = (await client.get("/api/admin/shop/orders?status=open")).json()
    assert listing["summary"] == {"new": 1, "payment_to_check": 1}
    receipt = await client.get(f"/api/admin/shop/orders/{order['id']}/receipt")
    assert receipt.status_code == 200 and receipt.headers["content-type"] == "image/webp"

    # Отправить в доставку или выдать без подтверждённой оплаты нельзя
    assert (await client.post(f"/api/admin/shop/orders/{order['id']}/ready", json={})).status_code == 409
    assert (await client.post(f"/api/admin/shop/orders/{order['id']}/done", json={})).status_code == 409
    assert (await client.post(f"/api/admin/shop/orders/{order['id']}/confirm", json={})).json()["status"] == "confirmed"
    assert (await client.post(f"/api/admin/shop/orders/{order['id']}/paid", json={})).json()["paid"] is True
    done = (await client.post(f"/api/admin/shop/orders/{order['id']}/done", json={})).json()
    assert done["status"] == "done" and done["bonus_amount"] == "13.50"  # 3% от 450

    owner = (await db_session.execute(select(Client).where(Client.first_name == "Рустам"))).scalar_one()
    await db_session.refresh(owner)
    assert owner.bonus_balance == Decimal("13.50")
    tx = (await db_session.execute(select(Transaction).where(Transaction.check_id == f"order-{order['id']}"))).scalar_one()
    assert tx.purchase_amount == Decimal("450.00")
    # Повторно бонусы не начисляются
    assert (await client.post(f"/api/admin/shop/orders/{order['id']}/done", json={})).status_code == 409


async def test_pickup_on_site_and_client_cancel(client: AsyncClient, db_session: AsyncSession):
    ids = await _setup_shop(client, db_session)
    headers = await _client_headers(db_session)
    body = {"items": [{"product_id": ids["cola"], "quantity": 2}], "delivery_method": "pickup", "payment_method": "on_site"}
    first = (await client.post("/api/mobile/shop/orders", headers=headers, json=body)).json()["order"]
    assert first["total"] == "300.00" and first["address"] is None

    # Неподтверждённых заказов не больше трёх
    for _ in range(2):
        assert (await client.post("/api/mobile/shop/orders", headers=headers, json=body)).status_code == 200
    assert (await client.post("/api/mobile/shop/orders", headers=headers, json=body)).status_code == 429

    cancelled = await client.post(f"/api/mobile/shop/orders/{first['id']}/cancel", headers=headers)
    assert next(o for o in cancelled.json()["orders"] if o["id"] == first["id"])["status"] == "cancelled"

    # Оплата при получении: выдача сразу отмечает оплату
    second = (await client.get("/api/mobile/shop/orders", headers=headers)).json()["orders"][0]
    await _login_admin(client)
    done = (await client.post(f"/api/admin/shop/orders/{second['id']}/done", json={})).json()
    assert done["paid"] is True and done["bonus_amount"] == "9.00"
    client.cookies.clear()
    assert (await client.post(f"/api/mobile/shop/orders/{second['id']}/cancel", headers=headers)).status_code == 409

    # Чужой заказ недоступен
    other = await _client_headers(db_session, "+992907777777")
    assert (await client.post(f"/api/mobile/shop/orders/{second['id']}/cancel", headers=other)).status_code == 404


async def test_cashier_handles_shop_orders(client: AsyncClient, db_session: AsyncSession):
    from tests.test_api_cash import _cashier_headers

    ids = await _setup_shop(client, db_session)
    headers = await _client_headers(db_session)
    body = {"items": [{"product_id": ids["cola"], "quantity": 1}], "delivery_method": "pickup", "payment_method": "on_site"}
    order = (await client.post("/api/mobile/shop/orders", headers=headers, json=body)).json()["order"]

    # Без входа кассира заказов не видно
    assert (await client.get("/api/venue/shop-orders")).status_code == 401

    cashier = await _cashier_headers(client, db_session)
    listing = await client.get("/api/venue/shop-orders", headers=cashier)
    assert listing.status_code == 200 and listing.json()["orders"][0]["id"] == order["id"]
    assert listing.json()["summary"]["new"] == 1

    assert (await client.post(f"/api/venue/shop-orders/{order['id']}/confirm", headers=cashier, json={})).json()["status"] == "confirmed"
    done = (await client.post(f"/api/venue/shop-orders/{order['id']}/done", headers=cashier, json={})).json()
    assert done["status"] == "done" and done["handled_by"] == "Тестовый кассир" and done["paid"] is True


async def test_admin_orders_page(client: AsyncClient):
    assert (await client.get("/admin/shop-orders", follow_redirects=False)).status_code in (302, 303, 307)
    await _login_admin(client)
    page = await client.get("/admin/shop-orders")
    assert page.status_code == 200 and 'id="ordersList"' in page.text


async def test_shop_report_and_excel_export(client: AsyncClient, db_session: AsyncSession):
    ids = await _setup_shop(client, db_session)
    headers = await _client_headers(db_session)
    body = {"items": [{"product_id": ids["cola"], "quantity": 2}, {"product_id": ids["oil"], "quantity": 1}],
            "delivery_method": "pickup", "payment_method": "on_site"}
    done = (await client.post("/api/mobile/shop/orders", headers=headers, json=body)).json()["order"]
    cancelled = (await client.post("/api/mobile/shop/orders", headers=headers, json=body)).json()["order"]
    await _login_admin(client)
    await client.post(f"/api/admin/shop/orders/{done['id']}/done", json={})
    await client.post(f"/api/admin/shop/orders/{cancelled['id']}/cancel", json={})

    report = (await client.get("/api/admin/shop/report")).json()
    s = report["summary"]
    assert (s["orders"], s["done"], s["cancelled"]) == (2, 1, 1)
    assert s["revenue"] == "600.00" and s["average"] == "600.00" and s["items_sold"] == 3 and s["bonus"] == "18.00"
    assert [(p["name"], p["quantity"], p["revenue"]) for p in report["top_products"]] == [("Кола", 2, "300.00"), ("Масло", 1, "300.00")]
    assert next(r for r in report["by_delivery"] if r["key"] == "pickup")["orders"] == 1
    assert sum(float(d["revenue"]) for d in report["by_day"]) == 600

    assert (await client.get("/api/admin/shop/report?date_from=2026-05-01&date_to=2026-01-01")).status_code == 400
    for kind in ("orders", "products"):
        xlsx = await client.get(f"/api/admin/shop/report/export?kind={kind}")
        assert xlsx.status_code == 200 and xlsx.content[:2] == b"PK"
    page = await client.get("/admin/shop-report")
    assert page.status_code == 200 and 'id="srTop"' in page.text
