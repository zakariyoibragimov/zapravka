from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import re
from typing import Optional

from dateutil.relativedelta import relativedelta
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, not_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AccrualRule,
    AccrualType,
    Campaign,
    Cashier,
    CashierShift,
    Client,
    ClientLevel,
    FuelSale,
    Location,
    NewsItem,
    ShopPromo,
    Transaction,
    WashService,
)
from app.db.session import get_db
from app.services.action_logs import log_action
from app.services.admin_auth import require_admin
from app.services.venue import (
    VenueError,
    get_booking_enabled,
    get_hours,
    get_wash_status,
    set_hours,
    set_wash_status,
    shop_promo_payload,
    wash_service_payload,
)
from app.utils.datetime import to_local_datetime
from app.services.wash_bookings import BookingError, get_wash_bays, search_bookings, set_booking_enabled, set_wash_bays
from app.services.contacts import ContactError, get_admin_messengers, get_admin_phone, set_admin_messengers, set_admin_phone
from app.services.wash_bonus import WashBonusError, get_wash_bonus_config, set_wash_bonus_config
from app.services.loyalty import LoyaltyError, get_loyalty_config, loyalty_stats, set_birthday_config, set_referral_config
from app.db.models import ShopCategory, ShopProduct
from app.services.shop_orders import (
    OrderError,
    admin_update as admin_order_update,
    get_orders_config,
    get_receipt,
    order_payload,
    orders_summary,
    search_orders,
    set_orders_config,
)
from app.services.shop import (
    MAX_UPLOAD_BYTES as SHOP_MAX_UPLOAD_BYTES,
    ShopError,
    category_payload,
    check_category_exists,
    delete_product,
    delete_product_photo,
    make_cover_photo,
    get_category,
    get_product,
    get_shop_enabled,
    list_categories,
    list_products,
    product_payload,
    save_product_photo,
    set_shop_enabled,
    shop_bonus_percent,
)
from app.services.showcase import (
    MAX_UPLOAD_BYTES,
    SHOWCASE_SLOTS,
    ShowcaseError,
    delete_showcase_photo,
    get_showcase_photos,
    save_showcase_photo,
)
from app.services.app_settings import (
    BONUS_EXPIRY_MONTHS_KEY,
    CURRENCY_KEY,
    SUPPORTED_CURRENCIES,
    get_app_currency,
    get_bonus_expiry_months,
    get_calculator_enabled,
    get_setting_entry,
    normalize_currency,
    set_calculator_enabled,
    set_setting,
)
from app.services.cashier_auth import hash_password
from app.services.suspicious_activity import build_suspicious_activity_alerts
from app.services.transactions import cancel_receipt
from app.config import settings

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _admin_actor_name() -> str:
    return (settings.ADMIN_USERNAME or "admin").strip() or "admin"


class BonusExpirySettingsIn(BaseModel):
    months: int = Field(ge=1, le=60)


class CurrencySettingsIn(BaseModel):
    currency: str = Field(min_length=3, max_length=3)


class CalculatorSettingsIn(BaseModel):
    enabled: bool


class CancelReceiptRequest(BaseModel):
    check_id: str = Field(min_length=1, max_length=100)
    reason: Optional[str] = Field(default=None, max_length=500)


def _bonus_expiry_settings_payload(*, months: int, source: str, updated_at=None) -> dict:
    preview_date = date.today() + relativedelta(months=months)
    return {
        "months": months,
        "source": source,
        "applies_to": "new_accruals_only",
        "preview_expiry_date": preview_date.isoformat(),
        "preview_expiry_date_label": preview_date.strftime("%d.%m.%Y"),
        "updated_at": updated_at.isoformat() if updated_at else None,
        "updated_at_label": updated_at.strftime("%d.%m.%Y %H:%M") if updated_at else None,
    }


# ---- News ----------------------------------------------------------------- #

class NewsCreate(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=3, max_length=2000)
    is_active: bool = True


class NewsStatusUpdate(BaseModel):
    is_active: bool


def _normalize_news_text(value: str, *, multiline: bool) -> str:
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    if multiline:
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
        normalized_lines: list[str] = []
        blank_pending = False
        for line in lines:
            if not line:
                if normalized_lines:
                    blank_pending = True
                continue
            if blank_pending:
                normalized_lines.append("")
                blank_pending = False
            normalized_lines.append(line)
        return "\n".join(normalized_lines).strip()
    return re.sub(r"\s+", " ", text).strip()


def _news_public(item: NewsItem) -> dict:
    return {
        "id": item.id,
        "title": item.title,
        "body": item.body,
        "is_active": item.is_active,
        "created_at": item.created_at,
        "published_at": item.published_at,
    }


def _news_public_row(row: dict) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "body": row["body"],
        "is_active": row["is_active"],
        "created_at": row["created_at"],
        "published_at": row["published_at"],
    }


@router.get("/news")
async def list_news(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(
            NewsItem.id,
            NewsItem.title,
            NewsItem.body,
            NewsItem.is_active,
            NewsItem.created_at,
            NewsItem.published_at,
        ).order_by(NewsItem.published_at.desc(), NewsItem.id.desc())
    )
    return [_news_public_row(row) for row in result.mappings().all()]


@router.post("/news", status_code=201)
async def create_news(body: NewsCreate, db: AsyncSession = Depends(get_db)):
    title = _normalize_news_text(body.title, multiline=False)
    news_body = _normalize_news_text(body.body, multiline=True)
    if len(title) < 3 or len(news_body) < 3:
        raise HTTPException(422, "Заголовок и текст новости должны содержать смысловой текст")
    item = NewsItem(
        title=title,
        body=news_body,
        is_active=body.is_active,
    )
    db.add(item)
    await db.flush()
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="news_created",
        entity_type="news",
        entity_id=item.id,
        details={"title": item.title},
    )
    await db.commit()
    await db.refresh(item)
    return _news_public(item)


