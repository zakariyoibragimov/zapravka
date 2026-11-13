from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.admin import router as admin_router
from app.api.admin_session import router as admin_session_router
from app.api.cash import router as cash_router
from app.api.fuel_prices import router as fuel_prices_router
from app.api.mobile import router as mobile_router
from app.api.reports import router as reports_router
from app.config import settings
from app.db.session import AsyncSessionLocal
from app.services.bonus_expiry import expire_bonuses
from app.services.maintenance import run_maintenance
from app.services.loyalty import award_birthday_bonuses
from app.services.fx_rates import FX_REFRESH_INTERVAL, refresh_fx_rates
from app.api.public import router as public_router
from app.api.venue import router as venue_router
from app.views.frontend import router as frontend_router
from app.api.cashiers import router as cashiers_router

logger = logging.getLogger(__name__)
_bonus_expiry_worker_task: asyncio.Task | None = None
_fx_rates_worker_task: asyncio.Task | None = None
_maintenance_worker_task: asyncio.Task | None = None


async def _bonus_expiry_worker() -> None:
    """Fallback scheduler for bonus expiry when Celery beat is not running."""
    while True:
        try:
            async with AsyncSessionLocal() as session:
                expired_clients = await expire_bonuses(session, commit=True)
                if expired_clients:
                    logger.info("Auto expiry worker processed %d client(s)", expired_clients)
            # Бонус в день рождения: проверка раз в час, повторно в тот же день не начисляет
            async with AsyncSessionLocal() as session:
                await award_birthday_bonuses(session)
        except Exception:
            logger.exception("Auto expiry worker failed")
        await asyncio.sleep(60 * 60)


async def _fx_rates_worker() -> None:
    """Обновляет курсы сомони/рубля/доллара для сайта (при старте и затем периодически)."""
    while True:
        try:
            async with AsyncSessionLocal() as session:
                await refresh_fx_rates(session)
        except Exception:
            logger.exception("FX rates worker failed")
        await asyncio.sleep(FX_REFRESH_INTERVAL.total_seconds())


async def _maintenance_worker() -> None:
    """Раз в сутки убирает мусор (см. app/services/maintenance.py). Первый проход — через минуту после старта."""
    await asyncio.sleep(60)
    while True:
        try:
            async with AsyncSessionLocal() as session:
                await run_maintenance(session)
        except Exception:
            logger.exception("Maintenance worker failed")
        await asyncio.sleep(24 * 60 * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _bonus_expiry_worker_task, _fx_rates_worker_task, _maintenance_worker_task
    if settings.APP_ENV.lower() != "test":
        _bonus_expiry_worker_task = asyncio.create_task(_bonus_expiry_worker())
        _fx_rates_worker_task = asyncio.create_task(_fx_rates_worker())
        _maintenance_worker_task = asyncio.create_task(_maintenance_worker())
    try:
        yield
    finally:
        for task in (_bonus_expiry_worker_task, _fx_rates_worker_task, _maintenance_worker_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        _bonus_expiry_worker_task = None
        _fx_rates_worker_task = None
        _maintenance_worker_task = None


app = FastAPI(
    title="АЗС Бонус",
    version="1.0.0",
    description="Бонусная система для сети АЗС и магазинов",
    lifespan=lifespan,
)

class _ImmutableStaticFiles(StaticFiles):
    """Фото магазина называются уникально (с random-суффиксом) и не перезаписываются — кешировать можно долго."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app.mount("/static", StaticFiles(directory="app/static"), name="static")
Path(settings.UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
# Раньше /uploads/shop, чем общий /uploads, иначе общий маршрут перехватит запрос
app.mount("/uploads/shop", _ImmutableStaticFiles(directory=Path(settings.UPLOAD_DIR) / "shop", check_dir=False), name="uploads_shop")
app.mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")

# API
app.include_router(cash_router)
app.include_router(cashiers_router)
app.include_router(fuel_prices_router)
app.include_router(mobile_router)
app.include_router(admin_session_router)
app.include_router(admin_router)
app.include_router(reports_router)
app.include_router(public_router)
app.include_router(venue_router)

# Frontend
app.include_router(frontend_router)

