from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AppSetting

BONUS_EXPIRY_MONTHS_KEY = "bonus_expiry_months"
CURRENCY_KEY = "currency"
CALCULATOR_ENABLED_KEY = "landing_calculator_enabled"
SUPPORTED_CURRENCIES = ("TJS", "RUB", "USD")


# Таблица проверяется один раз на движок БД, а не перед каждым чтением настройки
_settings_table_ready: set[int] = set()


async def ensure_app_settings_table(session: AsyncSession) -> None:
    engine_key = id(session.bind)
    if engine_key in _settings_table_ready:
        return
    conn = await session.connection()
    await conn.run_sync(lambda sync_conn: AppSetting.__table__.create(sync_conn, checkfirst=True))
    _settings_table_ready.add(engine_key)


async def get_settings(session: AsyncSession, keys: list[str]) -> dict[str, str]:
    """Несколько настроек одним запросом: {key: value} только для существующих."""
    await ensure_app_settings_table(session)
    result = await session.execute(select(AppSetting.key, AppSetting.value).where(AppSetting.key.in_(keys)))
    return {key: value for key, value in result.all()}


async def get_setting(session: AsyncSession, key: str) -> str | None:
    await ensure_app_settings_table(session)
    result = await session.execute(select(AppSetting).where(AppSetting.key == key))
    item = result.scalar_one_or_none()
    return item.value if item else None


async def get_setting_entry(session: AsyncSession, key: str) -> AppSetting | None:
    await ensure_app_settings_table(session)
    result = await session.execute(select(AppSetting).where(AppSetting.key == key))
    return result.scalar_one_or_none()


async def set_setting(session: AsyncSession, key: str, value: str) -> AppSetting:
    await ensure_app_settings_table(session)
    result = await session.execute(select(AppSetting).where(AppSetting.key == key))
    item = result.scalar_one_or_none()
    if item is None:
        item = AppSetting(key=key, value=value)
        session.add(item)
        await session.flush()
        return item
    item.value = value
    await session.flush()
    return item


async def get_bonus_expiry_months(session: AsyncSession) -> int:
    raw = await get_setting(session, BONUS_EXPIRY_MONTHS_KEY)
    if raw is None:
        return max(1, int(settings.BONUS_EXPIRY_MONTHS or 12))
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return max(1, int(settings.BONUS_EXPIRY_MONTHS or 12))


async def get_calculator_enabled(session: AsyncSession) -> bool:
    # Пока админ не переключал, калькулятор показан
    return (await get_setting(session, CALCULATOR_ENABLED_KEY)) != "0"


async def set_calculator_enabled(session: AsyncSession, enabled: bool) -> bool:
    await set_setting(session, CALCULATOR_ENABLED_KEY, "1" if enabled else "0")
    return enabled


def normalize_currency(value: str | None) -> str | None:
    code = (value or "").strip().upper()
    return code if code in SUPPORTED_CURRENCIES else None


async def get_app_currency(session: AsyncSession) -> str:
    return (
        normalize_currency(await get_setting(session, CURRENCY_KEY))
        or normalize_currency(settings.DEFAULT_CURRENCY)
        or SUPPORTED_CURRENCIES[0]
    )