@router.put("/news/{news_id}")
async def update_news(news_id: int, body: NewsCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(NewsItem).where(NewsItem.id == news_id))
    item = result.scalar_one_or_none()
    if item is None:
        raise HTTPException(404, "Новость не найдена")

    title = _normalize_news_text(body.title, multiline=False)
    news_body = _normalize_news_text(body.body, multiline=True)
    if len(title) < 3 or len(news_body) < 3:
        raise HTTPException(422, "Заголовок и текст новости должны содержать смысловой текст")

    item.title = title
    item.body = news_body
    item.is_active = body.is_active
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="news_updated",
        entity_type="news",
        entity_id=item.id,
        details={"title": item.title, "is_active": item.is_active},
    )
    await db.commit()
    await db.refresh(item)
    return _news_public(item)


@router.patch("/news/{news_id}/status")
async def update_news_status(news_id: int, body: NewsStatusUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(NewsItem).where(NewsItem.id == news_id))
    item = result.scalar_one_or_none()
    if item is None:
        raise HTTPException(404, "Новость не найдена")

    item.is_active = body.is_active
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="news_status_updated",
        entity_type="news",
        entity_id=item.id,
        details={"title": item.title, "is_active": item.is_active},
    )
    await db.commit()
    await db.refresh(item)
    return _news_public(item)


@router.delete("/news/{news_id}", status_code=204)
async def delete_news(news_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(NewsItem).where(NewsItem.id == news_id))
    item = result.scalar_one_or_none()
    if item is None:
        raise HTTPException(404, "Новость не найдена")
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="news_deleted",
        entity_type="news",
        entity_id=item.id,
        details={"title": item.title},
    )
    await db.delete(item)
    await db.commit()


@router.get("/suspicious-activity")
async def suspicious_activity(db: AsyncSession = Depends(get_db)):
    alerts = await build_suspicious_activity_alerts(db)
    return {"items": alerts, "count": len(alerts)}


@router.get("/settings/bonus-expiry")
async def get_bonus_expiry_settings(db: AsyncSession = Depends(get_db)):
    months = await get_bonus_expiry_months(db)
    entry = await get_setting_entry(db, BONUS_EXPIRY_MONTHS_KEY)
    return _bonus_expiry_settings_payload(
        months=months,
        source="admin" if entry is not None else "default",
        updated_at=entry.updated_at if entry is not None else None,
    )


@router.put("/settings/bonus-expiry")
async def update_bonus_expiry_settings(body: BonusExpirySettingsIn, db: AsyncSession = Depends(get_db)):
    entry = await set_setting(db, BONUS_EXPIRY_MONTHS_KEY, str(body.months))
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="bonus_expiry_updated",
        entity_type="setting",
        details={"months": body.months},
    )
    await db.commit()
    await db.refresh(entry)
    return _bonus_expiry_settings_payload(months=body.months, source="admin", updated_at=entry.updated_at)


@router.get("/settings/currency")
async def get_currency_settings(db: AsyncSession = Depends(get_db)):
    entry = await get_setting_entry(db, CURRENCY_KEY)
    return {
        "currency": await get_app_currency(db),
        "supported": list(SUPPORTED_CURRENCIES),
        "source": "admin" if entry is not None else "default",
    }


@router.put("/settings/currency")
async def update_currency_settings(body: CurrencySettingsIn, db: AsyncSession = Depends(get_db)):
    currency = normalize_currency(body.currency)
    if currency is None:
        raise HTTPException(status_code=400, detail="Неподдерживаемая валюта")
    await set_setting(db, CURRENCY_KEY, currency)
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="currency_updated",
        entity_type="setting",
        details={"currency": currency},
    )
    await db.commit()
    return {"currency": currency, "supported": list(SUPPORTED_CURRENCIES), "source": "admin"}


@router.get("/settings/calculator")
async def get_calculator_settings(db: AsyncSession = Depends(get_db)):
    return {"enabled": await get_calculator_enabled(db)}


@router.put("/settings/calculator")
async def update_calculator_settings(body: CalculatorSettingsIn, db: AsyncSession = Depends(get_db)):
    enabled = await set_calculator_enabled(db, body.enabled)
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="calculator_enabled" if enabled else "calculator_disabled",
        entity_type="setting",
    )
    await db.commit()
    return {"enabled": enabled}


@router.post("/cancel-receipt")
async def admin_cancel_receipt(body: CancelReceiptRequest, db: AsyncSession = Depends(get_db)):
    try:
        summary = await cancel_receipt(
            db,
            check_id=body.check_id,
            cashier_id=None,
            cashier_name=_admin_actor_name(),
            reason=body.reason,
        )
        await log_action(
            db,
            actor_type="admin",
            actor_name=_admin_actor_name(),
            action="receipt_cancelled",
            entity_type="receipt",
            check_id=body.check_id.strip(),
            details=summary | {"reason": (body.reason or "").strip() or None},
        )
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return summary


# ---- Accrual Rules --------------------------------------------------------- #

class RuleCreate(BaseModel):
    location: Location
    accrual_type: AccrualType
    accrual_value: Decimal
    min_purchase: Decimal = Decimal("0")
    active_from: date
    active_to: Optional[date] = None


def _rule_public_row(row: dict) -> dict:
    return {
        "id": row["id"],
        "location": row["location"],
        "client_level": row["client_level"],
        "accrual_type": row["accrual_type"],
        "accrual_value": row["accrual_value"],
        "min_purchase": row["min_purchase"],
        "active_from": row["active_from"],
        "active_to": row["active_to"],
    }


@router.get("/rules")
async def list_rules(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(
            AccrualRule.id,
            AccrualRule.location,
            AccrualRule.client_level,
            AccrualRule.accrual_type,
            AccrualRule.accrual_value,
            AccrualRule.min_purchase,
            AccrualRule.active_from,
            AccrualRule.active_to,
        ).order_by(AccrualRule.id)
    )
    return [_rule_public_row(row) for row in result.mappings().all()]


@router.post("/rules", status_code=201)
async def create_rule(body: RuleCreate, db: AsyncSession = Depends(get_db)):
    data = body.model_dump()
    data["client_level"] = ClientLevel.bronze
    rule = AccrualRule(**data)
    db.add(rule)
    await db.flush()
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="rule_created",
        entity_type="rule",
        entity_id=rule.id,
        details={"location": str(rule.location.value), "type": str(rule.accrual_type.value)},
    )
    await db.commit()
    await db.refresh(rule)
    return rule


