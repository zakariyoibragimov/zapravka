"""Ежедневная уборка: то, что копится и больше не нужно.

- фото витрины и товаров магазина, на которые больше ничего не ссылается (например, после сбоя при загрузке);
- скриншоты чеков переводов старше полугода;
- просроченные коды подтверждения в памяти (когда Redis недоступен);
- комментарии к старым завершённым заявкам на мойку (машина, госномер) — лишние личные данные;
- журнал действий старше срока, который выбрал администратор (по умолчанию — 1 год).

Администратор видит занятое место и может запустить уборку вручную: Админка → «Хранилище».

Операции с бонусами, чеки и заявки не удаляются: они нужны для учёта и отчётов.
"""
from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import ActionLog, ShopOrder, ShopProduct, ShopProductPhoto, WashBooking
from app.services import sms
from app.services.app_settings import get_setting, set_setting
from app.services.shop import shop_dir, with_thumbs
from app.services.showcase import CREDITS_FILE, get_showcase_photos, showcase_dir

from app.services.shop_orders import purge_old_receipts

logger = logging.getLogger(__name__)

# Файл без ссылки моложе суток не трогаем: его могли загрузить прямо сейчас
ORPHAN_MIN_AGE_SECONDS = 24 * 60 * 60
FINISHED_BOOKING_STATUSES = ("done", "rejected", "cancelled")
ACTION_LOG_DAYS_KEY = "action_log_retention_days"
DEFAULT_ACTION_LOG_DAYS = 365
ACTION_LOG_DAYS_CHOICES = (90, 180, 365, 730, 0)  # 0 — хранить всегда
LAST_RUN_KEY = "maintenance_last_run"
LAST_REPORT_KEY = "maintenance_last_report"
# Предупреждение администратору: на диске осталось меньше 10% или меньше 2 ГБ
LOW_DISK_PERCENT = 10
LOW_DISK_BYTES = 2 * 1024 ** 3


def _remove_unused_files(folder: Path, used: set[str], keep: tuple[str, ...] = ()) -> int:
    if not folder.exists():
        return 0
    removed = 0
    now = time.time()
    for path in folder.iterdir():
        if not path.is_file() or path.name in keep or path.name in used:
            continue
        if now - path.stat().st_mtime < ORPHAN_MIN_AGE_SECONDS:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed


async def remove_orphan_uploads(session: AsyncSession) -> int:
    photos = await get_showcase_photos(session)
    used = {item["id"] for items in photos.values() for item in items}
    removed = _remove_unused_files(showcase_dir(), used, keep=(CREDITS_FILE,))
    product_photos = set((await session.execute(select(ShopProduct.photo).where(ShopProduct.photo.is_not(None)))).scalars())
    product_photos |= set((await session.execute(select(ShopProductPhoto.filename))).scalars())
    removed += _remove_unused_files(shop_dir(), with_thumbs(product_photos))
    return removed


def sweep_memory_codes() -> int:
    """Без Redis коды хранятся в памяти процесса; просроченные удаляем, чтобы память не росла."""
    now = time.time()
    expired = [key for key, (_, expires_at) in list(sms._memory_store.items()) if expires_at <= now]
    for key in expired:
        sms._memory_store.pop(key, None)
    return len(expired)


async def scrub_old_booking_comments(session: AsyncSession) -> int:
    days = settings.WASH_COMMENT_RETENTION_DAYS
    if days <= 0:
        return 0
    edge = datetime.now(timezone.utc) - timedelta(days=days)
    result = await session.execute(
        update(WashBooking)
        .where(WashBooking.status.in_(FINISHED_BOOKING_STATUSES))
        .where(WashBooking.desired_at < edge)
        .where(WashBooking.comment.is_not(None))
        .values(comment=None)
    )
    return result.rowcount or 0


