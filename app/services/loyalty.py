"""Бонусные акции, которые включает администратор: «Приведи друга» и бонус в день рождения.

«Приведи друга»: у каждого клиента есть личный код. Новый клиент вводит код друга при регистрации
(или в первые дни в профиле). Когда новый клиент делает первую покупку с бонусами (не меньше
минимальной суммы), бонусы получают оба: пригласивший и приглашённый. Один раз на каждого нового клиента.

День рождения: раз в год в день рождения клиенту начисляются бонусы. Чтобы не было злоупотреблений,
дата рождения должна быть указана в профиле не позже чем за BIRTHDAY_MIN_DAYS дней до праздника.
Бонусы по акциям — обычные начисления: с балансом, сроком сгорания и строкой в истории клиента.
"""
from __future__ import annotations

import logging
import secrets
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Client, Location, Transaction, TransactionType
from app.services.action_logs import log_action
from app.services.app_settings import get_settings, set_setting
from app.services.bonus_expiry import add_bonus_expiry
from app.utils.datetime import local_now, local_today, to_local_datetime

logger = logging.getLogger(__name__)

REFERRAL_KEYS = {
    "enabled": "referral_enabled",
    "referrer_bonus": "referral_referrer_bonus",
    "friend_bonus": "referral_friend_bonus",
    "min_purchase": "referral_min_purchase",
}
BIRTHDAY_KEYS = {
    "enabled": "birthday_enabled",
    "bonus": "birthday_bonus",
}
MAX_BONUS = Decimal("100000")
# Ввести код друга можно при регистрации или в первые дни, пока не было покупок
REFERRAL_APPLY_DAYS = 7
BIRTHDAY_MIN_DAYS = 30
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих символов 0/O, 1/I
CODE_LENGTH = 6


class LoyaltyError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _decimal(raw: Optional[str]) -> Decimal:
    try:
        return Decimal(raw or "0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


# --------------------------------------------------------------------------- #
#  Настройки
# --------------------------------------------------------------------------- #

async def get_loyalty_config(session: AsyncSession) -> dict[str, Any]:
    stored = await get_settings(session, [*REFERRAL_KEYS.values(), *BIRTHDAY_KEYS.values()])
    return {
        "referral": {
            "enabled": stored.get(REFERRAL_KEYS["enabled"]) == "1",
            "referrer_bonus": _money(_decimal(stored.get(REFERRAL_KEYS["referrer_bonus"]))),
            "friend_bonus": _money(_decimal(stored.get(REFERRAL_KEYS["friend_bonus"]))),
            "min_purchase": _money(_decimal(stored.get(REFERRAL_KEYS["min_purchase"]))),
        },
        "birthday": {
            "enabled": stored.get(BIRTHDAY_KEYS["enabled"]) == "1",
            "bonus": _money(_decimal(stored.get(BIRTHDAY_KEYS["bonus"]))),
            "min_days": BIRTHDAY_MIN_DAYS,
        },
    }


def _check_amount(value: Decimal, label: str) -> None:
    if value < 0 or value > MAX_BONUS:
        raise LoyaltyError(f"{label}: от 0 до {MAX_BONUS:.0f}")


async def set_referral_config(
    session: AsyncSession, *, enabled: bool, referrer_bonus: Decimal, friend_bonus: Decimal, min_purchase: Decimal
) -> dict[str, Any]:
    _check_amount(referrer_bonus, "Бонус пригласившему")
    _check_amount(friend_bonus, "Бонус другу")
    if min_purchase < 0:
        raise LoyaltyError("Минимальная сумма покупки не может быть отрицательной")
    if enabled and referrer_bonus == 0 and friend_bonus == 0:
        raise LoyaltyError("Укажите бонус хотя бы для одного: пригласившего или друга")
    await set_setting(session, REFERRAL_KEYS["enabled"], "1" if enabled else "0")
    await set_setting(session, REFERRAL_KEYS["referrer_bonus"], _money(referrer_bonus))
    await set_setting(session, REFERRAL_KEYS["friend_bonus"], _money(friend_bonus))
    await set_setting(session, REFERRAL_KEYS["min_purchase"], _money(min_purchase))
    await session.commit()
    return (await get_loyalty_config(session))["referral"]


async def set_birthday_config(session: AsyncSession, *, enabled: bool, bonus: Decimal) -> dict[str, Any]:
    _check_amount(bonus, "Бонус на день рождения")
    if enabled and bonus == 0:
        raise LoyaltyError("Укажите размер бонуса больше нуля")
    await set_setting(session, BIRTHDAY_KEYS["enabled"], "1" if enabled else "0")
    await set_setting(session, BIRTHDAY_KEYS["bonus"], _money(bonus))
    await session.commit()
    return (await get_loyalty_config(session))["birthday"]


def public_loyalty(config: dict[str, Any]) -> dict[str, Any]:
    """Для приложения: условия только включённых акций."""
    referral = config["referral"]
    birthday = config["birthday"]
    return {
        "referral": {k: referral[k] for k in ("referrer_bonus", "friend_bonus", "min_purchase")} if referral["enabled"] else None,
        "birthday": {"bonus": birthday["bonus"], "min_days": birthday["min_days"]} if birthday["enabled"] else None,
    }


# --------------------------------------------------------------------------- #
#  Начисление бонусов по акции
# --------------------------------------------------------------------------- #

async def _grant(session: AsyncSession, client: Client, amount: Decimal, check_id: str) -> bool:
    """Начисление по акции. Идемпотентно по check_id — повторный вызов ничего не начислит."""
    if amount <= 0:
        return False
    exists = (await session.execute(select(Transaction.id).where(Transaction.check_id == check_id))).scalar_one_or_none()
    if exists is not None:
        return False
    session.add(Transaction(
        client_id=client.id,
        ts=local_now(),
        type=TransactionType.accrual,
        amount_bonus=amount,
        purchase_amount=None,
        location=Location.promo,
        check_id=check_id,
    ))
    client.bonus_balance = (client.bonus_balance or Decimal("0")) + amount
    await add_bonus_expiry(session, client, amount)
    return True


# --------------------------------------------------------------------------- #
#  «Приведи друга»
# --------------------------------------------------------------------------- #

def _new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


async def ensure_referral_code(session: AsyncSession, client: Client) -> str:
    """Личный код клиента выдаётся при первом обращении."""
    if client.referral_code:
        return client.referral_code
    for _ in range(20):
        code = _new_code()
        taken = (await session.execute(select(Client.id).where(Client.referral_code == code))).scalar_one_or_none()
        if taken is None:
            client.referral_code = code
            await session.flush()
            return code
    raise LoyaltyError("Не удалось создать код приглашения, попробуйте ещё раз", 500)


def normalize_code(raw: Optional[str]) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())[:12]