@router.put("/rules/{rule_id}")
async def update_rule(rule_id: int, body: RuleCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AccrualRule).where(AccrualRule.id == rule_id))
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    data = body.model_dump()
    data["client_level"] = ClientLevel.bronze
    for k, v in data.items():
        setattr(rule, k, v)
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="rule_updated",
        entity_type="rule",
        entity_id=rule.id,
        details={"location": str(rule.location.value), "type": str(rule.accrual_type.value)},
    )
    await db.commit()
    await db.refresh(rule)
    return rule


@router.delete("/rules/{rule_id}", status_code=204)
async def delete_rule(rule_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AccrualRule).where(AccrualRule.id == rule_id))
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="rule_deleted",
        entity_type="rule",
        entity_id=rule.id,
        details={"location": str(rule.location.value), "type": str(rule.accrual_type.value)},
    )
    await db.delete(rule)
    await db.commit()


# ---- Campaigns ------------------------------------------------------------- #

class CampaignCreate(BaseModel):
    name: str
    multiplier: Decimal
    start_date: date
    end_date: Optional[date] = None
    days_of_week: Optional[str] = None
    hours_start: Optional[int] = None
    hours_end: Optional[int] = None


@router.get("/campaigns")
async def list_campaigns(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Campaign).order_by(Campaign.id))
    return result.scalars().all()


@router.post("/campaigns", status_code=201)
async def create_campaign(body: CampaignCreate, db: AsyncSession = Depends(get_db)):
    c = Campaign(**body.model_dump())
    db.add(c)
    await db.flush()
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="campaign_created",
        entity_type="campaign",
        entity_id=c.id,
        details={"name": c.name},
    )
    await db.commit()
    await db.refresh(c)
    return c


@router.put("/campaigns/{campaign_id}")
async def update_campaign(campaign_id: int, body: CampaignCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Campaign).where(Campaign.id == campaign_id))
    c = result.scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Акция не найдена")
    for k, v in body.model_dump().items():
        setattr(c, k, v)
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="campaign_updated",
        entity_type="campaign",
        entity_id=c.id,
        details={"name": c.name},
    )
    await db.commit()
    await db.refresh(c)
    return c


@router.delete("/campaigns/{campaign_id}", status_code=204)
async def delete_campaign(campaign_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Campaign).where(Campaign.id == campaign_id))
    c = result.scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Акция не найдена")
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="campaign_deleted",
        entity_type="campaign",
        entity_id=c.id,
        details={"name": c.name},
    )
    await db.delete(c)
    await db.commit()


# ---- Cashiers -------------------------------------------------------------- #

class CashierCreate(BaseModel):
    name: str
    azs_id: Optional[int] = None
    username: Optional[str] = Field(default=None, min_length=1, max_length=64)
    password: Optional[str] = Field(default=None, min_length=4, max_length=200)


class CashierUpdate(BaseModel):
    name: Optional[str] = None
    azs_id: Optional[int] = None
    is_active: Optional[bool] = None
    username: Optional[str] = Field(default=None, min_length=1, max_length=64)
    password: Optional[str] = Field(default=None, min_length=4, max_length=200)


class ClientPasswordUpdate(BaseModel):
    password: str = Field(min_length=6, max_length=128)


def _cashier_public(c: Cashier) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "username": c.username,
        "azs_id": c.azs_id,
        "is_active": c.is_active,
    }


def _cashier_public_row(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "username": row["username"],
        "azs_id": row["azs_id"],
        "is_active": row["is_active"],
    }


def _normalize_username(username: Optional[str]) -> Optional[str]:
    if username is None:
        return None
    username = username.strip()
    return username or None


def _is_cashier_archived(c: Cashier) -> bool:
    return not c.is_active and c.username is None and c.password_hash is None


async def _ensure_username_is_unique(
    db: AsyncSession,
    username: Optional[str],
    *,
    exclude_cashier_id: Optional[int] = None,
) -> None:
    if username is None:
        return

    stmt = select(Cashier.id).where(Cashier.username == username)
    if exclude_cashier_id is not None:
        stmt = stmt.where(Cashier.id != exclude_cashier_id)

    existing_cashier_id = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if existing_cashier_id is not None:
        raise HTTPException(400, "Логин уже занят")


async def _cashier_has_history(db: AsyncSession, cashier_id: int) -> bool:
    refs = (
        select(CashierShift.id).where(CashierShift.cashier_id == cashier_id).limit(1),
        select(Transaction.id).where(Transaction.cashier_id == cashier_id).limit(1),
        select(FuelSale.id).where(FuelSale.cashier_id == cashier_id).limit(1),
    )
    for stmt in refs:
        if (await db.execute(stmt)).scalar_one_or_none() is not None:
            return True
    return False


@router.get("/cashiers")
async def list_cashiers(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(
            Cashier.id,
            Cashier.name,
            Cashier.username,
            Cashier.azs_id,
            Cashier.is_active,
        )
        .where(
            not_(
                and_(
                    Cashier.is_active.is_(False),
                    Cashier.username.is_(None),
                    Cashier.password_hash.is_(None),
                )
            )
        )
        .order_by(Cashier.id)
    )
    return [_cashier_public_row(row) for row in result.mappings().all()]


