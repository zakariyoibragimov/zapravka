"""Заказы из корзины магазина. Всё настраивает и обрабатывает администратор.

Клиент собирает корзину в приложении и оформляет заказ:
  • самовывоз — можно всегда; оплата переводом на карту или при получении (если разрешено);
  • доставка — только от минимальной суммы (например, 400 смн), оплата переводом заранее.
Оплата — перевод на карты, которые указал администратор (Алиф, Эсхата, Душанбе Сити и т.п.).
Клиент отмечает «Я перевёл(а)» и может приложить скриншот; администратор подтверждает оплату.
Бонусы за заказ начисляются, когда заказ выдан или доставлен.
"""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, undefer

from app.db.models import Client, Location, ShopCategory, ShopOrder, ShopOrderItem, ShopProduct, Transaction, TransactionType
from app.services.action_logs import log_action
from app.services.app_settings import get_settings, set_setting
from app.services.bonus_expiry import add_bonus_expiry
from app.services.shop import get_shop_enabled, shop_bonus_percent
from app.services.showcase import MAX_UPLOAD_BYTES, ShowcaseError, _normalize_image
from app.utils.datetime import local_now, to_local_datetime

ORDERS_ENABLED_KEY = "shop_orders_enabled"
DELIVERY_ENABLED_KEY = "shop_delivery_enabled"
DELIVERY_MIN_KEY = "shop_delivery_min_total"
DELIVERY_FEE_KEY = "shop_delivery_fee"
DELIVERY_NOTE_KEY = "shop_delivery_note"
PICKUP_ON_SITE_KEY = "shop_pickup_pay_on_site"
CARD_KEY = "shop_pay_card_{}"
MAX_CARDS = 4
MAX_ITEMS = 30
MAX_QUANTITY = 99
MAX_OPEN_ORDERS = 3  # неподтверждённых заказов у одного клиента — защита от спама

STATUSES = ("new", "confirmed", "ready", "done", "cancelled")
OPEN_STATUSES = ("new", "confirmed", "ready")
# действие администратора: (из каких статусов, в какой)
ADMIN_ACTIONS = {
    "confirm": (("new",), "confirmed"),
    "ready": (("new", "confirmed"), "ready"),
    "done": (("new", "confirmed", "ready"), "done"),
    "cancel": (("new", "confirmed", "ready"), "cancelled"),
}

__all__ = ["MAX_UPLOAD_BYTES", "OrderError"]


class OrderError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _decimal(raw: Optional[str], default: str = "0") -> Decimal:
    try:
        return Decimal(raw if raw not in (None, "") else default)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else f"{Decimal(value):.2f}"


# ---- Настройки ---------------------------------------------------------------- #

async def get_orders_config(session: AsyncSession) -> dict[str, Any]:
    keys = [ORDERS_ENABLED_KEY, DELIVERY_ENABLED_KEY, DELIVERY_MIN_KEY, DELIVERY_FEE_KEY, DELIVERY_NOTE_KEY, PICKUP_ON_SITE_KEY]
    keys += [CARD_KEY.format(i) for i in range(1, MAX_CARDS + 1)]
    stored = await get_settings(session, keys)
    cards = []
    for i in range(1, MAX_CARDS + 1):
        raw = stored.get(CARD_KEY.format(i))
        if not raw:
            continue
        try:
            card = json.loads(raw)
        except ValueError:
            continue
        if card.get("number"):
            cards.append({"bank": card.get("bank") or "", "number": card["number"], "holder": card.get("holder") or ""})
    return {
        "enabled": stored.get(ORDERS_ENABLED_KEY) == "1",
        "delivery_enabled": stored.get(DELIVERY_ENABLED_KEY, "1") == "1",
        "delivery_min_total": f"{_decimal(stored.get(DELIVERY_MIN_KEY), '400'):.2f}",
        "delivery_fee": f"{_decimal(stored.get(DELIVERY_FEE_KEY)):.2f}",
        "delivery_note": stored.get(DELIVERY_NOTE_KEY) or "",
        "pickup_pay_on_site": stored.get(PICKUP_ON_SITE_KEY, "1") == "1",
        "cards": cards,
    }


def _clean_card_number(value: str) -> str:
    """Номер карты или телефона кошелька: только цифры и «+», группами по 4 для удобства."""
    raw = "".join(ch for ch in (value or "") if ch.isdigit() or ch == "+")
    if raw.startswith("+"):
        return raw
    return " ".join(raw[i:i + 4] for i in range(0, len(raw), 4))


