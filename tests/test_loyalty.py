from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import Client, Location, Transaction
from app.services.auth import create_access_token
from app.services.loyalty import award_birthday_bonuses, birthday_eligible
from app.services.transactions import accrue, normalize_phone
from app.utils.datetime import local_now, local_today
from tests.test_api_cash import _cashier_headers


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post("/api/admin/login", json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD})
    assert resp.status_code == 200


async def _register(client: AsyncClient, phone: str, referral_code: str | None = None) -> tuple[dict, dict]:
    code = (await client.post("/api/mobile/auth/send-code", json={"phone": phone})).json()["code"]
    resp = await client.post("/api/mobile/auth/verify", json={"phone": phone, "code": code, "referral_code": referral_code})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data


async def _client_by_phone(db: AsyncSession, phone: str) -> Client:
    db.expire_all()
    return (await db.execute(select(Client).where(Client.phone == normalize_phone(phone)))).scalar_one()


async def _promo_sum(db: AsyncSession, client_id: int) -> Decimal:
    rows = (await db.execute(select(Transaction).where(Transaction.client_id == client_id, Transaction.location == Location.promo))).scalars().all()
    return sum((t.amount_bonus for t in rows), Decimal("0"))


async def test_referral_is_off_by_default_and_admin_only(client: AsyncClient, db_session: AsyncSession):
    config = (await client.get("/api/mobile/app-config")).json()
    assert config["referral"] is None and config["birthday"] is None

    alice, _ = await _register(client, "+992901111111")
    assert (await client.get("/api/mobile/referral", headers=alice)).json() == {"enabled": False}
    assert (await client.post("/api/mobile/referral/apply", json={"code": "ABCDEF"}, headers=alice)).status_code == 403

    cashier = await _cashier_headers(client, db_session)
    body = {"enabled": True, "referrer_bonus": "50", "friend_bonus": "30", "min_purchase": "100"}
    assert (await client.put("/api/admin/loyalty/referral", json=body, headers=cashier)).status_code in (401, 403)
    client.cookies.clear()
    await _login_admin(client)
    assert (await client.put("/api/admin/loyalty/referral", json={**body, "referrer_bonus": "0", "friend_bonus": "0"})).status_code == 400
    saved = (await client.put("/api/admin/loyalty/referral", json=body)).json()
    assert saved == {"enabled": True, "referrer_bonus": "50.00", "friend_bonus": "30.00", "min_purchase": "100.00"}
    assert (await client.get("/api/mobile/app-config")).json()["referral"] == {
        "referrer_bonus": "50.00", "friend_bonus": "30.00", "min_purchase": "100.00"}


async def test_friend_gets_bonuses_after_first_purchase(client: AsyncClient, db_session: AsyncSession):
    await _login_admin(client)
    await client.put("/api/admin/loyalty/referral", json={"enabled": True, "referrer_bonus": "50", "friend_bonus": "30", "min_purchase": "100"})
    client.cookies.clear()

    alice, _ = await _register(client, "+992901111111")
    code = (await client.get("/api/mobile/referral", headers=alice)).json()["code"]
    assert len(code) == 6

    # Свой код указать нельзя, неверный — не принимается, но вход не ломается
    assert (await client.post("/api/mobile/referral/apply", json={"code": code}, headers=alice)).status_code == 400
    _, bad = await _register(client, "+992902222222", referral_code="ZZZZZZ")
    assert bad["referral"]["applied"] is False

    # Боб регистрируется с кодом Алисы
    bob, data = await _register(client, "+992903333333", referral_code=code.lower())
    assert data["referral"] == {"applied": True}
    info = (await client.get("/api/mobile/referral", headers=alice)).json()
    assert info["invited"] == 1 and info["rewarded"] == 0

    alice_db = await _client_by_phone(db_session, "+992901111111")
    bob_db = await _client_by_phone(db_session, "+992903333333")

    # Покупка меньше минимальной суммы — бонусов по акции ещё нет
    await accrue(db_session, phone=bob_db.phone, purchase_amount=Decimal("50"), fuel_liters=None, cashier_id=None,
                 check_id="CHK-SMALL", location=Location.fuel)
    await db_session.commit()
    assert await _promo_sum(db_session, bob_db.id) == 0

    # Первая подходящая покупка — бонусы обоим, один раз
    for check in ("CHK-1", "CHK-2"):
        await accrue(db_session, phone=bob_db.phone, purchase_amount=Decimal("200"), fuel_liters=None, cashier_id=None,
                     check_id=check, location=Location.fuel)
        await db_session.commit()
    assert await _promo_sum(db_session, bob_db.id) == Decimal("30")
    assert await _promo_sum(db_session, alice_db.id) == Decimal("50")
    info = (await client.get("/api/mobile/referral", headers=alice)).json()
    assert info["rewarded"] == 1 and info["earned"] == "50.00"

    # После покупок код друга указать уже нельзя
    carol, _ = await _register(client, "+992904444444")
    carol_db = await _client_by_phone(db_session, "+992904444444")
    await accrue(db_session, phone=carol_db.phone, purchase_amount=Decimal("200"), fuel_liters=None, cashier_id=None,
                 check_id="CHK-C", location=Location.fuel)
    await db_session.commit()
    assert (await client.post("/api/mobile/referral/apply", json={"code": code}, headers=carol)).status_code == 409

    await _login_admin(client)
    stats = (await client.get("/api/admin/loyalty")).json()["stats"]
    assert stats["referral_invited"] == 1 and stats["referral_rewarded"] == 1 and stats["referral_bonus_total"] == "80.00"