async def get_action_log_days(session: AsyncSession) -> int:
    """Срок хранения журнала: выбор администратора, иначе ACTION_LOG_RETENTION_DAYS из .env, иначе 1 год."""
    raw = await get_setting(session, ACTION_LOG_DAYS_KEY)
    if raw is not None and raw.strip().lstrip("-").isdigit():
        return max(0, int(raw))
    return settings.ACTION_LOG_RETENTION_DAYS or DEFAULT_ACTION_LOG_DAYS


async def set_action_log_days(session: AsyncSession, days: int) -> int:
    if days not in ACTION_LOG_DAYS_CHOICES:
        raise ValueError("Недопустимый срок хранения")
    await set_setting(session, ACTION_LOG_DAYS_KEY, str(days))
    await session.commit()
    return days


async def prune_action_logs(session: AsyncSession) -> int:
    days = await get_action_log_days(session)
    if days <= 0:
        return 0
    edge = datetime.now(timezone.utc) - timedelta(days=days)
    result = await session.execute(delete(ActionLog).where(ActionLog.created_at < edge))
    return result.rowcount or 0


async def run_maintenance(session: AsyncSession) -> dict[str, Any]:
    report = {
        "orphan_uploads": await remove_orphan_uploads(session),
        "expired_codes": sweep_memory_codes(),
        "booking_comments": await scrub_old_booking_comments(session),
        "action_logs": await prune_action_logs(session),
        "order_receipts": await purge_old_receipts(session),
    }
    await set_setting(session, LAST_RUN_KEY, datetime.now(timezone.utc).isoformat())
    await set_setting(session, LAST_REPORT_KEY, ",".join(f"{k}={v}" for k, v in report.items()))
    await session.commit()
    if any(report.values()):
        logger.info("Maintenance cleanup: %s", report)
    disk = disk_usage()
    if disk and disk["low"]:
        logger.warning("Low disk space: %s%% free (%s bytes)", disk["free_percent"], disk["free"])
    return report


# ---- Сколько места занято ---------------------------------------------------- #

def _folder_size(folder: Path) -> tuple[int, int]:
    if not folder.exists():
        return 0, 0
    total = count = 0
    for path in folder.rglob("*"):
        if path.is_file():
            total += path.stat().st_size
            count += 1
    return total, count


def disk_usage() -> dict[str, Any] | None:
    try:
        usage = shutil.disk_usage(Path(settings.UPLOAD_DIR).resolve())
    except OSError:
        return None
    free_percent = round(usage.free * 100 / usage.total, 1) if usage.total else 0
    return {
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "free_percent": free_percent,
        "low": free_percent < LOW_DISK_PERCENT or usage.free < LOW_DISK_BYTES,
    }


async def _database_size(session: AsyncSession) -> int | None:
    if session.bind is None or session.bind.dialect.name != "postgresql":
        return None
    return int((await session.execute(text("SELECT pg_database_size(current_database())"))).scalar_one())


async def storage_report(session: AsyncSession) -> dict[str, Any]:
    """Для страницы «Хранилище» в админке."""
    showcase_bytes, showcase_files = _folder_size(showcase_dir())
    shop_bytes, shop_files = _folder_size(shop_dir())
    receipts = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(func.length(ShopOrder.receipt_image)), 0)).where(ShopOrder.has_receipt.is_(True))
        )
    ).one()
    action_logs = (await session.execute(select(func.count()).select_from(ActionLog))).scalar_one()
    return {
        "disk": disk_usage(),
        "database_bytes": await _database_size(session),
        "photos": {
            "showcase": {"bytes": showcase_bytes, "files": showcase_files},
            "shop": {"bytes": shop_bytes, "files": shop_files},
        },
        "receipts": {"count": int(receipts[0]), "bytes": int(receipts[1] or 0)},
        "action_logs": int(action_logs),
        "action_log_days": await get_action_log_days(session),
        "action_log_choices": list(ACTION_LOG_DAYS_CHOICES),
        "last_run": await get_setting(session, LAST_RUN_KEY),
        "last_report": dict(
            item.split("=", 1) for item in (await get_setting(session, LAST_REPORT_KEY) or "").split(",") if "=" in item
        ),
    }
