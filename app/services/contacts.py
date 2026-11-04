"""Контакты администратора (Telegram, WhatsApp, почта, телефон) для сайта и мобильного приложения."""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.app_settings import get_setting, set_setting

ADMIN_PHONE_KEY = "admin_phone"
ADMIN_WHATSAPP_KEY = "admin_whatsapp"
ADMIN_TELEGRAM_KEY = "admin_telegram"


class ContactError(ValueError):
    pass


def normalize_telegram(value: Optional[str]) -> str:
    """@username, t.me-ссылка или номер телефона; пусто — Telegram не показывается."""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) > 120 or any(ch.isspace() for ch in text):
        raise ContactError("Telegram: укажите @username, ссылку t.me или номер телефона без пробелов")
    return text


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


async def set_admin_messengers(session: AsyncSession, whatsapp: Optional[str], telegram: Optional[str]) -> dict:
    wa = normalize_admin_phone(whatsapp)
    tg = normalize_telegram(telegram)
    await set_setting(session, ADMIN_WHATSAPP_KEY, wa)
    await set_setting(session, ADMIN_TELEGRAM_KEY, tg)
    await session.commit()
    return {"whatsapp": wa, "telegram": tg}


async def get_admin_messengers(session: AsyncSession) -> dict:
    """WhatsApp и Telegram из админки; если в админке не задано — из настроек сервера."""
    whatsapp = await get_setting(session, ADMIN_WHATSAPP_KEY)
    telegram = await get_setting(session, ADMIN_TELEGRAM_KEY)
    if whatsapp is None:
        whatsapp = settings.ADMIN_WHATSAPP
    if telegram is None:
        telegram = settings.ADMIN_TELEGRAM
    return {"whatsapp": whatsapp or "", "telegram": telegram or ""}


async def load_admin_contacts(session: AsyncSession) -> dict:
    messengers = await get_admin_messengers(session)
    return admin_contacts(await get_admin_phone(session), whatsapp=messengers["whatsapp"], telegram=messengers["telegram"])


def admin_contacts(phone: Optional[str] = None, whatsapp: Optional[str] = None, telegram: Optional[str] = None) -> dict:
    """Ссылки на связь с администратором: Telegram, WhatsApp, почта и телефон для звонка."""
    contacts = {}
    telegram = (telegram if telegram is not None else settings.ADMIN_TELEGRAM).strip()
    if telegram:
        if telegram.startswith("http"):
            contacts["telegram"] = telegram
        elif telegram.lstrip("+").isdigit():
            contacts["telegram"] = f"https://t.me/+{telegram.lstrip('+')}"
        else:
            contacts["telegram"] = f"https://t.me/{telegram.lstrip('@')}"
    digits = "".join(ch for ch in (whatsapp if whatsapp is not None else settings.ADMIN_WHATSAPP) if ch.isdigit())
    if digits:
        contacts["whatsapp"] = f"https://wa.me/{digits}?" + urlencode({"text": "Здравствуйте! Вопрос по RAVIL"})
    email = (settings.ADMIN_EMAIL or settings.SUPPORT_EMAIL).strip()
    if email:
        contacts["email"] = email
    if phone:
        contacts["phone"] = phone
    return contacts
