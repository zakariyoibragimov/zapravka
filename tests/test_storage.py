from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import ActionLog, ShopProduct
from app.services.maintenance import run_maintenance
from tests.test_shop_catalog import _login_admin


@pytest.fixture(autouse=True)
def isolated_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    return tmp_path


def _old_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 100)
    old = time.time() - 3 * 24 * 3600
    os.utime(path, (old, old))


async def test_orphan_product_photos_and_old_logs_are_removed(db_session: AsyncSession, isolated_upload_dir):
    db_session.add(ShopProduct(name="Кола", photo="used.webp"))
    db_session.add(ActionLog(actor_type="admin", actor_name="a", action="old", created_at=datetime.now(timezone.utc) - timedelta(days=400)))
    db_session.add(ActionLog(actor_type="admin", actor_name="a", action="fresh"))
    await db_session.commit()
    shop = isolated_upload_dir / "shop"
    _old_file(shop / "used.webp")
    _old_file(shop / "orphan.webp")
    (shop / "just-uploaded.webp").write_bytes(b"x")  # моложе суток — не трогаем

    report = await run_maintenance(db_session)

    assert report["orphan_uploads"] == 1
    assert sorted(p.name for p in shop.iterdir()) == ["just-uploaded.webp", "used.webp"]
    # Журнал по умолчанию хранится год
    actions = (await db_session.execute(select(ActionLog.action))).scalars().all()
    assert "old" not in actions and "fresh" in actions


async def test_admin_storage_page_and_settings(client: AsyncClient, db_session: AsyncSession):
    assert (await client.get("/api/admin/storage")).status_code in (401, 403)
    await _login_admin(client)
    data = (await client.get("/api/admin/storage")).json()
    assert data["action_log_days"] == 365 and data["disk"]["total"] > 0
    assert (await client.put("/api/admin/storage/settings", json={"action_log_days": 12})).status_code == 400
    assert (await client.put("/api/admin/storage/settings", json={"action_log_days": 0})).json()["action_log_days"] == 0

    # «Хранить всегда» — старые записи журнала не удаляются
    db_session.add(ActionLog(actor_type="admin", actor_name="a", action="ancient", created_at=datetime.now(timezone.utc) - timedelta(days=900)))
    await db_session.commit()
    cleaned = (await client.post("/api/admin/storage/cleanup")).json()
    assert cleaned["removed"]["action_logs"] == 0 and cleaned["last_run"]
    assert (await db_session.execute(select(func.count()).select_from(ActionLog).where(ActionLog.action == "ancient"))).scalar_one() == 1

    page = await client.get("/admin/storage")
    assert page.status_code == 200 and 'id="stCleanup"' in page.text and 'href="/admin/storage"' in page.text