async def _has_purchases(session: AsyncSession, client_id: int) -> bool:
    count = (
        await session.execute(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.client_id == client_id, Transaction.location != Location.promo)
        )
    ).scalar_one()
    return count > 0


async def apply_referral_code(session: AsyncSession, client: Client, raw_code: Optional[str]) -> Client:
    """Новый клиент указывает код друга. Возвращает пригласившего."""
    config = (await get_loyalty_config(session))["referral"]
    if not config["enabled"]:
        raise LoyaltyError("Акция «Приведи друга» сейчас не действует", 403)
    code = normalize_code(raw_code)
    if not code:
        raise LoyaltyError("Введите код друга")
    if client.referred_by_id is not None:
        raise LoyaltyError("Код друга уже указан", 409)
    if client.reg_date is not None and to_local_datetime(client.reg_date) < local_now() - timedelta(days=REFERRAL_APPLY_DAYS):
        raise LoyaltyError(f"Код друга можно указать только в первые {REFERRAL_APPLY_DAYS} дней после регистрации", 409)
    if await _has_purchases(session, client.id):
        raise LoyaltyError("Код друга можно указать только до первой покупки", 409)
    referrer = (await session.execute(select(Client).where(Client.referral_code == code))).scalar_one_or_none()
    if referrer is None or referrer.phone.startswith("deleted-"):
        raise LoyaltyError("Код не найден — проверьте, правильно ли он введён", 404)
    if referrer.id == client.id:
        raise LoyaltyError("Нельзя указать свой собственный код")
    client.referred_by_id = referrer.id
    await log_action(
        session, actor_type="client", actor_id=client.id, actor_name=f"client:{client.id}",
        action="referral_code_applied", entity_type="client", entity_id=client.id, details={"referrer_id": referrer.id},
    )
    await session.commit()
    return referrer


async def maybe_reward_referral(session: AsyncSession, client: Client, purchase_amount: Optional[Decimal]) -> None:
    """Вызывается после начисления за покупку. Первая подходящая покупка нового клиента — бонусы обоим.
    Транзакцию не коммитит: работает внутри транзакции покупки."""
    if client.referred_by_id is None or client.referral_rewarded_at is not None:
        return
    config = (await get_loyalty_config(session))["referral"]
    if not config["enabled"]:
        return
    if (purchase_amount or Decimal("0")) < _decimal(config["min_purchase"]):
        return
    referrer = await session.get(Client, client.referred_by_id)
    friend_bonus = _decimal(config["friend_bonus"])
    referrer_bonus = _decimal(config["referrer_bonus"])
    await _grant(session, client, friend_bonus, f"ref-{client.id}-friend")
    if referrer is not None and not referrer.phone.startswith("deleted-"):
        await _grant(session, referrer, referrer_bonus, f"ref-{client.id}-referrer")
    client.referral_rewarded_at = local_now()
    await log_action(
        session, actor_type="system", actor_name="referral", action="referral_rewarded",
        entity_type="client", entity_id=client.id,
        details={"referrer_id": client.referred_by_id, "friend_bonus": _money(friend_bonus), "referrer_bonus": _money(referrer_bonus)},
    )