async def set_orders_config(session: AsyncSession, data: dict[str, Any]) -> dict[str, Any]:
    min_total = _decimal(str(data.get("delivery_min_total") or "0"))
    fee = _decimal(str(data.get("delivery_fee") or "0"))
    if min_total < 0 or fee < 0 or min_total > 1_000_000 or fee > 100_000:
        raise OrderError("Проверьте суммы доставки")
    cards = []
    for card in (data.get("cards") or [])[:MAX_CARDS]:
        number = _clean_card_number(str(card.get("number") or ""))
        digits = sum(ch.isdigit() for ch in number)
        if not digits:
            continue
        if digits < 9 or digits > 19:
            raise OrderError(f"Проверьте номер карты: {number}")
        cards.append({
            "bank": str(card.get("bank") or "").strip()[:40],
            "number": number,
            "holder": str(card.get("holder") or "").strip()[:60],
        })
    enabled = bool(data.get("enabled"))
    pickup_on_site = bool(data.get("pickup_pay_on_site"))
    if enabled and not cards and not pickup_on_site:
        raise OrderError("Добавьте хотя бы одну карту для оплаты или разрешите оплату при получении")
    await set_setting(session, ORDERS_ENABLED_KEY, "1" if enabled else "0")
    await set_setting(session, DELIVERY_ENABLED_KEY, "1" if data.get("delivery_enabled") else "0")
    await set_setting(session, DELIVERY_MIN_KEY, f"{min_total:.2f}")
    await set_setting(session, DELIVERY_FEE_KEY, f"{fee:.2f}")
    await set_setting(session, DELIVERY_NOTE_KEY, str(data.get("delivery_note") or "").strip()[:300])
    await set_setting(session, PICKUP_ON_SITE_KEY, "1" if pickup_on_site else "0")
    for i in range(1, MAX_CARDS + 1):
        card = cards[i - 1] if i <= len(cards) else None
        await set_setting(session, CARD_KEY.format(i), json.dumps(card, ensure_ascii=False) if card else "")
    await session.commit()
    return await get_orders_config(session)


async def public_orders_config(session: AsyncSession) -> Optional[dict[str, Any]]:
    """Для приложения: None, пока администратор не включил заказы (или выключен сам магазин)."""
    config = await get_orders_config(session)
    if not config["enabled"] or not await get_shop_enabled(session):
        return None
    return {
        "delivery_enabled": config["delivery_enabled"],
        "delivery_min_total": config["delivery_min_total"],
        "delivery_fee": config["delivery_fee"],
        "delivery_note": config["delivery_note"],
        "pickup_pay_on_site": config["pickup_pay_on_site"],
        "cards": config["cards"],
    }


# ---- Представление ------------------------------------------------------------ #

def order_payload(order: ShopOrder, for_admin: bool = False) -> dict[str, Any]:
    payload = {
        "id": order.id,
        "status": order.status,
        "delivery_method": order.delivery_method,
        "payment_method": order.payment_method,
        "address": order.address,
        "comment": order.comment,
        "subtotal": _money(order.subtotal),
        "delivery_fee": _money(order.delivery_fee),
        "total": _money(order.total),
        "items": [
            {"product_id": i.product_id, "name": i.name, "price": _money(i.price), "quantity": i.quantity,
             "sum": _money(Decimal(i.price) * i.quantity)}
            for i in order.items
        ],
        "payment_reported": order.payment_reported_at is not None,
        "has_receipt": order.has_receipt,
        "paid": order.paid_at is not None,
        "staff_note": order.staff_note,
        "bonus_amount": _money(order.bonus_amount),
        "created_at": to_local_datetime(order.created_at).isoformat() if order.created_at else None,
        "updated_at": to_local_datetime(order.updated_at).isoformat() if order.updated_at else None,
    }
    if for_admin:
        client = order.client
        payload.update({
            "phone": order.phone,
            "client_id": order.client_id,
            "client_name": " ".join(x for x in [getattr(client, "first_name", None), getattr(client, "last_name", None)] if x) or None,
            "handled_by": order.handled_by,
            "paid_at": to_local_datetime(order.paid_at).isoformat() if order.paid_at else None,
            "payment_reported_at": to_local_datetime(order.payment_reported_at).isoformat() if order.payment_reported_at else None,
        })
    return payload


