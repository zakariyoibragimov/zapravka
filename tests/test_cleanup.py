from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import ActionLog, Client, Location, Transaction, TransactionType, WashBooking
from app.services import maintenance, sms
from app.services.app_settings import set_setting
from app.services.auth import create_access_token
from app.services.showcase import CREDITS_FILE
from app.services.transactions import normalize_phone
from app.utils.datetime import local_now


@pytest.fixture(autouse=True)
def isolated_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    return tmp_path


async def _client(session: AsyncSession) -> tuple[Client, dict[str, str]]:
    phone = normalize_phone("+992901234567")
    client = Client(phone=phone, first_name="Рустам", bonus_balance=Decimal("40"))
    session.add(client)
    await session.commit()
    return client, {"Authorization": f"Bearer {create_access_token(phone)}"}


def _booking(client: Client, status: str, hours: float, comment: str | None = None) -> WashBooking:
    moment = local_now() + timedelta(hours=hours)
    return WashBooking(
        client_id=client.id, service_name="Комплекс", price=Decimal("60"), duration_minutes=30,
        desired_at=moment, status=status, comment=comment, created_at=local_now() - timedelta(hours=1),
    )


async def test_client_clears_history_without_touching_balance(client: AsyncClient, db_session: AsyncSession):
    owner, headers = await _client(db_session)
    owner_id = owner.id
    db_session.add(Transaction(
        client_id=owner_id, type=TransactionType.accrual, amount_bonus=Decimal("40"),
        purchase_amount=Decimal("400"), location=list(Location)[0], check_id="CHK-1",
        ts=local_now() - timedelta(days=1),
    ))
    db_session.add(_booking(owner, "done", -20))
    db_session.add(_booking(owner, "confirmed", 3))
    await db_session.commit()

    before = (await client.get("/api/mobile/client-card", headers=headers)).json()
    assert len(before["history"]) == 1 and before["history_cleared_at"] is None

    resp = await client.post("/api/mobile/history/clear", headers=headers)
    assert resp.status_code == 200

    after = (await client.get("/api/mobile/client-card", headers=headers)).json()
    assert after["history"] == []
    assert after["bonus_balance"] == before["bonus_balance"]
    # Действующая запись на мойку остаётся, выполненная скрыта
    bookings = (await client.get("/api/mobile/wash-bookings?limit=50", headers=headers)).json()["bookings"]
    assert [b["status"] for b in bookings] == ["confirmed"]

    # Для кассы и учёта операции на месте
    db_session.expire_all()
    assert (await db_session.execute(select(Transaction))).scalars().all()
    assert len((await db_session.execute(select(WashBooking))).scalars().all()) == 2

    # Новые операции после очистки видны
    db_session.add(Transaction(
        client_id=owner_id, type=TransactionType.accrual, amount_bonus=Decimal("5"),
        purchase_amount=Decimal("50"), location=list(Location)[0], check_id="CHK-2",
        ts=local_now() + timedelta(minutes=1),
    ))
    await db_session.commit()
    latest = (await client.get("/api/mobile/client-card", headers=headers)).json()
    assert [h.get("check_id") for h in latest["history"]] == ["CHK-2"]


async def test_clear_history_requires_auth(client: AsyncClient):
    assert (await client.post("/api/mobile/history/clear")).status_code in (401, 403)


async def test_maintenance_removes_garbage_and_keeps_records(db_session: AsyncSession, isolated_upload_dir, monkeypatch):
    owner, _ = await _client(db_session)

    # Фото: одно используется, одно «потерянное» старое, одно «потерянное» свежее
    folder = isolated_upload_dir / "showcase"
    folder.mkdir()
    for name in ("wash-used.webp", "wash-orphan.webp", "wash-new.webp", CREDITS_FILE):
        (folder / name).write_bytes(b"x")
    old = time.time() - 3 * 24 * 60 * 60
    for name in ("wash-used.webp", "wash-orphan.webp", CREDITS_FILE):
        os.utime(folder / name, (old, old))
    await set_setting(db_session, "showcase_photo:wash", '["wash-used.webp"]')

    # Просроченный и действующий коды в памяти
    sms._memory_store["expired"] = ("1111", time.time() - 5)
    sms._memory_store["alive"] = ("2222", time.time() + 300)

    # Старая выполненная заявка с госномером, свежая и действующая
    db_session.add(_booking(owner, "done", -24 * 400, comment="01 AB 1234"))
    db_session.add(_booking(owner, "done", -24 * 10, comment="свежий"))
    db_session.add(_booking(owner, "confirmed", 5, comment="ждём"))
    # Журнал: по умолчанию хранится год
    db_session.add(ActionLog(actor_type="admin", actor_name="admin", action="old",
                             created_at=datetime.now(timezone.utc) - timedelta(days=900)))
    await db_session.commit()

    report = await maintenance.run_maintenance(db_session)

    assert report["orphan_uploads"] == 1
    assert sorted(p.name for p in folder.iterdir()) == sorted([CREDITS_FILE, "wash-new.webp", "wash-used.webp"])
    assert "expired" not in sms._memory_store and "alive" in sms._memory_store
    assert report["booking_comments"] == 1
    comments = sorted(c or "" for c in (await db_session.execute(select(WashBooking.comment))).scalars())
    assert comments == ["", "ждём", "свежий"]
    assert report["action_logs"] == 1
    sms._memory_store.pop("alive", None)