async def test_birthday_bonus_once_a_year_and_not_for_fresh_dates(client: AsyncClient, db_session: AsyncSession):
    today = local_today()
    old_change = local_now() - timedelta(days=60)
    db_session.add_all([
        Client(phone=normalize_phone("+992905555555"), birth_date=today.replace(year=1990), birth_date_changed_at=old_change),
        Client(phone=normalize_phone("+992906666666"), birth_date=today.replace(year=1991), birth_date_changed_at=local_now()),
        Client(phone=normalize_phone("+992907777777"), birth_date=(today + timedelta(days=1)).replace(year=1992)),
    ])
    await db_session.commit()

    # Выключено — ничего не начисляем
    assert await award_birthday_bonuses(db_session) == 0

    await _login_admin(client)
    assert (await client.put("/api/admin/loyalty/birthday", json={"enabled": True, "bonus": "0"})).status_code == 400
    assert (await client.put("/api/admin/loyalty/birthday", json={"enabled": True, "bonus": "100"})).json()["bonus"] == "100.00"

    assert await award_birthday_bonuses(db_session) == 1
    assert await award_birthday_bonuses(db_session) == 0  # повторный запуск в тот же день
    lucky = await _client_by_phone(db_session, "+992905555555")
    assert await _promo_sum(db_session, lucky.id) == Decimal("100")
    assert lucky.birthday_bonus_year == today.year
    fresh = await _client_by_phone(db_session, "+992906666666")
    assert await _promo_sum(db_session, fresh.id) == 0


async def test_birth_date_change_is_tracked(client: AsyncClient, db_session: AsyncSession):
    alice, _ = await _register(client, "+992901111111")
    resp = await client.patch("/api/mobile/profile", json={"birth_date": "1995-05-20"}, headers=alice)
    assert resp.status_code == 200
    alice_db = await _client_by_phone(db_session, "+992901111111")
    assert alice_db.birth_date == date(1995, 5, 20) and alice_db.birth_date_changed_at is not None


def test_leap_day_birthday_on_feb_28():
    leap = Client(phone="+992900000001", birth_date=date(2000, 2, 29))
    assert birthday_eligible(leap, date(2027, 2, 28)) is True
    assert birthday_eligible(leap, date(2028, 2, 29)) is True
    assert birthday_eligible(leap, date(2028, 2, 28)) is False


async def test_admin_loyalty_page(client: AsyncClient):
    assert (await client.get("/admin/loyalty", follow_redirects=False)).status_code in (302, 303, 307)
    await _login_admin(client)
    page = await client.get("/admin/loyalty")
    assert page.status_code == 200 and 'id="refCard"' in page.text and 'href="/admin/loyalty"' in page.text
