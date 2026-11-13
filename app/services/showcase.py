"""Витрина лендинга: фото магазина и автомойки, которые загружает администратор.

Фото хранятся файлами в UPLOAD_DIR/showcase, а какое фото стоит в каком слоте —
в app_settings (ключ showcase_photo:<slot>). Пока фото нет, лендинг показывает иллюстрацию.
"""
from __future__ import annotations

import asyncio
import io
import json
import uuid
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AppSetting
from app.services.app_settings import ensure_app_settings_table, get_setting, get_settings, set_setting

SHOWCASE_SLOTS = ("drinks", "coffee", "snacks", "auto", "wash", "hero")
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_SIDE_PX = 1920
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
URL_PREFIX = "/uploads/showcase"
WEBP_QUALITY = 85


class ShowcaseError(ValueError):
    pass


def showcase_dir() -> Path:
    path = Path(settings.UPLOAD_DIR) / "showcase"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _setting_key(slot: str) -> str:
    return f"showcase_photo:{slot}"


def _check_slot(slot: str) -> None:
    if slot not in SHOWCASE_SLOTS:
        raise ShowcaseError("Неизвестный раздел витрины")


MAX_PHOTOS_PER_SLOT = 8


async def _slot_files(session: AsyncSession, slot: str) -> list[str]:
    return _parse_files(await get_setting(session, _setting_key(slot)))


def _parse_files(raw: Optional[str]) -> list[str]:
    """Имена файлов слота. Раньше хранилось одно имя строкой — читаем и такой формат."""
    if not raw:
        return []
    if raw.startswith("["):
        try:
            files = json.loads(raw)
        except ValueError:
            return []
        return [name for name in files if isinstance(name, str)]
    return [raw]


async def _save_slot_files(session: AsyncSession, slot: str, files: list[str]) -> None:
    await set_setting(session, _setting_key(slot), json.dumps(files))


async def get_showcase_photos(session: AsyncSession) -> dict[str, list[dict[str, str]]]:
    """{slot: [{"id": имя файла, "url": адрес}]} — только реально существующие файлы."""
    photos: dict[str, list[dict[str, str]]] = {}
    stored = await get_settings(session, [_setting_key(slot) for slot in SHOWCASE_SLOTS])
    for slot in SHOWCASE_SLOTS:
        items = [
            {"id": name, "url": f"{URL_PREFIX}/{name}"}
            for name in _parse_files(stored.get(_setting_key(slot)))
            if (showcase_dir() / name).is_file()
        ]
        if items:
            photos[slot] = items
    return photos


def _normalize_image(data: bytes, max_side: int = MAX_SIDE_PX, quality: int = WEBP_QUALITY) -> bytes:
    """Проверяет, что это картинка, уменьшает и пересохраняет в WebP без метаданных (EXIF/GPS)."""
    if not data:
        raise ShowcaseError("Файл пустой")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ShowcaseError("Фото больше 8 МБ")
    try:
        image = Image.open(io.BytesIO(data))
        image_format = image.format
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ShowcaseError("Это не изображение") from exc
    if image_format not in ALLOWED_FORMATS:
        raise ShowcaseError("Поддерживаются JPG, PNG и WebP")
    image = ImageOps.exif_transpose(image)
    image.thumbnail((max_side, max_side))
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGB")
    out = io.BytesIO()
    image.save(out, format="WEBP", quality=quality, method=4)
    return out.getvalue()


async def save_showcase_photo(session: AsyncSession, slot: str, data: bytes) -> dict[str, str]:
    """Добавляет фото в слот (до MAX_PHOTOS_PER_SLOT штук)."""
    _check_slot(slot)
    files = await _slot_files(session, slot)
    if len(files) >= MAX_PHOTOS_PER_SLOT:
        raise ShowcaseError(f"В разделе уже {MAX_PHOTOS_PER_SLOT} фото — удалите лишнее")
    # Декодирование/сжатие PIL — тяжёлая CPU-работа: не блокируем event loop
    webp = await asyncio.to_thread(_normalize_image, data)
    filename = f"{slot}-{uuid.uuid4().hex[:12]}.webp"
    (showcase_dir() / filename).write_bytes(webp)
    await _save_slot_files(session, slot, files + [filename])
    await session.commit()
    return {"id": filename, "url": f"{URL_PREFIX}/{filename}"}


async def delete_showcase_photo(session: AsyncSession, slot: str, photo_id: Optional[str] = None) -> None:
    """Удаляет одно фото слота (photo_id) или все фото слота."""
    _check_slot(slot)
    files = await _slot_files(session, slot)
    if photo_id is not None and photo_id not in files:
        raise ShowcaseError("Фото не найдено")
    to_remove = [photo_id] if photo_id is not None else files
    remaining = [name for name in files if name not in to_remove]
    if remaining:
        await _save_slot_files(session, slot, remaining)
    else:
        await ensure_app_settings_table(session)
        await session.execute(delete(AppSetting).where(AppSetting.key == _setting_key(slot)))
    await session.commit()
    for name in to_remove:
        (showcase_dir() / name).unlink(missing_ok=True)


# ---- Подписи авторов для фото со свободной лицензией (временные фото из Wikimedia Commons) ----
CREDITS_FILE = "credits.json"


def _credits_path() -> Path:
    return showcase_dir() / CREDITS_FILE


def _read_credits() -> dict[str, dict[str, str]]:
    try:
        return json.loads(_credits_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_photo_credit(photo_id: str, author: str, license_name: str, url: str) -> None:
    """Запоминает автора и лицензию фото (лицензия CC BY требует подписи)."""
    credits = _read_credits()
    credits[photo_id] = {"author": author, "license": license_name, "url": url}
    _credits_path().write_text(json.dumps(credits, ensure_ascii=False, indent=1), encoding="utf-8")


def get_photo_credits(photos: dict[str, list[dict[str, str]]]) -> list[dict[str, str]]:
    """Подписи только для фото, которые сейчас стоят на витрине: удалили фото — пропала подпись."""
    credits = _read_credits()
    current = [item["id"] for items in photos.values() for item in items]
    return [credits[photo_id] for photo_id in current if photo_id in credits]
