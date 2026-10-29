"""Контакты администратора (Telegram, WhatsApp, почта, телефон) для сайта и мобильного приложения."""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.app_settings import get_setting, set_setting

ADMIN_PHONE_KEY = "admin_phone"


class ContactError(ValueError):
    pass


def normalize_admin_phone(value: Optional[str]) -> str:
    """«+992 90 123-45-67» → «+992901234567»; пусто — телефон не показывается."""
    text = (value or "").strip()
    if not text:
        return ""
    digits = "".join(ch for ch in text if ch.isdigit())
    if not 7 <= len(digits) <= 15 or any(ch not in "+0123456789 ()-" for ch in text):
        raise ContactError("Телефон: укажите номер в международном формате, например +992 90 123 45 67")
    return f"+{digits}"


async def get_admin_phone(session: AsyncSession) -> str:
    """Телефон из админки, иначе из настроек сервера (ADMIN_PHONE)."""
    stored = await get_setting(session, ADMIN_PHONE_KEY)
    if stored is not None:
        return stored
    try:
        return normalize_admin_phone(settings.ADMIN_PHONE)
    except ContactError:
        return ""


async def set_admin_phone(session: AsyncSession, value: Optional[str]) -> str:
    phone = normalize_admin_phone(value)
    await set_setting(session, ADMIN_PHONE_KEY, phone)
    await session.commit()
    return phone


def admin_contacts(phone: Optional[str] = None) -> dict:
    """Ссылки на связь с администратором: Telegram, WhatsApp, почта и телефон для звонка."""
    contacts = {}
    telegram = settings.ADMIN_TELEGRAM.strip()
    if telegram:
        if telegram.startswith("http"):
            contacts["telegram"] = telegram
        elif telegram.lstrip("+").isdigit():
            contacts["telegram"] = f"https://t.me/+{telegram.lstrip('+')}"
        else:
            contacts["telegram"] = f"https://t.me/{telegram.lstrip('@')}"
    whatsapp = "".join(ch for ch in settings.ADMIN_WHATSAPP if ch.isdigit())
    if whatsapp:
        contacts["whatsapp"] = f"https://wa.me/{whatsapp}?" + urlencode({"text": "Здравствуйте! Вопрос по RAVIL"})
    email = (settings.ADMIN_EMAIL or settings.SUPPORT_EMAIL).strip()
    if email:
        contacts["email"] = email
    if phone:
        contacts["phone"] = phone
    return contacts