def _order_query():
    return select(ShopOrder).options(selectinload(ShopOrder.items), selectinload(ShopOrder.client))


async def _get_order(session: AsyncSession, order_id: int, client_id: Optional[int] = None, lock: bool = False) -> ShopOrder:
    stmt = _order_query().where(ShopOrder.id == order_id)
    if client_id is not None:
        stmt = stmt.where(ShopOrder.client_id == client_id)
    if lock:
        stmt = stmt.with_for_update(of=ShopOrder)
    order = (await session.execute(stmt)).scalar_one_or_none()
    if order is None:
        raise OrderError("Заказ не найден", 404)
    return order


# ---- Клиент ------------------------------------------------------------------- #

async def create_order(
    session: AsyncSession,
    client: Client,
    items: list[dict[str, Any]],
    delivery_method: str,
    payment_method: str,
    address: Optional[str] = None,
    comment: Optional[str] = None,
) -> ShopOrder:
    config = await public_orders_config(session)
    if config is None:
        raise OrderError("Заказы сейчас не принимаются", 409)
    if delivery_method not in ("pickup", "delivery"):
        raise OrderError("Выберите самовывоз или доставку")
    if payment_method not in ("transfer", "on_site"):
        raise OrderError("Выберите способ оплаты")

    quantities: dict[int, int] = {}
    for item in items:
        product_id, qty = int(item.get("product_id") or 0), int(item.get("quantity") or 0)
        if product_id <= 0 or qty <= 0:
            continue
        quantities[product_id] = min(MAX_QUANTITY, quantities.get(product_id, 0) + qty)
    if not quantities:
        raise OrderError("Корзина пустая")
    if len(quantities) > MAX_ITEMS:
        raise OrderError(f"В заказе может быть не больше {MAX_ITEMS} разных товаров")

    rows = (
        await session.execute(
            select(ShopProduct, ShopCategory)
            .outerjoin(ShopCategory, ShopCategory.id == ShopProduct.category_id)
            .where(ShopProduct.id.in_(quantities))
        )
    ).all()
    products = {p.id: p for p, c in rows if p.is_active and p.price is not None and (c is None or c.is_active)}
    unavailable = [pid for pid in quantities if pid not in products or not products[pid].in_stock]
    if unavailable:
        names = ", ".join(products[pid].name for pid in unavailable if pid in products)
        raise OrderError(f"Некоторых товаров уже нет в наличии{': ' + names if names else ''} — обновите корзину", 409)

    subtotal = sum((Decimal(products[pid].price) * qty for pid, qty in quantities.items()), Decimal("0"))
    delivery_fee = Decimal("0")
    if delivery_method == "delivery":
        if not config["delivery_enabled"]:
            raise OrderError("Доставка сейчас недоступна — выберите самовывоз")
        minimum = Decimal(config["delivery_min_total"])
        if subtotal < minimum:
            raise OrderError(f"Доставка — от {minimum:.2f}. Добавьте товаров или выберите самовывоз")
        if not address or len(address.strip()) < 5:
            raise OrderError("Укажите адрес доставки")
        if payment_method != "transfer":
            raise OrderError("Доставка — только с оплатой переводом на карту")
        delivery_fee = Decimal(config["delivery_fee"])
    if payment_method == "transfer" and not config["cards"]:
        raise OrderError("Оплата переводом сейчас недоступна — выберите оплату при получении")
    if payment_method == "on_site" and not config["pickup_pay_on_site"]:
        raise OrderError("Оплата при получении недоступна — оплатите переводом на карту")

    open_orders = (
        await session.execute(
            select(func.count()).select_from(ShopOrder)
            .where(ShopOrder.client_id == client.id, ShopOrder.status == "new")
        )
    ).scalar_one()
    if open_orders >= MAX_OPEN_ORDERS:
        raise OrderError("У вас уже есть неподтверждённые заказы — дождитесь ответа администратора", 429)

    order = ShopOrder(
        client_id=client.id,
        status="new",
        delivery_method=delivery_method,
        payment_method=payment_method,
        phone=client.phone,
        address=address.strip()[:300] if delivery_method == "delivery" and address else None,
        comment=(comment or "").strip()[:300] or None,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total=subtotal + delivery_fee,
        items=[
            ShopOrderItem(product_id=pid, name=products[pid].name, price=products[pid].price, quantity=qty)
            for pid, qty in quantities.items()
        ],
    )
    session.add(order)
    await session.flush()
    await log_action(session, actor_type="client", actor_name=client.phone, action="shop_order_created",
                     entity_type="shop_order", entity_id=order.id,
                     details={"total": _money(order.total), "delivery": delivery_method, "payment": payment_method})
    await session.commit()
    return await _get_order(session, order.id)


