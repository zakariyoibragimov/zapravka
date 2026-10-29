"""Заявки на мойку из мобильного приложения.

Клиент выбирает услугу и время, кассир видит заявку у себя и подтверждает её
или отвечает «время занято». Подтверждённые заявки занимают время: на него
нельзя оставить новую заявку (с учётом числа постов мойки WASH_BAYS).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.db.models import Client, Location, Transaction, TransactionType, WashBooking, WashService
from app.services.action_logs import log_action
from app.services.bonus_expiry import add_bonus_expiry
from app.services.wash_bonus import get_wash_bonus_config, wash_bonus_for
from app.services.app_settings import get_setting, set_setting
from app.services.venue import (
    WASH_BOOKING_KEY,
    WASH_HOURS_KEY,
    _money,
    get_booking_enabled,
    is_open_now,
    wash_service_price,
)
from app.utils.datetime import app_timezone, local_now, local_today, to_local_datetime

ACTIVE_STATUSES = ("pending", "confirmed")
DEFAULT_DURATION_MINUTES = 30
MIN_LEAD = timedelta(minutes=10)      # не раньше чем через 10 минут — кассир должен успеть ответить
MAX_AHEAD = timedelta(days=14)
# Ожидающая заявка, время которой прошло, больше не показывается кассиру как новая
PENDING_GRACE = timedelta(minutes=30)
DISABLED_NOTE = "Запись на мойку временно отключена"
DISABLED_MESSAGE = "Запись на мойку через приложение сейчас отключена"


class BookingError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _local(value: datetime) -> datetime:
    # SQLite в тестах возвращает время без пояса — это время АЗС
    return to_local_datetime(value)


def _end(booking: WashBooking) -> datetime:
    return _local(booking.desired_at) + timedelta(minutes=booking.duration_minutes)


WASH_BAYS_KEY = "wash_bays"
MAX_BAYS = 10
SLOT_STEP = timedelta(minutes=15)
FREE_SLOTS_COUNT = 3


def _default_bays() -> int:
    return min(MAX_BAYS, max(1, int(settings.WASH_BAYS or 1)))


async def get_wash_bays(session: AsyncSession) -> int:
    """Сколько машин моется одновременно. Задаёт администратор; по умолчанию — WASH_BAYS из настроек сервера."""
    stored = await get_setting(session, WASH_BAYS_KEY)
    if stored and stored.isdigit():
        return min(MAX_BAYS, max(1, int(stored)))
    return _default_bays()


async def set_wash_bays(session: AsyncSession, bays: int) -> int:
    if not 1 <= bays <= MAX_BAYS:
        raise BookingError(f"Число постов — от 1 до {MAX_BAYS}")
    await set_setting(session, WASH_BAYS_KEY, str(bays))
    await session.commit()
    return bays


def effective_status(booking: WashBooking, now: Optional[datetime] = None) -> str:
    """pending с прошедшим временем показываем как expired — кассир не успел ответить."""
    now = now or local_now()
    if booking.status == "pending" and _local(booking.desired_at) + PENDING_GRACE < now:
        return "expired"
    return booking.status


async def _confirmed_between(
    session: AsyncSession, start: datetime, end: datetime, exclude_id: Optional[int] = None
) -> list[WashBooking]:
    """Подтверждённые заявки, пересекающиеся с интервалом [start, end)."""
    stmt = (
        select(WashBooking)
        .where(WashBooking.status == "confirmed")
        # Самая длинная услуга короче суток — шире не ищем
        .where(WashBooking.desired_at > start - timedelta(days=1))
        .where(WashBooking.desired_at < end)
    )
    if exclude_id is not None:
        stmt = stmt.where(WashBooking.id != exclude_id)
    rows = (await session.execute(stmt)).scalars().all()
    return [b for b in rows if _local(b.desired_at) < end and _end(b) > start]


def _full_in(
    confirmed: list[WashBooking], start: datetime, minutes: int, bays: int, exclude_id: Optional[int] = None
) -> bool:
    """Заняты ли все посты в какой-то момент интервала [start, start + minutes) — по готовому списку подтверждённых."""
    end = start + timedelta(minutes=minutes)
    overlapping = [b for b in confirmed if b.id != exclude_id and _local(b.desired_at) < end and _end(b) > start]
    if len(overlapping) < bays:
        return False
    points = sorted({start, *(max(_local(b.desired_at), start) for b in overlapping)})
    return any(sum(1 for b in overlapping if _local(b.desired_at) <= p < _end(b)) >= bays for p in points)


async def _is_slot_full(
    session: AsyncSession, start: datetime, minutes: int, exclude_id: Optional[int] = None, bays: Optional[int] = None
) -> bool:
    end = start + timedelta(minutes=minutes)
    overlapping = await _confirmed_between(session, start, end, exclude_id)
    return _full_in(overlapping, start, minutes, bays or await get_wash_bays(session), exclude_id)


def _round_up(moment: datetime, step: timedelta = SLOT_STEP) -> datetime:
    moment = moment.replace(second=0, microsecond=0)
    minutes = int(step.total_seconds() // 60)
    extra = (-moment.minute) % minutes
    return moment + timedelta(minutes=extra)


def free_slots(
    booking: WashBooking, confirmed: list[WashBooking], bays: int, hours: str, now: datetime, count: int = FREE_SLOTS_COUNT
) -> list[str]:
    """Ближайшее свободное время в тот же день для ответа «Занято»: сначала после желаемого, затем раньше."""
    start = _local(booking.desired_at)
    minutes = booking.duration_minutes
    day_start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    earliest = _round_up(max(now + MIN_LEAD, day_start))

    def fits(moment: datetime) -> bool:
        finish = moment + timedelta(minutes=minutes)
        if finish > day_end:
            return False
        if is_open_now(hours, moment) is False or is_open_now(hours, finish - timedelta(minutes=1)) is False:
            return False
        return not _full_in(confirmed, moment, minutes, bays, exclude_id=booking.id)

    later, moment = [], _round_up(start)
    if moment == start:
        moment += SLOT_STEP  # само желаемое время занято — предлагаем другое
    while moment < day_end and len(later) < count:
        if moment >= earliest and fits(moment):
            later.append(moment)
        moment += SLOT_STEP
    earlier = []
    moment = _round_up(start) - SLOT_STEP
    while moment >= earliest and len(later) + len(earlier) < count:
        if fits(moment):
            earlier.append(moment)
        moment -= SLOT_STEP
    return [m.strftime("%H:%M") for m in sorted(later + earlier)]


async def busy_intervals(session: AsyncSession, now: Optional[datetime] = None) -> list[dict[str, str]]:
    """Занятое время на ближайшие дни (без данных клиентов) — приложение предупреждает заранее."""
    now = now or local_now()
    rows = await _confirmed_between(session, now, now + MAX_AHEAD)
    return [{"start": _local(b.desired_at).isoformat(), "end": _end(b).isoformat()} for b in rows]



def client_booking_payload(booking: WashBooking, now: Optional[datetime] = None) -> dict[str, Any]:
    status = effective_status(booking, now)
    desired = _local(booking.desired_at)
    return {
        "id": booking.id,
        "service_name": booking.service_name,
        "price": _money(booking.price),
        "duration_minutes": booking.duration_minutes,
        "desired_at": desired.isoformat(),
        "desired_local": desired.strftime("%d.%m.%Y %H:%M"),
        "desired_date": desired.date().isoformat(),
        "status": status,
        "staff_note": booking.staff_note,
        "bonus_amount": _money(booking.bonus_amount) if booking.bonus_amount else None,
        "can_cancel": status in ACTIVE_STATUSES and _end(booking) > (now or local_now()),
    }


def staff_booking_payload(booking: WashBooking, now: Optional[datetime] = None) -> dict[str, Any]:
    client = booking.client
    name = " ".join(part for part in (client.first_name, client.last_name) if part) or client.name if client else None
    return {
        **client_booking_payload(booking, now),
        "client_phone": client.phone if client else None,
        "client_name": name or None,
        "comment": booking.comment,
        "handled_by": booking.handled_by,
        "created_local": _local(booking.created_at).strftime("%d.%m %H:%M") if booking.created_at else None,
    }


async def create_booking(
    session: AsyncSession,
    client: Client,
    service_id: int,
    desired_at: datetime,
    comment: Optional[str] = None,
) -> WashBooking:
    if not await get_booking_enabled(session):
        raise BookingError(DISABLED_MESSAGE, 403)
    now = local_now()
    service = await session.get(WashService, service_id)
    if service is None or not service.is_active:
        raise BookingError("Услуга не найдена", 404)

    desired = _local(desired_at).replace(second=0, microsecond=0)
    if desired < now + MIN_LEAD:
        raise BookingError("Выберите время хотя бы на 10 минут позже текущего")
    if desired > now + MAX_AHEAD:
        raise BookingError("Записаться можно не больше чем на 14 дней вперёд")
    hours = await get_setting(session, WASH_HOURS_KEY) or ""
    if is_open_now(hours, desired) is False:
        raise BookingError(f"Мойка в это время не работает (часы работы: {hours})")

    active = (
        await session.execute(
            select(WashBooking)
            .where(WashBooking.client_id == client.id)
            .where(WashBooking.status.in_(ACTIVE_STATUSES))
            .where(WashBooking.desired_at > now - timedelta(days=1))
        )
    ).scalars().all()
    if any(_end(b) > now and effective_status(b, now) in ACTIVE_STATUSES for b in active):
        raise BookingError("У вас уже есть активная заявка — дождитесь ответа или отмените её", 409)

    minutes = service.duration_minutes or DEFAULT_DURATION_MINUTES
    if await _is_slot_full(session, desired, minutes):
        raise BookingError("Это время уже занято — выберите другое", 409)

    booking = WashBooking(
        client_id=client.id,
        service_id=service.id,
        service_name=service.name,
        price=wash_service_price(service),
        duration_minutes=minutes,
        desired_at=desired,
        status="pending",
        comment=(comment or "").strip()[:300] or None,
        created_at=now,
    )
    session.add(booking)
    await session.flush()
    await log_action(
        session,
        actor_type="client",
        actor_id=client.id,
        actor_name=f"client:{client.id}",
        action="wash_booking_created",
        entity_type="wash_booking",
        entity_id=booking.id,
        details={"service": service.name, "desired_at": desired.isoformat()},
    )
    await session.commit()
    return booking


def _day_bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    """Сутки по времени АЗС: [начало date_from, начало дня после date_to)."""
    tz = app_timezone()
    return datetime.combine(date_from, time.min, tz), datetime.combine(date_to + timedelta(days=1), time.min, tz)


BOOKING_STATUSES = ("pending", "confirmed", "rejected", "cancelled", "done", "expired")


def _search_filters(
    date_from: Optional[date], date_to: Optional[date], query: Optional[str]
) -> list[Any]:
    filters: list[Any] = []
    if date_from or date_to:
        start, end = _day_bounds(date_from or date(2000, 1, 1), date_to or date(2100, 1, 1))
        filters += [WashBooking.desired_at >= start, WashBooking.desired_at < end]
    text = (query or "").strip()
    if text:
        digits = "".join(ch for ch in text if ch.isdigit())
        # ILIKE в PostgreSQL не различает регистр, в том числе для кириллицы
        like = f"%{text}%"
        conditions = [
            WashBooking.service_name.ilike(like),
            Client.first_name.ilike(like),
            Client.last_name.ilike(like),
            Client.name.ilike(like),
            WashBooking.comment.ilike(like),
        ]
        if digits:
            conditions.append(Client.phone.like(f"%{digits}%"))
        filters.append(or_(*conditions))
    return filters


def _status_filter(status: str, now: datetime) -> Any:
    expired_edge = now - PENDING_GRACE
    if status == "expired":
        return and_(WashBooking.status == "pending", WashBooking.desired_at < expired_edge)
    if status == "pending":
        return and_(WashBooking.status == "pending", WashBooking.desired_at >= expired_edge)
    return WashBooking.status == status


async def search_bookings(
    session: AsyncSession,
    *,
    status: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    query: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """История записей для админки: фильтры, страницы и счётчики по статусам за выбранный период."""
    now = local_now()
    if status and status not in BOOKING_STATUSES:
        raise BookingError("Неизвестный статус")
    base = select(WashBooking).join(Client, Client.id == WashBooking.client_id)
    filters = _search_filters(date_from, date_to, query)

    counts = dict.fromkeys(BOOKING_STATUSES, 0)
    for code in BOOKING_STATUSES:
        stmt = select(func.count()).select_from(WashBooking).join(Client, Client.id == WashBooking.client_id)
        counts[code] = (await session.execute(stmt.where(*filters, _status_filter(code, now)))).scalar_one()
    revenue = (
        await session.execute(
            select(func.coalesce(func.sum(WashBooking.price), 0))
            .select_from(WashBooking)
            .join(Client, Client.id == WashBooking.client_id)
            .where(*filters, WashBooking.status == "done")
        )
    ).scalar_one()

    if status:
        filters = [*filters, _status_filter(status, now)]
    total = (
        await session.execute(
            select(func.count()).select_from(WashBooking).join(Client, Client.id == WashBooking.client_id).where(*filters)
        )
    ).scalar_one()
    page_size = max(1, min(page_size, 10_000))
    page = max(1, page)
    rows = (
        await session.execute(
            base.options(selectinload(WashBooking.client))
            .where(*filters)
            .order_by(WashBooking.desired_at.desc(), WashBooking.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return {
        "items": [staff_booking_payload(b, now) for b in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "stats": {**counts, "all": sum(counts.values()), "done_revenue": _money(revenue)},
    }


async def list_client_bookings(
    session: AsyncSession, client_id: int, limit: int = 5, hidden_before: Optional[datetime] = None
) -> list[WashBooking]:
    """Заявки клиента. hidden_before — клиент очистил историю: старые завершённые не показываем,
    действующие (ждут ответа или подтверждены) остаются всегда."""
    stmt = (
        select(WashBooking)
        .where(WashBooking.client_id == client_id)
        .order_by(WashBooking.created_at.desc(), WashBooking.id.desc())
        .limit(limit)
    )
    if hidden_before is not None:
        stmt = stmt.where(or_(WashBooking.created_at > hidden_before, WashBooking.status.in_(ACTIVE_STATUSES)))
    return list((await session.execute(stmt)).scalars().all())


async def cancel_by_client(session: AsyncSession, client: Client, booking_id: int) -> WashBooking:
    booking = await session.get(WashBooking, booking_id)
    if booking is None or booking.client_id != client.id:
        raise BookingError("Заявка не найдена", 404)
    if booking.status not in ACTIVE_STATUSES:
        raise BookingError("Эту заявку уже нельзя отменить", 409)
    booking.status = "cancelled"
    await log_action(
        session,
        actor_type="client",
        actor_id=client.id,
        actor_name=f"client:{client.id}",
        action="wash_booking_cancelled",
        entity_type="wash_booking",
        entity_id=booking.id,
    )
    await session.commit()
    return booking


async def staff_overview(session: AsyncSession) -> dict[str, Any]:
    """Для кассы: новые заявки и подтверждённые записи на сегодня и вперёд."""
    now = local_now()
    rows = (
        await session.execute(
            select(WashBooking)
            .options(selectinload(WashBooking.client))
            .where(WashBooking.status.in_(ACTIVE_STATUSES))
            .where(WashBooking.desired_at > now - timedelta(days=1))
            .order_by(WashBooking.desired_at, WashBooking.id)
        )
    ).scalars().all()
    pending = [b for b in rows if effective_status(b, now) == "pending"]
    confirmed = [b for b in rows if b.status == "confirmed" and _end(b) > now - timedelta(hours=2)]
    all_confirmed = [b for b in rows if b.status == "confirmed"]
    bays = await get_wash_bays(session)
    hours = await get_setting(session, WASH_HOURS_KEY) or ""

    def short_name(b: WashBooking) -> str:
        client = b.client
        if client is None:
            return ""
        return client.first_name or client.name or client.phone or ""

    def pending_payload(b: WashBooking) -> dict[str, Any]:
        start, finish = _local(b.desired_at), _end(b)
        blocked = _full_in(all_confirmed, start, b.duration_minutes, bays, exclude_id=b.id)
        overlaps = [
            {"id": o.id, "time": _local(o.desired_at).strftime("%H:%M"), "client": short_name(o)}
            for o in pending
            if o.id != b.id and _local(o.desired_at) < finish and _end(o) > start
        ]
        return {
            **staff_booking_payload(b, now),
            "blocked": blocked,
            "overlaps": overlaps,
            "free_slots": free_slots(b, all_confirmed, bays, hours, now),
        }
    day_start, day_end = _day_bounds(local_today(), local_today())
    done_today = (
        await session.execute(
            select(WashBooking)
            .options(selectinload(WashBooking.client))
            .where(WashBooking.status == "done")
            .where(WashBooking.desired_at >= day_start, WashBooking.desired_at < day_end)
            .order_by(WashBooking.desired_at.desc(), WashBooking.id.desc())
        )
    ).scalars().all()
    # Отменённые клиентом и отклонённые записи на сегодня и вперёд — кассир видит, что время освободилось
    cancelled = (
        await session.execute(
            select(WashBooking)
            .options(selectinload(WashBooking.client))
            .where(WashBooking.status.in_(("cancelled", "rejected")))
            .where(WashBooking.desired_at >= day_start)
            .order_by(WashBooking.desired_at, WashBooking.id)
            .limit(50)
        )
    ).scalars().all()
    return {
        "pending": [pending_payload(b) for b in pending],
        "confirmed": [
            {**staff_booking_payload(b, now), "free_slots": free_slots(b, all_confirmed, bays, hours, now)}
            for b in confirmed
        ],
        "done_today": [staff_booking_payload(b, now) for b in done_today],
        "cancelled": [staff_booking_payload(b, now) for b in cancelled],
        "pending_count": len(pending),
        "today": local_today().isoformat(),
        "wash_hours": hours,
        "bays": bays,
        "enabled": await get_booking_enabled(session),
    }


STAFF_ACTIONS = {
    # действие: (из каких статусов можно, новый статус)
    "confirm": (("pending",), "confirmed"),
    "reject": (("pending", "confirmed"), "rejected"),
    "done": (("confirmed",), "done"),
}


async def _accrue_wash_bonus(session: AsyncSession, booking: WashBooking, cashier_id: Optional[int]) -> Decimal:
    """Бонусы за выполненную мойку — как обычное начисление: баланс, срок сгорания, история клиента."""
    amount = wash_bonus_for(await get_wash_bonus_config(session), booking.price)
    if amount <= 0:
        return Decimal("0.00")
    check_id = f"wash-{booking.id}"
    exists = (await session.execute(select(Transaction.id).where(Transaction.check_id == check_id))).scalar_one_or_none()
    if exists is not None:
        return Decimal("0.00")
    client = (await session.execute(select(Client).where(Client.id == booking.client_id).with_for_update())).scalar_one()
    session.add(Transaction(
        client_id=client.id,
        ts=local_now(),
        type=TransactionType.accrual,
        amount_bonus=amount,
        purchase_amount=booking.price,
        location=Location.wash,
        cashier_id=cashier_id,
        check_id=check_id,
    ))
    client.bonus_balance = (client.bonus_balance or Decimal("0")) + amount
    if booking.price:
        client.total_spent = (client.total_spent or Decimal("0")) + booking.price
    await add_bonus_expiry(session, client, amount)
    return amount


async def staff_update(
    session: AsyncSession,
    booking_id: int,
    action: str,
    staff_name: str,
    note: Optional[str] = None,
    cashier_id: Optional[int] = None,
) -> WashBooking:
    if action not in STAFF_ACTIONS:
        raise BookingError("Неизвестное действие")
    allowed_from, new_status = STAFF_ACTIONS[action]
    booking = (
        await session.execute(
            select(WashBooking).options(selectinload(WashBooking.client)).where(WashBooking.id == booking_id)
        )
    ).scalar_one_or_none()
    if booking is None:
        raise BookingError("Заявка не найдена", 404)
    if booking.status not in allowed_from:
        raise BookingError("Заявка уже обработана — обновите список", 409)
    if action == "confirm":
        if not await get_booking_enabled(session):
            raise BookingError(DISABLED_MESSAGE, 409)
        if effective_status(booking) == "expired":
            raise BookingError("Время заявки уже прошло", 409)
        if await _is_slot_full(session, _local(booking.desired_at), booking.duration_minutes, exclude_id=booking.id):
            raise BookingError("На это время уже есть подтверждённая запись — ответьте «Занято»", 409)

    booking.status = new_status
    booking.handled_by = staff_name
    if note is not None:
        booking.staff_note = note.strip()[:300] or None
    if new_status == "done":
        bonus = await _accrue_wash_bonus(session, booking, cashier_id)
        booking.bonus_amount = bonus or None
        # Выполненная мойка — тоже покупка для акции «Приведи друга»
        from app.services.loyalty import maybe_reward_referral

        if booking.client is not None:
            await maybe_reward_referral(session, booking.client, booking.price)
    await log_action(
        session,
        actor_type="staff",
        actor_name=staff_name,
        action=f"wash_booking_{new_status}",
        entity_type="wash_booking",
        entity_id=booking.id,
        details={k: v for k, v in {"note": booking.staff_note, "bonus": _money(booking.bonus_amount)}.items() if v} or None,
    )
    await session.commit()
    return booking


async def set_booking_enabled(session: AsyncSession, enabled: bool, admin_name: str) -> dict[str, Any]:
    """Включение/выключение записи. При выключении ожидающие заявки получают ответ «отключено»,
    подтверждённые записи остаются в силе — клиентов уже ждут."""
    await set_setting(session, WASH_BOOKING_KEY, "1" if enabled else "0")
    closed = 0
    if not enabled:
        pending = (
            await session.execute(select(WashBooking).where(WashBooking.status == "pending"))
        ).scalars().all()
        for booking in pending:
            booking.status = "rejected"
            booking.staff_note = DISABLED_NOTE
            booking.handled_by = admin_name
        closed = len(pending)
    await log_action(
        session,
        actor_type="admin",
        actor_name=admin_name,
        action="wash_booking_enabled" if enabled else "wash_booking_disabled",
        entity_type="setting",
        details={"closed_pending": closed} if closed else None,
    )
    await session.commit()
    return {"enabled": enabled, "closed_pending": closed}


async def forget_client_bookings(session: AsyncSession, client_id: int) -> None:
    """При удалении аккаунта: активные заявки отменяются, комментарии стираются."""
    rows = (await session.execute(select(WashBooking).where(WashBooking.client_id == client_id))).scalars().all()
    for booking in rows:
        if booking.status in ACTIVE_STATUSES:
            booking.status = "cancelled"
        booking.comment = None
