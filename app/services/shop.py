"""Каталог магазина: категории и товары с ценами и фото. Ведёт только администратор.

Раздел «Магазин» на сайте и в приложении включается переключателем (по умолчанию выключен),
чтобы администратор сначала наполнил каталог. Фото товаров хранятся в UPLOAD_DIR/shop.
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AccrualRule, AccrualType, Location, ShopCategory, ShopProduct
from app.services.app_settings import get_setting, set_setting
from app.services.showcase import MAX_UPLOAD_BYTES, ShowcaseError, _normalize_image
from app.utils.datetime import local_today

SHOP_ENABLED_KEY = "shop_catalog_enabled"
URL_PREFIX = "/uploads/shop"

__all__ = ["MAX_UPLOAD_BYTES", "ShopError"]


class ShopError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def shop_dir() -> Path:
    path = Path(settings.UPLOAD_DIR) / "shop"
    path.mkdir(parents=True, exist_ok=True)
    return path


async def get_shop_enabled(session: AsyncSession) -> bool:
    return (await get_setting(session, SHOP_ENABLED_KEY)) == "1"


async def set_shop_enabled(session: AsyncSession, enabled: bool) -> bool:
    await set_setting(session, SHOP_ENABLED_KEY, "1" if enabled else "0")
    await session.commit()
    return enabled


def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else f"{value:.2f}"


def category_payload(category: ShopCategory) -> dict[str, Any]:
    return {
        "id": category.id,
        "name": category.name,
        "emoji": category.emoji,
        "sort_order": category.sort_order,
        "is_active": category.is_active,
    }


def product_payload(product: ShopProduct) -> dict[str, Any]:
    return {
        "id": product.id,
        "category_id": product.category_id,
        "name": product.name,
        "description": product.description,
        "price": _money(product.price),
        "old_price": _money(product.old_price),
        "external_code": product.external_code,
        "stock_qty": product.stock_qty,
        "photo_url": f"{URL_PREFIX}/{product.photo}" if product.photo else None,
        "is_hit": product.is_hit,
        "is_new": product.is_new,
        "in_stock": product.in_stock,
        "is_active": product.is_active,
        "sort_order": product.sort_order,
    }


async def list_categories(session: AsyncSession, only_active: bool = False) -> list[ShopCategory]:
    stmt = select(ShopCategory).order_by(ShopCategory.sort_order, ShopCategory.id)
    if only_active:
        stmt = stmt.where(ShopCategory.is_active.is_(True))
    return list((await session.execute(stmt)).scalars().all())


async def list_products(session: AsyncSession, only_active: bool = False) -> list[ShopProduct]:
    stmt = select(ShopProduct).order_by(ShopProduct.sort_order, ShopProduct.id)
    if only_active:
        stmt = stmt.where(ShopProduct.is_active.is_(True))
    return list((await session.execute(stmt)).scalars().all())


async def get_category(session: AsyncSession, category_id: int) -> ShopCategory:
    category = await session.get(ShopCategory, category_id)
    if category is None:
        raise ShopError("Категория не найдена", 404)
    return category


async def get_product(session: AsyncSession, product_id: int) -> ShopProduct:
    product = await session.get(ShopProduct, product_id)
    if product is None:
        raise ShopError("Товар не найден", 404)
    return product


async def check_category_exists(session: AsyncSession, category_id: Optional[int]) -> None:
    if category_id is not None:
        await get_category(session, category_id)


def _remove_photo_file(name: Optional[str]) -> None:
    if name and "/" not in name and "\\" not in name:
        (shop_dir() / name).unlink(missing_ok=True)


async def save_product_photo(session: AsyncSession, product: ShopProduct, data: bytes) -> str:
    """Фото товара: проверяется, уменьшается, сохраняется в WebP без метаданных. Старое фото удаляется."""
    try:
        webp = await asyncio.to_thread(_normalize_image, data)
    except ShowcaseError as exc:
        raise ShopError(str(exc)) from exc
    filename = f"product-{product.id}-{uuid.uuid4().hex[:10]}.webp"
    (shop_dir() / filename).write_bytes(webp)
    old = product.photo
    product.photo = filename
    await session.commit()
    _remove_photo_file(old)
    return f"{URL_PREFIX}/{filename}"


async def delete_product_photo(session: AsyncSession, product: ShopProduct) -> None:
    old = product.photo
    product.photo = None
    await session.commit()
    _remove_photo_file(old)


async def delete_product(session: AsyncSession, product: ShopProduct) -> None:
    photo = product.photo
    await session.delete(product)
    await session.commit()
    _remove_photo_file(photo)


async def shop_bonus_percent(session: AsyncSession) -> Optional[str]:
    """Сколько процентов бонусами начисляется за покупки в магазине (по действующим правилам)."""
    today = local_today()
    rules = (
        await session.execute(
            select(AccrualRule)
            .where(AccrualRule.location == Location.base)
            .where(AccrualRule.accrual_type == AccrualType.percent)
            .where(AccrualRule.active_from <= today)
            .where((AccrualRule.active_to.is_(None)) | (AccrualRule.active_to >= today))
        )
    ).scalars().all()
    if not rules:
        return None
    return f"{max(float(r.accrual_value) for r in rules):g}"


async def public_catalog(session: AsyncSession) -> Optional[dict[str, Any]]:
    """Каталог для сайта и приложения: только если раздел включён; скрытые товары и категории не попадают."""
    if not await get_shop_enabled(session):
        return None
    categories = await list_categories(session, only_active=True)
    active_ids = {c.id for c in categories}
    products = [
        p for p in await list_products(session, only_active=True)
        if p.category_id is None or p.category_id in active_ids
    ]
    public_fields = ("id", "category_id", "name", "description", "price", "old_price", "photo_url", "is_hit", "is_new", "in_stock")
    return {
        "categories": [{k: v for k, v in category_payload(c).items() if k in ("id", "name", "emoji")} for c in categories],
        "products": [{k: v for k, v in product_payload(p).items() if k in public_fields} for p in products],
        "bonus_percent": await shop_bonus_percent(session),
    }