async def list_client_orders(session: AsyncSession, client_id: int, limit: int = 20) -> list[ShopOrder]:
    stmt = _order_query().where(ShopOrder.client_id == client_id).order_by(ShopOrder.id.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def cancel_by_client(session: AsyncSession, client: Client, order_id: int) -> ShopOrder:
    order = await _get_order(session, order_id, client_id=client.id, lock=True)
    if order.status != "new" or order.paid_at is not None:
        raise OrderError("Заказ уже принят — для отмены позвоните администратору", 409)
    order.status = "cancelled"
    order.staff_note = "Отменён клиентом"
    await log_action(session, actor_type="client", actor_name=client.phone, action="shop_order_cancelled",
                     entity_type="shop_order", entity_id=order.id)
    await session.commit()
    return await _get_order(session, order.id)


async def report_payment(session: AsyncSession, client: Client, order_id: int, image: Optional[bytes]) -> ShopOrder:
    """Клиент сообщает, что перевёл деньги, и обязательно прикладывает чек (скриншот перевода)."""
    order = await _get_order(session, order_id, client_id=client.id, lock=True)
    if order.payment_method != "transfer" or order.status not in OPEN_STATUSES:
        raise OrderError("Для этого заказа оплата не требуется", 409)
    if order.paid_at is not None:
        raise OrderError("Оплата уже подтверждена", 409)
    if not image:
        raise OrderError("Прикрепите чек перевода — скриншот из приложения банка")
    try:
        order.receipt_image = await asyncio.to_thread(_normalize_image, image)
    except ShowcaseError as exc:
        raise OrderError(str(exc)) from exc
    order.has_receipt = True
    order.payment_reported_at = local_now()
    await log_action(session, actor_type="client", actor_name=client.phone, action="shop_order_payment_reported",
                     entity_type="shop_order", entity_id=order.id, details={"receipt": True})
    await session.commit()
    return await _get_order(session, order.id)


# ---- Администратор ------------------------------------------------------------ #

async def search_orders(
    session: AsyncSession, status: Optional[str] = None, query: Optional[str] = None, limit: int = 200
) -> list[ShopOrder]:
    stmt = _order_query().order_by(ShopOrder.id.desc()).limit(limit)
    if status == "open":
        stmt = stmt.where(ShopOrder.status.in_(OPEN_STATUSES))
    elif status == "unpaid":
        stmt = stmt.where(ShopOrder.status.in_(OPEN_STATUSES), ShopOrder.payment_method == "transfer", ShopOrder.paid_at.is_(None))
    elif status in STATUSES:
        stmt = stmt.where(ShopOrder.status == status)
    q = (query or "").strip().lstrip("#")
    if q:
        conditions = [ShopOrder.phone.ilike(f"%{q}%"), ShopOrder.address.ilike(f"%{q}%")]
        if q.isdigit():
            conditions.append(ShopOrder.id == int(q))
        stmt = stmt.where(or_(*conditions))
    return list((await session.execute(stmt)).scalars().all())


async def orders_summary(session: AsyncSession) -> dict[str, int]:
    """Счётчики для меню админки: новые заказы и переводы, которые ждут проверки."""
    new = (await session.execute(select(func.count()).select_from(ShopOrder).where(ShopOrder.status == "new"))).scalar_one()
    to_check = (
        await session.execute(
            select(func.count()).select_from(ShopOrder).where(
                ShopOrder.status.in_(OPEN_STATUSES), ShopOrder.paid_at.is_(None), ShopOrder.payment_reported_at.is_not(None)
            )
        )
    ).scalar_one()
    return {"new": int(new), "payment_to_check": int(to_check)}


async def get_receipt(session: AsyncSession, order_id: int) -> bytes:
    order = (
        await session.execute(select(ShopOrder).options(undefer(ShopOrder.receipt_image)).where(ShopOrder.id == order_id))
    ).scalar_one_or_none()
    if order is None or not order.receipt_image:
        raise OrderError("Скриншота оплаты нет", 404)
    return order.receipt_image


async def _accrue_order_bonus(session: AsyncSession, order: ShopOrder) -> Decimal:
    """Бонусы за заказ — по проценту магазина из «Правил», как обычная покупка на кассе."""
    if order.client_id is None:
        return Decimal("0.00")
    percent = _decimal(await shop_bonus_percent(session))
    amount = (Decimal(order.subtotal) * percent / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount <= 0:
        return Decimal("0.00")
    check_id = f"order-{order.id}"
    if (await session.execute(select(Transaction.id).where(Transaction.check_id == check_id))).scalar_one_or_none():
        return Decimal("0.00")
    client = (await session.execute(select(Client).where(Client.id == order.client_id).with_for_update())).scalar_one()
    session.add(Transaction(
        client_id=client.id,
        ts=local_now(),
        type=TransactionType.accrual,
        amount_bonus=amount,
        purchase_amount=order.subtotal,
        location=Location.base,
        check_id=check_id,
    ))
    client.bonus_balance = (client.bonus_balance or Decimal("0")) + amount
    client.total_spent = (client.total_spent or Decimal("0")) + Decimal(order.subtotal)
    await add_bonus_expiry(session, client, amount)
    return amount


async def admin_update(
    session: AsyncSession, order_id: int, action: str, admin_name: str, note: Optional[str] = None,
    actor_type: str = "admin",
) -> ShopOrder:
    order = await _get_order(session, order_id, lock=True)
    if action == "paid":
        if order.status == "cancelled":
            raise OrderError("Заказ отменён", 409)
        order.paid_at = None if order.paid_at else local_now()
        new_status = order.status
    elif action in ADMIN_ACTIONS:
        allowed_from, new_status = ADMIN_ACTIONS[action]
        if order.status not in allowed_from:
            raise OrderError("Заказ уже обработан — обновите список", 409)
        # Оплата на карту: собрать, отправить в доставку и выдать — только после подтверждённой оплаты
        if new_status in ("ready", "done") and order.payment_method == "transfer" and order.paid_at is None:
            raise OrderError("Сначала проверьте чек и подтвердите оплату перевода", 409)
        order.status = new_status
    else:
        raise OrderError("Неизвестное действие")
    order.handled_by = admin_name
    if note is not None:
        order.staff_note = note.strip()[:300] or None
    if order.status == "done" and action == "done":
        if order.paid_at is None:
            order.paid_at = local_now()  # оплата при получении
        bonus = await _accrue_order_bonus(session, order)
        order.bonus_amount = bonus or None
        if order.client is not None:
            from app.services.loyalty import maybe_reward_referral

            await maybe_reward_referral(session, order.client, order.subtotal)
    await log_action(
        session, actor_type=actor_type, actor_name=admin_name,
        action=f"shop_order_{'paid' if action == 'paid' else new_status}",
        entity_type="shop_order", entity_id=order.id,
        details={k: v for k, v in {"note": order.staff_note, "bonus": _money(order.bonus_amount),
                                   "paid": (order.paid_at is not None) if action == "paid" else None}.items() if v is not None} or None,
    )
    await session.commit()
    return await _get_order(session, order.id)


async def forget_client_orders(session: AsyncSession, client_id: int, anonymized_phone: str) -> None:
    """Удаление аккаунта: адрес, комментарий и скриншоты стираются, суммы остаются для отчётности."""
    orders = (await session.execute(select(ShopOrder).where(ShopOrder.client_id == client_id))).scalars().all()
    for order in orders:
        order.address = None
        order.comment = None
        order.receipt_image = None
        order.has_receipt = False
        order.phone = anonymized_phone[:20]
        if order.status in OPEN_STATUSES:
            order.status = "cancelled"
            order.staff_note = "Аккаунт удалён"


async def purge_old_receipts(session: AsyncSession, days: int = 180) -> int:
    """Скриншоты переводов нужны для проверки оплаты — через полгода стираются."""
    cutoff = local_now() - timedelta(days=days)
    orders = (
        await session.execute(select(ShopOrder).where(ShopOrder.has_receipt.is_(True), ShopOrder.created_at < cutoff))
    ).scalars().all()
    for order in orders:
        order.receipt_image = None
        order.has_receipt = False
    return len(orders)


# ---- Отчёт магазина ------------------------------------------------------------ #

DELIVERY_LABELS = {"pickup": "Самовывоз", "delivery": "Доставка"}
PAYMENT_LABELS = {"transfer": "Перевод на карту", "on_site": "При получении"}
STATUS_LABELS = {"new": "Новый", "confirmed": "Принят", "ready": "Готов", "done": "Выполнен", "cancelled": "Отменён"}


async def orders_in_period(session: AsyncSession, date_from, date_to) -> list[ShopOrder]:
    """Заказы, оформленные с date_from по date_to включительно (даты — по времени АЗС)."""
    from datetime import datetime as _dt, time as _time

    from app.utils.datetime import app_timezone

    tz = app_timezone()
    start = _dt.combine(date_from, _time.min, tzinfo=tz)
    end = _dt.combine(date_to + timedelta(days=1), _time.min, tzinfo=tz)
    stmt = _order_query().where(ShopOrder.created_at >= start, ShopOrder.created_at < end).order_by(ShopOrder.id)
    return list((await session.execute(stmt)).scalars().all())


async def shop_report(session: AsyncSession, date_from, date_to) -> dict[str, Any]:
    """Итоги заказов за период. Выручка, средний чек и товары — только по выполненным (выданным / доставленным)."""
    orders = await orders_in_period(session, date_from, date_to)
    done = [o for o in orders if o.status == "done"]
    zero = Decimal("0")

    def money_sum(items) -> Decimal:
        return sum((Decimal(x) for x in items), zero)

    revenue = money_sum(o.total for o in done)
    by_status = {s: sum(1 for o in orders if o.status == s) for s in STATUSES}

    def split(field: str, labels: dict[str, str]) -> list[dict[str, Any]]:
        return [
            {"key": key, "label": label, "orders": len(group), "revenue": _money(money_sum(o.total for o in group))}
            for key, label in labels.items()
            for group in [[o for o in done if getattr(o, field) == key]]
        ]

    # Категории товаров — по текущему каталогу; удалённые товары попадают в «Без категории»
    products = {p.id: p for p in (await session.execute(select(ShopProduct))).scalars()}
    categories = {c.id: c for c in (await session.execute(select(ShopCategory))).scalars()}
    top: dict[str, dict[str, Any]] = {}
    by_cat: dict[str, dict[str, Any]] = {}
    for order in done:
        for item in order.items:
            amount = Decimal(item.price) * item.quantity
            row = top.setdefault(item.name, {"name": item.name, "quantity": 0, "revenue": zero})
            row["quantity"] += item.quantity
            row["revenue"] += amount
            product = products.get(item.product_id)
            category = categories.get(product.category_id) if product and product.category_id else None
            cat_name = f"{category.emoji + ' ' if category and category.emoji else ''}{category.name}" if category else "Без категории"
            cat = by_cat.setdefault(cat_name, {"name": cat_name, "quantity": 0, "revenue": zero})
            cat["quantity"] += item.quantity
            cat["revenue"] += amount
    top_rows = sorted(top.values(), key=lambda r: (-r["revenue"], -r["quantity"]))
    cat_rows = sorted(by_cat.values(), key=lambda r: -r["revenue"])

    days: dict[str, dict[str, Any]] = {}
    day = date_from
    while day <= date_to and len(days) < 400:
        days[day.isoformat()] = {"date": day.isoformat(), "orders": 0, "done": 0, "revenue": zero}
        day += timedelta(days=1)
    for order in orders:
        key = to_local_datetime(order.created_at).date().isoformat()
        if key in days:
            days[key]["orders"] += 1
            if order.status == "done":
                days[key]["done"] += 1
                days[key]["revenue"] += Decimal(order.total)

    fmt = lambda rows: [{**r, "revenue": _money(r["revenue"])} for r in rows]  # noqa: E731
    return {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "summary": {
            "orders": len(orders),
            "done": len(done),
            "cancelled": by_status["cancelled"],
            "open": sum(by_status[s] for s in OPEN_STATUSES),
            "revenue": _money(revenue),
            "average": _money((revenue / len(done)).quantize(Decimal("0.01")) if done else zero),
            "items_sold": sum(i.quantity for o in done for i in o.items),
            "bonus": _money(money_sum(o.bonus_amount or 0 for o in done)),
            "delivery_fees": _money(money_sum(o.delivery_fee or 0 for o in done)),
            "clients": len({o.client_id for o in done if o.client_id}),
        },
        "by_status": by_status,
        "by_delivery": split("delivery_method", DELIVERY_LABELS),
        "by_payment": split("payment_method", PAYMENT_LABELS),
        "top_products": fmt(top_rows),
        "by_category": fmt(cat_rows),
        "by_day": fmt(list(days.values())),
    }
