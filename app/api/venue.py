"""Мойка для персонала: загруженность и заявки клиентов (кассир и администратор)."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.cashiers import get_current_cashier, security as cashier_security
from app.api.fuel_prices import require_staff
from app.config import settings
from app.db.session import get_db
from app.services.admin_auth import is_admin_authenticated
from app.services.shop_orders import (
    OrderError,
    admin_update as shop_order_update,
    get_receipt,
    order_payload,
    orders_summary,
    search_orders,
)
from app.services.wash_bookings import BookingError, staff_booking_payload, staff_overview, staff_update
from app.services.venue import VenueError, get_wash_status, set_wash_status

router = APIRouter(prefix="/api/venue", tags=["venue"], dependencies=[Depends(require_staff)])


class WashStatusIn(BaseModel):
    status: str
    queue_minutes: Optional[int] = None


@router.get("/wash-status")
async def staff_wash_status(db: AsyncSession = Depends(get_db)):
    return await get_wash_status(db)


@router.put("/wash-status")
async def staff_update_wash_status(body: WashStatusIn, db: AsyncSession = Depends(get_db)):
    try:
        return await set_wash_status(db, body.status, body.queue_minutes)
    except VenueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def staff_identity(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(cashier_security),
    db: AsyncSession = Depends(get_db),
) -> tuple[str, Optional[int]]:
    """Кто обработал заявку (имя для журнала и клиента, id кассира для начисления бонусов)."""
    if is_admin_authenticated(request):
        return f"admin:{settings.ADMIN_USERNAME}", None
    cashier = await get_current_cashier(request, credentials, db)
    return cashier.name, cashier.id


class BookingActionIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=300)


@router.get("/wash-bookings")
async def staff_wash_bookings(db: AsyncSession = Depends(get_db)):
    return await staff_overview(db)


@router.post("/wash-bookings/{booking_id}/{action}")
async def staff_wash_booking_action(
    booking_id: int,
    action: str,
    body: Optional[BookingActionIn] = None,
    db: AsyncSession = Depends(get_db),
    staff: tuple[str, Optional[int]] = Depends(staff_identity),
):
    name, cashier_id = staff
    try:
        booking = await staff_update(db, booking_id, action, name, body.note if body else None, cashier_id=cashier_id)
    except BookingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return staff_booking_payload(booking)


# ---- Заказы магазина: кассир видит и обрабатывает их так же, как администратор ---- #

class ShopOrderActionIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=300)


@router.get("/shop-orders")
async def staff_shop_orders(
    status: Optional[str] = Query("open", max_length=20),
    q: Optional[str] = Query(None, max_length=60),
    db: AsyncSession = Depends(get_db),
):
    return {
        "orders": [order_payload(o, for_admin=True) for o in await search_orders(db, status, q)],
        "summary": await orders_summary(db),
    }


@router.get("/shop-orders/{order_id}/receipt")
async def staff_shop_order_receipt(order_id: int, db: AsyncSession = Depends(get_db)):
    try:
        image = await get_receipt(db, order_id)
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return Response(content=image, media_type="image/webp", headers={"Cache-Control": "private, no-store"})


@router.post("/shop-orders/{order_id}/{action}")
async def staff_shop_order_action(
    order_id: int,
    action: str,
    body: Optional[ShopOrderActionIn] = None,
    db: AsyncSession = Depends(get_db),
    staff: tuple[str, Optional[int]] = Depends(staff_identity),
):
    name, cashier_id = staff
    try:
        order = await shop_order_update(
            db, order_id, action, name, body.note if body else None,
            actor_type="admin" if cashier_id is None else "cashier",
        )
    except OrderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return order_payload(order, for_admin=True)