async def referral_summary(session: AsyncSession, client: Client) -> dict[str, Any]:
    """Для приложения: код клиента, сколько друзей пришло и сколько бонусов он получил."""
    code = await ensure_referral_code(session, client)
    invited = (await session.execute(select(func.count()).select_from(Client).where(Client.referred_by_id == client.id))).scalar_one()
    rewarded = (
        await session.execute(
            select(func.count()).select_from(Client)
            .where(Client.referred_by_id == client.id, Client.referral_rewarded_at.is_not(None))
        )
    ).scalar_one()
    earned = (
        await session.execute(
            select(func.coalesce(func.sum(Transaction.amount_bonus), 0))
            .where(Transaction.client_id == client.id, Transaction.check_id.like("ref-%-referrer"))
        )
    ).scalar_one()
    can_apply = (
        client.referred_by_id is None
        and (client.reg_date is None or to_local_datetime(client.reg_date) >= local_now() - timedelta(days=REFERRAL_APPLY_DAYS))
        and not await _has_purchases(session, client.id)
    )
    return {
        "code": code,
        "invited": invited,
        "rewarded": rewarded,
        "earned": _money(Decimal(earned)),
        "referred": client.referred_by_id is not None,
        "can_apply": can_apply,
    }


# --------------------------------------------------------------------------- #
#  День рождения
# --------------------------------------------------------------------------- #

def _birthday_in(year: int, birth: date) -> date:
    """День рождения в нужном году; 29 февраля в невисокосный год — 28 февраля."""
    try:
        return birth.replace(year=year)
    except ValueError:
        return date(year, 2, 28)


def birthday_eligible(client: Client, today: date) -> bool:
    if client.birth_date is None or client.phone.startswith("deleted-"):
        return False
    if client.birthday_bonus_year == today.year:
        return False
    if _birthday_in(today.year, client.birth_date) != today:
        return False
    # Дату рождения нельзя «подвинуть» на сегодня ради бонуса
    if client.birth_date_changed_at is not None:
        changed = to_local_datetime(client.birth_date_changed_at).date()
        if (today - changed).days < BIRTHDAY_MIN_DAYS:
            return False
    return True


async def award_birthday_bonuses(session: AsyncSession, today: Optional[date] = None) -> int:
    """Начисляет бонусы именинникам сегодняшнего дня. Повторный запуск в тот же день ничего не начисляет."""
    config = (await get_loyalty_config(session))["birthday"]
    if not config["enabled"]:
        return 0
    amount = _decimal(config["bonus"])
    if amount <= 0:
        return 0
    today = today or local_today()
    candidates = (
        await session.execute(
            select(Client).where(Client.birth_date.is_not(None)).where(
                (Client.birthday_bonus_year.is_(None)) | (Client.birthday_bonus_year != today.year)
            )
        )
    ).scalars().all()
    awarded = 0
    for client in candidates:
        if not birthday_eligible(client, today):
            continue
        if await _grant(session, client, amount, f"bday-{client.id}-{today.year}"):
            awarded += 1
        client.birthday_bonus_year = today.year
    if awarded:
        await log_action(
            session, actor_type="system", actor_name="birthday", action="birthday_bonus_awarded",
            entity_type="setting", details={"clients": awarded, "bonus": _money(amount)},
        )
        logger.info("Birthday bonuses awarded to %d client(s)", awarded)
    await session.commit()
    return awarded


async def loyalty_stats(session: AsyncSession) -> dict[str, Any]:
    """Для админки: сколько клиентов пришло по приглашениям и сколько бонусов выдано по акциям."""
    today = local_today()

    async def bonus_sum(pattern: str) -> str:
        total = (
            await session.execute(
                select(func.coalesce(func.sum(Transaction.amount_bonus), 0)).where(Transaction.check_id.like(pattern))
            )
        ).scalar_one()
        return _money(Decimal(total))

    return {
        "referral_invited": (await session.execute(select(func.count()).select_from(Client).where(Client.referred_by_id.is_not(None)))).scalar_one(),
        "referral_rewarded": (await session.execute(select(func.count()).select_from(Client).where(Client.referral_rewarded_at.is_not(None)))).scalar_one(),
        "referral_bonus_total": await bonus_sum("ref-%"),
        "birthday_this_year": (await session.execute(select(func.count()).select_from(Client).where(Client.birthday_bonus_year == today.year))).scalar_one(),
        "birthday_bonus_total": await bonus_sum("bday-%"),
    }
