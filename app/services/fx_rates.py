"""Курсы валют сомони / рубль / доллар.

Источник — открытый API ExchangeRate-API (https://www.exchangerate-api.com, обновляется раз в сутки).
Последние полученные курсы хранятся в app_settings, поэтому при недоступности источника
сайт продолжает показывать последние известные значения.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.app_settings import get_setting, set_setting

logger = logging.getLogger(__name__)

FX_SOURCE_URL = "https://open.er-api.com/v6/latest/USD"
FX_SOURCE_NAME = "ExchangeRate-API"
FX_SOURCE_LINK = "https://www.exchangerate-api.com"
FX_CURRENCIES = ("TJS", "RUB", "USD")
FX_SETTING_KEY = "fx_rates"
FX_REFRESH_INTERVAL = timedelta(hours=3)
# После ошибки источника не повторяем запрос с каждым опросом лендинга
FX_FAILURE_BACKOFF = timedelta(minutes=10)

_refresh_lock = asyncio.Lock()
_last_failure_at: Optional[datetime] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def get_cached_fx_rates(session: AsyncSession) -> Optional[dict[str, Any]]:
    """{"rates": {"USD": 1, "TJS": …, "RUB": …}, "updated_at": iso} — курсы за 1 USD."""
    raw = await get_setting(session, FX_SETTING_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    rates = data.get("rates") or {}
    if not all(isinstance(rates.get(code), (int, float)) and rates[code] > 0 for code in FX_CURRENCIES):
        return None
    return data


def _is_stale(data: Optional[dict[str, Any]]) -> bool:
    if not data:
        return True
    try:
        fetched = datetime.fromisoformat(data["fetched_at"])
    except (KeyError, ValueError):
        return True
    return _now() - fetched > FX_REFRESH_INTERVAL


async def _fetch_from_source() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(FX_SOURCE_URL)
        response.raise_for_status()
        payload = response.json()
    if payload.get("result") != "success":
        raise ValueError("FX source returned an error")
    source_rates = payload.get("rates") or {}
    rates = {code: float(source_rates[code]) for code in FX_CURRENCIES}
    if any(value <= 0 for value in rates.values()):
        raise ValueError("FX source returned non-positive rate")
    updated_unix = payload.get("time_last_update_unix")
    updated_at = (
        datetime.fromtimestamp(updated_unix, tz=timezone.utc).isoformat()
        if isinstance(updated_unix, (int, float))
        else _now().isoformat()
    )
    return {"rates": rates, "updated_at": updated_at, "fetched_at": _now().isoformat()}


async def refresh_fx_rates(session: AsyncSession, *, force: bool = False) -> Optional[dict[str, Any]]:
    """Обновляет курсы, если они устарели. При ошибке источника возвращает последние сохранённые."""
    global _last_failure_at
    cached = await get_cached_fx_rates(session)
    if not force:
        if not _is_stale(cached):
            return cached
        # Публичный адрес опрашивается часто: не ждём чужой запрос к источнику
        # и не долбим недоступный источник — отдаём последние известные курсы.
        if cached is not None and _refresh_lock.locked():
            return cached
        if _last_failure_at is not None and _now() - _last_failure_at < FX_FAILURE_BACKOFF:
            return cached
    async with _refresh_lock:
        cached = await get_cached_fx_rates(session)
        if not force and not _is_stale(cached):
            return cached
        try:
            fresh = await _fetch_from_source()
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("FX rates refresh failed: %s", exc)
            _last_failure_at = _now()
            return cached
        _last_failure_at = None
        await set_setting(session, FX_SETTING_KEY, json.dumps(fresh))
        await session.commit()
        return fresh


def fx_payload(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Для API/шаблона: курсы и источник (без служебного fetched_at)."""
    if not data:
        return None
    return {
        "rates": data["rates"],
        "updated_at": data.get("updated_at"),
        "source": FX_SOURCE_NAME,
        "source_url": FX_SOURCE_LINK,
    }
