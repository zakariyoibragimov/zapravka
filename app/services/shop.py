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

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AccrualRule, AccrualType, Location, ShopCategory, ShopProduct, ShopProductPhoto
from app.services.app_settings import get_setting, set_setting
from app.services.showcase import MAX_UPLOAD_BYTES, ShowcaseError, _normalize_image
from app.utils.datetime import local_today

SHOP_ENABLED_KEY = "shop_catalog_enabled"
URL_PREFIX = "/uploads/shop"
MAX_PRODUCT_PHOTOS = 8
SHOP_PAGE_SIZE = 24
THUMB_SIDE_PX = 480
THUMB_QUALITY = 80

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


def _photo_names(product: ShopProduct) -> list[str]:
    return ([product.photo] if product.photo else []) + [x.filename for x in product.extra_photos]


def thumb_name(filename: str) -> str:
    """Миниатюра лежит рядом с фото: product-5-abc.webp -> product-5-abc_thumb.webp."""
    return f"{filename.rsplit('.', 1)[0]}_thumb.webp"


def _thumb_url(filename: Optional[str]) -> Optional[str]:
    """Миниатюра, если есть файл; у фото, загруженных до миниатюр, — полный размер."""
    if not filename:
        return None
    if (shop_dir() / thumb_name(filename)).is_file():
        return f"{URL_PREFIX}/{thumb_name(filename)}"
    return f"{URL_PREFIX}/{filename}"


def product_payload(product: ShopProduct) -> dict[str, Any]:
    names = _photo_names(product)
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
        "thumb_url": _thumb_url(product.photo),
        "photos": [{"name": n, "url": f"{URL_PREFIX}/{n}"} for n in names],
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
        (shop_dir() / thumb_name(name)).unlink(missing_ok=True)


def with_thumbs(names: set[str]) -> set[str]:
    """Имена фото вместе с их миниатюрами — чтобы очистка не удалила миниатюры используемых фото."""
    return names | {thumb_name(n) for n in names}


def _make_product_images(data: bytes) -> tuple[bytes, bytes]:
    return _normalize_image(data), _normalize_image(data, THUMB_SIDE_PX, THUMB_QUALITY)


async def save_product_photo(session: AsyncSession, product: ShopProduct, data: bytes) -> str:
    """Фото товара: проверяется, уменьшается, сохраняется в WebP без метаданных. Первое становится главным."""
    if len(_photo_names(product)) >= MAX_PRODUCT_PHOTOS:
        raise ShopError(f"Не больше {MAX_PRODUCT_PHOTOS} фото у товара")
    try:
        webp, thumb = await asyncio.to_thread(_make_product_images, data)
    except ShowcaseError as exc:
        raise ShopError(str(exc)) from exc
    filename = f"product-{product.id}-{uuid.uuid4().hex[:10]}.webp"
    (shop_dir() / filename).write_bytes(webp)
    (shop_dir() / thumb_name(filename)).write_bytes(thumb)
    if product.photo:
        product.extra_photos.append(ShopProductPhoto(filename=filename))
    else:
        product.photo = filename
    await session.commit()
    return f"{URL_PREFIX}/{filename}"


async def delete_product_photo(session: AsyncSession, product: ShopProduct, filename: Optional[str] = None) -> None:
    """Без имени удаляется главное фото; следующее по порядку становится главным."""
    filename = filename or product.photo
    if not filename:
        return
    if filename == product.photo:
        nxt = product.extra_photos[0] if product.extra_photos else None
        product.photo = nxt.filename if nxt else None
        if nxt:
            product.extra_photos.remove(nxt)
    else:
        extra = next((x for x in product.extra_photos if x.filename == filename), None)
        if extra is None:
            raise ShopError("Фото не найдено", 404)
        product.extra_photos.remove(extra)
    await session.commit()
    _remove_photo_file(filename)


async def make_cover_photo(session: AsyncSession, product: ShopProduct, filename: str) -> None:
    if filename == product.photo:
        return
    extra = next((x for x in product.extra_photos if x.filename == filename), None)
    if extra is None:
        raise ShopError("Фото не найдено", 404)
    old = product.photo
    product.photo = filename
    if old:
        extra.filename = old
    else:
        product.extra_photos.remove(extra)
    await session.commit()


async def delete_product(session: AsyncSession, product: ShopProduct) -> None:
    names = _photo_names(product)
    await session.delete(product)
    await session.commit()
    for name in names:
        _remove_photo_file(name)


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


PUBLIC_PRODUCT_FIELDS = ("id", "category_id", "name", "description", "price", "old_price", "photo_url", "thumb_url", "is_hit", "is_new", "in_stock", "stock_qty")


def _public_product_item(product: ShopProduct) -> dict[str, Any]:
    payload = product_payload(product)
    item = {k: v for k, v in payload.items() if k in PUBLIC_PRODUCT_FIELDS}
    item["photos"] = [x["url"] for x in payload["photos"]]
    return item


def _public_product_conditions(active_category_ids: set[int]) -> list[Any]:
    return [
        ShopProduct.is_active.is_(True),
        or_(ShopProduct.category_id.is_(None), ShopProduct.category_id.in_(active_category_ids)),
    ]


async def public_catalog(session: AsyncSession, page: int = 1) -> Optional[dict[str, Any]]:
    """Каталог для сайта и приложения, страница за страницей. Только если раздел включён; скрытые товары и категории не попадают."""
    if not await get_shop_enabled(session):
        return None
    categories = await list_categories(session, only_active=True)
    conditions = _public_product_conditions({c.id for c in categories})
    total = (await session.execute(select(func.count()).select_from(ShopProduct).where(*conditions))).scalar_one()
    stmt = (
        select(ShopProduct)
        .where(*conditions)
        .order_by(ShopProduct.sort_order, ShopProduct.id)
        .offset((page - 1) * SHOP_PAGE_SIZE)
        .limit(SHOP_PAGE_SIZE)
    )
    products = (await session.execute(stmt)).scalars().all()
    used_ids = (await session.execute(select(ShopProduct.category_id).where(*conditions).distinct())).scalars().all()
    return {
        "categories": [{k: v for k, v in category_payload(c).items() if k in ("id", "name", "emoji")} for c in categories],
        "category_ids": sorted({cid for cid in used_ids if cid is not None}),
        "products": [_public_product_item(p) for p in products],
        "page": page,
        "page_size": SHOP_PAGE_SIZE,
        "total": total,
        "has_more": page * SHOP_PAGE_SIZE < total,
        "bonus_percent": await shop_bonus_percent(session),
    }


async def public_product_item(session: AsyncSession, product_id: int) -> Optional[dict[str, Any]]:
    """Один публичный товар (для ссылки на товар), независимо от страницы каталога."""
    if not await get_shop_enabled(session):
        return None
    categories = await list_categories(session, only_active=True)
    conditions = _public_product_conditions({c.id for c in categories})
    product = (await session.execute(select(ShopProduct).where(ShopProduct.id == product_id, *conditions))).scalar_one_or_none()
    return _public_product_item(product) if product else None