@router.post("/cashiers", status_code=201)
async def create_cashier(body: CashierCreate, db: AsyncSession = Depends(get_db)):
    data = body.model_dump(exclude={"password"})
    data["username"] = _normalize_username(data.get("username"))
    password = body.password
    if password:
        data["password_hash"] = hash_password(password)
    await _ensure_username_is_unique(db, data.get("username"))
    c = Cashier(**data)
    db.add(c)
    try:
        await db.flush()
        await log_action(
            db,
            actor_type="admin",
            actor_name=_admin_actor_name(),
            action="cashier_created",
            entity_type="cashier",
            entity_id=c.id,
            details={"name": c.name, "username": c.username},
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(400, "Не удалось создать кассира")
    await db.refresh(c)
    return _cashier_public(c)


@router.put("/cashiers/{cashier_id}")
async def update_cashier(cashier_id: int, body: CashierUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Cashier).where(Cashier.id == cashier_id))
    c = result.scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Кассир не найден")

    data = body.model_dump(exclude_unset=True, exclude={"password"})
    if "username" in data:
        data["username"] = _normalize_username(data.get("username"))
        await _ensure_username_is_unique(db, data.get("username"), exclude_cashier_id=cashier_id)
    for k, v in data.items():
        setattr(c, k, v)
    if body.password:
        c.password_hash = hash_password(body.password)
    try:
        await log_action(
            db,
            actor_type="admin",
            actor_name=_admin_actor_name(),
            action="cashier_updated",
            entity_type="cashier",
            entity_id=c.id,
            details={"name": c.name, "username": c.username, "is_active": c.is_active},
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(400, "Не удалось сохранить кассира")
    await db.refresh(c)
    return _cashier_public(c)


@router.delete("/cashiers/{cashier_id}")
async def delete_cashier(cashier_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Cashier).where(Cashier.id == cashier_id))
    c = result.scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Кассир не найден")

    if await _cashier_has_history(db, cashier_id):
        c.is_active = False
        c.username = None
        c.password_hash = None
        await log_action(
            db,
            actor_type="admin",
            actor_name=_admin_actor_name(),
            action="cashier_archived",
            entity_type="cashier",
            entity_id=c.id,
            details={"name": c.name},
        )
        await db.commit()
        return {"ok": True, "mode": "archived"}

    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="cashier_deleted",
        entity_type="cashier",
        entity_id=c.id,
        details={"name": c.name},
    )
    await db.delete(c)
    await db.commit()
    return {"ok": True, "mode": "deleted"}


@router.post("/clients/{client_id}/password")
async def admin_set_client_password(client_id: int, body: ClientPasswordUpdate, db: AsyncSession = Depends(get_db)):
    client = (await db.execute(select(Client).where(Client.id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "Клиент не найден")

    password = body.password.strip()
    if len(password) < 6:
        raise HTTPException(400, "Пароль должен быть не короче 6 символов")

    client.phone_verified = True
    client.password_hash = hash_password(password)
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action="client_password_updated",
        entity_type="client",
        entity_id=client.id,
        details={"phone": client.phone},
    )
    await db.commit()
    return {"ok": True, "detail": "Пароль клиента обновлен", "password": password}


# ---- Витрина лендинга (фото магазина и мойки) ------------------------------- #

@router.get("/showcase")
async def admin_showcase(db: AsyncSession = Depends(get_db)):
    photos = await get_showcase_photos(db)
    return [{"slot": slot, "photos": photos.get(slot, [])} for slot in SHOWCASE_SLOTS]


@router.post("/showcase/{slot}")
async def admin_upload_showcase_photo(
    slot: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    try:
        photo = await save_showcase_photo(db, slot, data)
    except ShowcaseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _log_showcase_action(db, "showcase_photo_uploaded", slot, photo["id"])
    return {"slot": slot, **photo}


async def _log_showcase_action(db: AsyncSession, action: str, slot: str, photo_id: str) -> None:
    await log_action(
        db,
        actor_type="admin",
        actor_name=_admin_actor_name(),
        action=action,
        entity_type="showcase",
        details={"slot": slot, "photo": photo_id},
    )
    await db.commit()


@router.delete("/showcase/{slot}/{photo_id}")
async def admin_delete_showcase_photo(slot: str, photo_id: str, db: AsyncSession = Depends(get_db)):
    try:
        await delete_showcase_photo(db, slot, photo_id)
    except ShowcaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await _log_showcase_action(db, "showcase_photo_deleted", slot, photo_id)
    return {"slot": slot, "deleted": photo_id}


@router.delete("/showcase/{slot}")
async def admin_clear_showcase_slot(slot: str, db: AsyncSession = Depends(get_db)):
    try:
        await delete_showcase_photo(db, slot)
    except ShowcaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await _log_showcase_action(db, "showcase_slot_cleared", slot, "all")
    return {"slot": slot, "deleted": "all"}


# ---- Мойка и магазин: прайс-лист мойки, акции, часы, загруженность ----------- #

class WashServiceIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=300)
    duration_minutes: Optional[int] = Field(default=None, ge=1, le=600)
    price: Decimal = Field(ge=0, decimal_places=2)
    sort_order: int = 0
    is_active: bool = True


class ShopPromoIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=300)
    price: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    ends_at: Optional[datetime] = None
    sort_order: int = 0
    is_active: bool = True


class VenueHoursIn(BaseModel):
    shop: Optional[str] = Field(default=None, max_length=40)
    wash: Optional[str] = Field(default=None, max_length=40)


class WashStatusIn(BaseModel):
    status: str
    queue_minutes: Optional[int] = None


