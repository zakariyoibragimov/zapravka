"""Бонусы за мойку. Настраивает администратор: включено ли, процент от цены или фиксированная сумма.

Начисляются, когда кассир отмечает заявку «Выполнено». Срок сгорания — общий для всех бонусов.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.app_settings import get_settings, set_setting

WASH_BONUS_ENABLED_KEY = "wash_bonus_enabled"
WASH_BONUS_MODE_KEY = "wash_bonus_mode"
WASH_BONUS_VALUE_KEY = "wash_bonus_value"
WASH_BONUS_MODES = ("percent", "fixed")
MAX_PERCENT = Decimal("100")
MAX_FIXED = Decimal("100000")


class WashBonusError(ValueError):
    pass


def _decimal(raw: Optional[str]) -> Decimal:
    try:
        return Decimal(raw or "0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


async def get_wash_bonus_config(session: AsyncSession) -> dict[str, Any]:
    stored = await get_settings(session, [WASH_BONUS_ENABLED_KEY, WASH_BONUS_MODE_KEY, WASH_BONUS_VALUE_KEY])
    mode = stored.get(WASH_BONUS_MODE_KEY)
    return {
        "enabled": stored.get(WASH_BONUS_ENABLED_KEY) == "1",
        "mode": mode if mode in WASH_BONUS_MODES else "percent",
        "value": f"{_decimal(stored.get(WASH_BONUS_VALUE_KEY)):.2f}",
    }


async def set_wash_bonus_config(session: AsyncSession, enabled: bool, mode: str, value: Decimal) -> dict[str, Any]:
    if mode not in WASH_BONUS_MODES:
        raise WashBonusError("Неизвестный способ начисления")
    if value < 0:
        raise WashBonusError("Значение не может быть отрицательным")
    if mode == "percent" and value > MAX_PERCENT:
        raise WashBonusError("Процент — не больше 100")
    if mode == "fixed" and value > MAX_FIXED:
        raise WashBonusError("Слишком большая сумма бонусов")
    if enabled and value == 0:
        raise WashBonusError("Укажите, сколько начислять: значение больше нуля")
    await set_setting(session, WASH_BONUS_ENABLED_KEY, "1" if enabled else "0")
    await set_setting(session, WASH_BONUS_MODE_KEY, mode)
    await set_setting(session, WASH_BONUS_VALUE_KEY, f"{value:.2f}")
    await session.commit()
    return await get_wash_bonus_config(session)


def wash_bonus_for(config: dict[str, Any], price: Optional[Decimal]) -> Decimal:
    """Сколько бонусов положено за мойку по цене услуги."""
    if not config.get("enabled"):
        return Decimal("0.00")
    value = _decimal(config.get("value"))
    if config.get("mode") == "fixed":
        amount = value
    else:
        if not price:
            return Decimal("0.00")
        amount = Decimal(price) * value / Decimal("100")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def public_wash_bonus(config: dict[str, Any]) -> Optional[dict[str, str]]:
    """Для сайта и приложения: показываем, только если начисление включено."""
    if not config.get("enabled") or _decimal(config.get("value")) <= 0:
        return None
    return {"mode": config["mode"], "value": config["value"]}