def _clean_text(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


def _apply_wash_service(service: WashService, body: WashServiceIn) -> None:
    service.name = body.name.strip()
    service.description = _clean_text(body.description)
    service.duration_minutes = body.duration_minutes
    # Одна цена на услугу (классы машин не используются)
    service.price_sedan = body.price
    service.price_crossover = None
    service.price_suv = None
    service.sort_order = body.sort_order
    service.is_active = body.is_active


def _apply_shop_promo(promo: ShopPromo, body: ShopPromoIn) -> None:
    promo.title = body.title.strip()
    promo.description = _clean_text(body.description)
    promo.price = body.price
    # Время из админки вводится по местному времени АЗС
    promo.ends_at = to_local_datetime(body.ends_at)
    promo.sort_order = body.sort_order
    promo.is_active = body.is_active


@router.get("/venue")
async def admin_venue(db: AsyncSession = Depends(get_db)):
    services = (await db.execute(select(WashService).order_by(WashService.sort_order, WashService.id))).scalars().all()
    promos = (await db.execute(select(ShopPromo).order_by(ShopPromo.sort_order, ShopPromo.id))).scalars().all()
    return {
        "hours": await get_hours(db),
        "wash_status": await get_wash_status(db),
        "booking_enabled": await get_booking_enabled(db),
        "admin_phone": await get_admin_phone(db),
        "admin_messengers": await get_admin_messengers(db),
        "wash_bays": await get_wash_bays(db),
        "wash_bonus": await get_wash_bonus_config(db),
        "wash_services": [wash_service_payload(s) for s in services],
        "shop_promos": [shop_promo_payload(p) for p in promos],
    }


@router.put("/venue/hours")
async def admin_update_venue_hours(body: VenueHoursIn, db: AsyncSession = Depends(get_db)):
    try:
        return await set_hours(db, body.shop, body.wash)
    except VenueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ReferralConfigIn(BaseModel):
    enabled: bool
    referrer_bonus: Decimal = Field(ge=0, decimal_places=2)
    friend_bonus: Decimal = Field(ge=0, decimal_places=2)
    min_purchase: Decimal = Field(ge=0, decimal_places=2)


class BirthdayConfigIn(BaseModel):
    enabled: bool
    bonus: Decimal = Field(ge=0, decimal_places=2)


@router.get("/loyalty")
async def admin_loyalty(db: AsyncSession = Depends(get_db)):
    return {**await get_loyalty_config(db), "stats": await loyalty_stats(db)}


@router.put("/loyalty/referral")
async def admin_update_referral(body: ReferralConfigIn, db: AsyncSession = Depends(get_db)):
    try:
        config = await set_referral_config(
            db, enabled=body.enabled, referrer_bonus=body.referrer_bonus,
            friend_bonus=body.friend_bonus, min_purchase=body.min_purchase,
        )
    except LoyaltyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await log_action(db, actor_type="admin", actor_name=_admin_actor_name(), action="referral_config_updated",
                     entity_type="setting", details=config)
    await db.commit()
    return config


@router.put("/loyalty/birthday")
async def admin_update_birthday(body: BirthdayConfigIn, db: AsyncSession = Depends(get_db)):
    try:
        config = await set_birthday_config(db, enabled=body.enabled, bonus=body.bonus)
    except LoyaltyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await log_action(db, actor_type="admin", actor_name=_admin_actor_name(), action="birthday_config_updated",
                     entity_type="setting", details=config)
    await db.commit()
    return config


class WashBaysIn(BaseModel):
    bays: int = Field(ge=1, le=10)


@router.put("/venue/wash-bays")
async def admin_update_wash_bays(body: WashBaysIn, db: AsyncSession = Depends(get_db)):
    """Сколько машин мойка обслуживает одновременно: столько подтверждённых записей может совпадать по времени."""
    try:
        bays = await set_wash_bays(db, body.bays)
    except BookingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await log_action(
        db, actor_type="admin", actor_name=_admin_actor_name(), action="wash_bays_updated",
        entity_type="setting", details={"bays": bays},
    )
    await db.commit()
    return {"bays": bays}


class WashBonusIn(BaseModel):
    enabled: bool
    mode: str = Field(pattern="^(percent|fixed)$")
    value: Decimal = Field(ge=0, decimal_places=2)


@router.put("/venue/wash-bonus")
async def admin_update_wash_bonus(body: WashBonusIn, db: AsyncSession = Depends(get_db)):
    """Бонусы за мойку: включение, процент от цены или фиксированная сумма."""
    try:
        config = await set_wash_bonus_config(db, body.enabled, body.mode, body.value)
    except WashBonusError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_action(
        db, actor_type="admin", actor_name=_admin_actor_name(), action="wash_bonus_updated",
        entity_type="setting", details=config,
    )
    await db.commit()
    return config


class AdminPhoneIn(BaseModel):
    phone: Optional[str] = Field(default=None, max_length=40)


class AdminMessengersIn(BaseModel):
    whatsapp: Optional[str] = Field(default=None, max_length=40)
    telegram: Optional[str] = Field(default=None, max_length=120)


@router.put("/venue/messengers")
async def admin_update_messengers(body: AdminMessengersIn, db: AsyncSession = Depends(get_db)):
    """WhatsApp и Telegram администратора: кнопки связи в поддержке приложения и на сайте."""
    try:
        saved = await set_admin_messengers(db, body.whatsapp, body.telegram)
    except ContactError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_action(
        db, actor_type="admin", actor_name=_admin_actor_name(), action="admin_messengers_updated",
        entity_type="setting", details=saved,
    )
    await db.commit()
    return saved


@router.put("/venue/phone")
async def admin_update_phone(body: AdminPhoneIn, db: AsyncSession = Depends(get_db)):
    """Телефон администратора: кнопка «Позвонить» в мобильном приложении."""
    try:
        phone = await set_admin_phone(db, body.phone)
    except ContactError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_action(
        db, actor_type="admin", actor_name=_admin_actor_name(), action="admin_phone_updated",
        entity_type="setting", details={"phone": phone},
    )
    await db.commit()
    return {"phone": phone}


class WashBookingToggleIn(BaseModel):
    enabled: bool


@router.put("/venue/booking")
async def admin_toggle_wash_booking(body: WashBookingToggleIn, db: AsyncSession = Depends(get_db)):
    """Запись на мойку из приложения: включает и выключает только администратор."""
    return await set_booking_enabled(db, body.enabled, _admin_actor_name())


WASH_BOOKING_STATUS_LABELS = {
    "pending": "Ждёт ответа",
    "confirmed": "Подтверждена",
    "rejected": "Время занято",
    "cancelled": "Отменена клиентом",
    "done": "Выполнена",
    "expired": "Без ответа",
}


@router.get("/wash-bookings")
async def admin_wash_bookings(
    status: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    q: Optional[str] = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await search_bookings(
            db, status=status or None, date_from=date_from, date_to=date_to, query=q, page=page, page_size=page_size
        )
    except BookingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/wash-bookings/export")
async def admin_wash_bookings_export(
    status: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    q: Optional[str] = Query(None, max_length=100),
    db: AsyncSession = Depends(get_db),
):
    from app.api.reports import _stream_xlsx

    try:
        data = await search_bookings(
            db, status=status or None, date_from=date_from, date_to=date_to, query=q, page=1, page_size=10_000
        )
    except BookingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    columns = ["Дата и время", "Услуга", "Цена", "Бонусы", "Мин", "Статус", "Клиент", "Телефон", "Машина / комментарий",
               "Ответ кассира", "Обработал", "Получена"]
    rows = [
        {
            "Дата и время": item["desired_local"],
            "Услуга": item["service_name"],
            "Цена": float(item["price"]) if item["price"] else None,
            "Бонусы": float(item["bonus_amount"]) if item["bonus_amount"] else None,
            "Мин": item["duration_minutes"],
            "Статус": WASH_BOOKING_STATUS_LABELS.get(item["status"], item["status"]),
            "Клиент": item["client_name"] or "",
            "Телефон": item["client_phone"] or "",
            "Машина / комментарий": item["comment"] or "",
            "Ответ кассира": item["staff_note"] or "",
            "Обработал": item["handled_by"] or "",
            "Получена": item["created_local"] or "",
        }
        for item in data["items"]
    ]
    return _stream_xlsx(rows=rows, filename="wash_bookings.xlsx", sheet_name="Записи на мойку", columns=columns,
                        number_formats={"Цена": "#,##0.00"})


@router.put("/venue/wash-status")
async def admin_update_wash_status(body: WashStatusIn, db: AsyncSession = Depends(get_db)):
    try:
        return await set_wash_status(db, body.status, body.queue_minutes)
    except VenueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/wash-services", status_code=201)
async def admin_create_wash_service(body: WashServiceIn, db: AsyncSession = Depends(get_db)):
    service = WashService()
    _apply_wash_service(service, body)
    db.add(service)
    await db.commit()
    await db.refresh(service)
    return wash_service_payload(service)


@router.put("/wash-services/{service_id}")
async def admin_update_wash_service(service_id: int, body: WashServiceIn, db: AsyncSession = Depends(get_db)):
    service = await db.get(WashService, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="Услуга не найдена")
    _apply_wash_service(service, body)
    await db.commit()
    await db.refresh(service)
    return wash_service_payload(service)


@router.delete("/wash-services/{service_id}", status_code=204)
async def admin_delete_wash_service(service_id: int, db: AsyncSession = Depends(get_db)):
    service = await db.get(WashService, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="Услуга не найдена")
    await db.delete(service)
    await db.commit()


@router.post("/shop-promos", status_code=201)
async def admin_create_shop_promo(body: ShopPromoIn, db: AsyncSession = Depends(get_db)):
    promo = ShopPromo()
    _apply_shop_promo(promo, body)
    db.add(promo)
    await db.commit()
    await db.refresh(promo)
    return shop_promo_payload(promo)


@router.put("/shop-promos/{promo_id}")
async def admin_update_shop_promo(promo_id: int, body: ShopPromoIn, db: AsyncSession = Depends(get_db)):
    promo = await db.get(ShopPromo, promo_id)
    if promo is None:
        raise HTTPException(status_code=404, detail="Акция не найдена")
    _apply_shop_promo(promo, body)
    await db.commit()
    await db.refresh(promo)
    return shop_promo_payload(promo)


@router.delete("/shop-promos/{promo_id}", status_code=204)
async def admin_delete_shop_promo(promo_id: int, db: AsyncSession = Depends(get_db)):
    promo = await db.get(ShopPromo, promo_id)
    if promo is None:
        raise HTTPException(status_code=404, detail="Акция не найдена")
    await db.delete(promo)
    await db.commit()


# ---- Магазин: каталог товаров ------------------------------------------------ #

class ShopEnabledIn(BaseModel):
    enabled: bool


class ShopCategoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    emoji: Optional[str] = Field(default=None, max_length=8)
    sort_order: int = 0
    is_active: bool = True


class ShopProductIn(BaseModel):
    category_id: Optional[int] = None
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=300)
    price: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    old_price: Optional[Decimal] = Field(default=None, ge=0, decimal_places=2)
    external_code: Optional[str] = Field(default=None, max_length=60)
    stock_qty: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    is_hit: bool = False
    is_new: bool = False
    in_stock: bool = True
    is_active: bool = True
    sort_order: int = 0


async def _log_shop(db: AsyncSession, action: str, entity_id: Optional[int] = None, details: Optional[dict] = None) -> None:
    await log_action(db, actor_type="admin", actor_name=_admin_actor_name(), action=action,
                     entity_type="shop", entity_id=entity_id, details=details)
    await db.commit()


def _shop_error(exc: ShopError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/shop")
async def admin_shop(db: AsyncSession = Depends(get_db)):
    return {
        "enabled": await get_shop_enabled(db),
        "bonus_percent": await shop_bonus_percent(db),
        "categories": [category_payload(c) for c in await list_categories(db)],
        "products": [product_payload(p) for p in await list_products(db)],
    }


@router.put("/shop/enabled")
async def admin_shop_enabled(body: ShopEnabledIn, db: AsyncSession = Depends(get_db)):
    enabled = await set_shop_enabled(db, body.enabled)
    await _log_shop(db, "shop_enabled" if enabled else "shop_disabled")
    return {"enabled": enabled}


@router.post("/shop/categories", status_code=201)
async def admin_shop_create_category(body: ShopCategoryIn, db: AsyncSession = Depends(get_db)):
    category = ShopCategory(name=body.name.strip(), emoji=_clean_text(body.emoji), sort_order=body.sort_order, is_active=body.is_active)
    db.add(category)
    await db.commit()
    await _log_shop(db, "shop_category_created", category.id, {"name": category.name})
    return category_payload(category)


@router.put("/shop/categories/{category_id}")
async def admin_shop_update_category(category_id: int, body: ShopCategoryIn, db: AsyncSession = Depends(get_db)):
    try:
        category = await get_category(db, category_id)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    category.name = body.name.strip()
    category.emoji = _clean_text(body.emoji)
    category.sort_order = body.sort_order
    category.is_active = body.is_active
    await db.commit()
    await _log_shop(db, "shop_category_updated", category.id, {"name": category.name})
    return category_payload(category)


@router.delete("/shop/categories/{category_id}")
async def admin_shop_delete_category(category_id: int, db: AsyncSession = Depends(get_db)):
    try:
        category = await get_category(db, category_id)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    # Товары категории остаются — просто без категории
    for product in await list_products(db):
        if product.category_id == category.id:
            product.category_id = None
    name = category.name
    await db.delete(category)
    await db.commit()
    await _log_shop(db, "shop_category_deleted", category_id, {"name": name})
    return {"ok": True}


def _check_old_price(body: ShopProductIn) -> None:
    if body.old_price is not None and (body.price is None or body.old_price <= body.price):
        raise HTTPException(status_code=400, detail="Старая цена должна быть больше текущей")


def _apply_product(product: ShopProduct, body: ShopProductIn) -> None:
    product.category_id = body.category_id
    product.name = body.name.strip()
    product.description = _clean_text(body.description)
    product.price = body.price
    product.old_price = body.old_price
    product.external_code = _clean_text(body.external_code)
    product.stock_qty = body.stock_qty
    product.is_hit = body.is_hit
    product.is_new = body.is_new
    product.in_stock = body.in_stock
    product.is_active = body.is_active
    product.sort_order = body.sort_order


@router.post("/shop/products", status_code=201)
async def admin_shop_create_product(body: ShopProductIn, db: AsyncSession = Depends(get_db)):
    _check_old_price(body)
    try:
        await check_category_exists(db, body.category_id)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    product = ShopProduct(extra_photos=[])
    _apply_product(product, body)
    db.add(product)
    await db.commit()
    await _log_shop(db, "shop_product_created", product.id, {"name": product.name, "price": str(product.price)})
    return product_payload(product)


@router.put("/shop/products/{product_id}")
async def admin_shop_update_product(product_id: int, body: ShopProductIn, db: AsyncSession = Depends(get_db)):
    _check_old_price(body)
    try:
        product = await get_product(db, product_id)
        await check_category_exists(db, body.category_id)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    _apply_product(product, body)
    await db.commit()
    await _log_shop(db, "shop_product_updated", product.id, {"name": product.name, "price": str(product.price)})
    return product_payload(product)


@router.delete("/shop/products/{product_id}")
async def admin_shop_delete_product(product_id: int, db: AsyncSession = Depends(get_db)):
    try:
        product = await get_product(db, product_id)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    name = product.name
    await delete_product(db, product)
    await _log_shop(db, "shop_product_deleted", product_id, {"name": name})
    return {"ok": True}


@router.post("/shop/products/{product_id}/photo")
async def admin_shop_product_photo(product_id: int, file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    try:
        product = await get_product(db, product_id)
        data = await file.read(SHOP_MAX_UPLOAD_BYTES + 1)
        url = await save_product_photo(db, product, data)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    await _log_shop(db, "shop_product_photo_uploaded", product_id)
    return product_payload(product)


@router.delete("/shop/products/{product_id}/photo")
async def admin_shop_product_photo_delete(
    product_id: int, name: Optional[str] = Query(None, max_length=80), db: AsyncSession = Depends(get_db)
):
    try:
        product = await get_product(db, product_id)
        await delete_product_photo(db, product, name)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    await _log_shop(db, "shop_product_photo_deleted", product_id)
    return {"ok": True, **product_payload(product)}


@router.post("/shop/products/{product_id}/photo/cover")
async def admin_shop_product_photo_cover(
    product_id: int, name: str = Query(..., max_length=80), db: AsyncSession = Depends(get_db)
):
    try:
        product = await get_product(db, product_id)
        await make_cover_photo(db, product, name)
    except ShopError as exc:
        raise _shop_error(exc) from exc
    return product_payload(product)


# ---- Магазин: заказы и оплата ------------------------------------------------- #

class PayCardIn(BaseModel):
    bank: Optional[str] = Field(default=None, max_length=40)
    number: str = Field(default="", max_length=40)
    holder: Optional[str] = Field(default=None, max_length=60)


class ShopOrdersConfigIn(BaseModel):
    enabled: bool = False
    delivery_enabled: bool = True
    delivery_min_total: Decimal = Field(default=Decimal("400"), ge=0)
    delivery_fee: Decimal = Field(default=Decimal("0"), ge=0)
    delivery_note: Optional[str] = Field(default=None, max_length=300)
    pickup_pay_on_site: bool = True
    cards: list[PayCardIn] = Field(default_factory=list, max_length=4)


class ShopOrderActionIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=300)


def _order_http_error(exc: OrderError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/shop/orders-config")
async def admin_shop_orders_config(db: AsyncSession = Depends(get_db)):
    return await get_orders_config(db)


@router.put("/shop/orders-config")
async def admin_shop_orders_config_update(body: ShopOrdersConfigIn, db: AsyncSession = Depends(get_db)):
    try:
        config = await set_orders_config(db, body.model_dump())
    except OrderError as exc:
        raise _order_http_error(exc) from exc
    await _log_shop(db, "shop_orders_config_updated", details={
        "enabled": config["enabled"], "delivery_min_total": config["delivery_min_total"], "cards": len(config["cards"])})
    return config


@router.get("/shop/orders")
async def admin_shop_orders(
    status: Optional[str] = Query(None, max_length=20),
    q: Optional[str] = Query(None, max_length=60),
    db: AsyncSession = Depends(get_db),
):
    return {
        "orders": [order_payload(o, for_admin=True) for o in await search_orders(db, status, q)],
        "summary": await orders_summary(db),
    }


@router.get("/shop/orders/summary")
async def admin_shop_orders_summary(db: AsyncSession = Depends(get_db)):
    return await orders_summary(db)


@router.get("/shop/orders/{order_id}/receipt")
async def admin_shop_order_receipt(order_id: int, db: AsyncSession = Depends(get_db)):
    try:
        image = await get_receipt(db, order_id)
    except OrderError as exc:
        raise _order_http_error(exc) from exc
    return Response(content=image, media_type="image/webp", headers={"Cache-Control": "private, no-store"})


@router.post("/shop/orders/{order_id}/{action}")
async def admin_shop_order_action(order_id: int, action: str, body: ShopOrderActionIn, db: AsyncSession = Depends(get_db)):
    try:
        order = await admin_order_update(db, order_id, action, _admin_actor_name(), body.note)
    except OrderError as exc:
        raise _order_http_error(exc) from exc
    return order_payload(order, for_admin=True)


# ---- Хранилище: занятое место и автоматическая уборка ------------------------- #

class StorageSettingsIn(BaseModel):
    action_log_days: int


@router.get("/storage")
async def admin_storage(db: AsyncSession = Depends(get_db)):
    from app.services.maintenance import storage_report

    return await storage_report(db)


@router.put("/storage/settings")
async def admin_storage_settings(body: StorageSettingsIn, db: AsyncSession = Depends(get_db)):
    from app.services.maintenance import set_action_log_days, storage_report

    try:
        await set_action_log_days(db, body.action_log_days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_action(db, actor_type="admin", actor_name=_admin_actor_name(), action="storage_settings_updated",
                     entity_type="storage", details={"action_log_days": body.action_log_days})
    await db.commit()
    return await storage_report(db)


@router.post("/storage/cleanup")
async def admin_storage_cleanup(db: AsyncSession = Depends(get_db)):
    from app.services.maintenance import run_maintenance, storage_report

    report = await run_maintenance(db)
    await log_action(db, actor_type="admin", actor_name=_admin_actor_name(), action="storage_cleanup",
                     entity_type="storage", details=report)
    await db.commit()
    return {"removed": report, **await storage_report(db)}


# ---- Отчёт магазина ------------------------------------------------------------- #

def _report_period(date_from: Optional[date], date_to: Optional[date]) -> tuple[date, date]:
    from app.utils.datetime import local_today

    date_to = date_to or local_today()
    date_from = date_from or date_to.replace(day=1)
    if date_from > date_to:
        raise HTTPException(status_code=400, detail="Дата «с» позже даты «по»")
    if (date_to - date_from).days > 366:
        raise HTTPException(status_code=400, detail="Период — не больше года")
    return date_from, date_to


@router.get("/shop/report")
async def admin_shop_report(date_from: Optional[date] = None, date_to: Optional[date] = None, db: AsyncSession = Depends(get_db)):
    from app.services.shop_orders import shop_report

    return await shop_report(db, *_report_period(date_from, date_to))


@router.get("/shop/report/export")
async def admin_shop_report_export(
    kind: str = Query("orders", pattern="^(orders|products)$"),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    db: AsyncSession = Depends(get_db),
):
    from app.api.reports import _stream_xlsx
    from app.services.shop_orders import DELIVERY_LABELS, PAYMENT_LABELS, STATUS_LABELS, orders_in_period, shop_report
    from app.utils.datetime import format_local_datetime

    start, end = _report_period(date_from, date_to)
    suffix = f"{start:%Y-%m-%d}_{end:%Y-%m-%d}"
    if kind == "products":
        report = await shop_report(db, start, end)
        columns = ["Товар", "Продано, шт.", "Сумма"]
        rows = [{"Товар": r["name"], "Продано, шт.": r["quantity"], "Сумма": float(r["revenue"])} for r in report["top_products"]]
        return _stream_xlsx(rows=rows, filename=f"shop_products_{suffix}.xlsx", sheet_name="Товары", columns=columns,
                            number_formats={"Сумма": "#,##0.00"})
    orders = await orders_in_period(db, start, end)
    columns = ["№", "Дата", "Статус", "Клиент", "Телефон", "Получение", "Адрес", "Оплата", "Оплачено", "Товары",
               "Сумма товаров", "Доставка", "Итого", "Бонусы", "Комментарий", "Обработал"]
    rows = []
    for o in orders:
        client = o.client
        rows.append({
            "№": o.id,
            "Дата": format_local_datetime(o.created_at),
            "Статус": STATUS_LABELS.get(o.status, o.status),
            "Клиент": " ".join(x for x in [getattr(client, "first_name", None), getattr(client, "last_name", None)] if x),
            "Телефон": o.phone,
            "Получение": DELIVERY_LABELS.get(o.delivery_method, o.delivery_method),
            "Адрес": o.address or "",
            "Оплата": PAYMENT_LABELS.get(o.payment_method, o.payment_method),
            "Оплачено": format_local_datetime(o.paid_at) if o.paid_at else "",
            "Товары": ", ".join(f"{i.name} × {i.quantity}" for i in o.items),
            "Сумма товаров": float(o.subtotal),
            "Доставка": float(o.delivery_fee or 0),
            "Итого": float(o.total),
            "Бонусы": float(o.bonus_amount) if o.bonus_amount else None,
            "Комментарий": o.comment or "",
            "Обработал": o.handled_by or "",
        })
    money = "#,##0.00"
    return _stream_xlsx(rows=rows, filename=f"shop_orders_{suffix}.xlsx", sheet_name="Заказы магазина", columns=columns,
                        number_formats={"Сумма товаров": money, "Доставка": money, "Итого": money, "Бонусы": money})


# ---- Импорт товаров из 1С (Excel) ------------------------------------------------ #

@router.post("/shop/import")
async def admin_shop_import(
    file: UploadFile = File(...),
    apply: bool = Query(False),
    update_prices: bool = Query(True),
    update_stock: bool = Query(True),
    create_new: bool = Query(True),
    new_hidden: bool = Query(True),
    create_categories: bool = Query(True),
    db: AsyncSession = Depends(get_db),
):
    """apply=false — только показать, что изменится; apply=true — сохранить."""
    from app.services.shop_import import MAX_FILE_BYTES, ImportError_, ImportOptions, import_products

    data = await file.read(MAX_FILE_BYTES + 1)
    options = ImportOptions(update_prices=update_prices, update_stock=update_stock, create_new=create_new,
                            new_hidden=new_hidden, create_categories=create_categories)
    try:
        result = await import_products(db, data, file.filename or "", options, apply)
    except ImportError_ as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if apply:
        await _log_shop(db, "shop_import_1c", details={"file": (file.filename or "")[:100], **result["counts"]})
    return {"applied": apply, **result}
