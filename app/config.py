from __future__ import annotations

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

WEAK_SECRETS = {"", "change-me", "changeme", "secret", "admin", "password", "123456"}
MIN_SECRET_KEY_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_ENV: str = "development"
    DEBUG: bool = True

    DATABASE_URL: str = "postgresql+asyncpg://azs:azs_pass@localhost:5432/azs_bonus"
    SYNC_DATABASE_URL: str = "postgresql+psycopg://azs:azs_pass@localhost:5432/azs_bonus"

    REDIS_URL: str = "redis://localhost:6379/0"

    SECRET_KEY: str = "change-me"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    # Admin (simple HTTP Basic)
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "change-me"

    SMS_PROVIDER: str = "stub"
    SMS_PROVIDER_API_KEY: str = ""
    SMS_PROVIDER_SENDER: str = ""
    SMS_PROVIDER_INTERNATIONAL_SENDER: str = ""
    SMS_PROVIDER_URL: str = "https://sms.ru/sms/send"
    SMS_PROVIDER_SMS_RU_URL: str = ""
    SMS_PROVIDER_BYTEHAND_URL: str = ""
    SMS_PROVIDER_SMSC_URL: str = ""
    # Через запятую: например "bytehand" или "sms_ru,smsc"
    SMS_PROVIDER_FALLBACK: str = ""
    # Telegram Gateway (https://gateway.telegram.org): SMS_PROVIDER=telegram
    TELEGRAM_GATEWAY_TOKEN: str = ""
    TELEGRAM_GATEWAY_URL: str = "https://gatewayapi.telegram.org/sendVerificationMessage"
    SMS_STUB_EXPOSE_CODE: bool = False
    SMS_CODE_TTL_SECONDS: int = 300
    SMS_RESEND_INTERVAL_SECONDS: int = 60
    SMS_CODE_LENGTH: int = 4
    MOBILE_AUTH_USE_TEST_CODE: bool = False
    MOBILE_AUTH_MAX_CODE_ATTEMPTS: int = 2
    # true: приложение отправляет код через SMS_PROVIDER (Telegram/SMS),
    # false: первый код показывается в приложении, повторный выдает кассир
    MOBILE_AUTH_SEND_CODE: bool = False

    ANDROID_APP_PACKAGE: str = "com.azsbonus.app"
    ANDROID_SHA256_CERT_FINGERPRINTS: str = ""
    PUBLIC_APP_URL: str = "http://localhost:8000"
    # Ссылка на приложение в Google Play для лендинга; пусто — показываем «Скоро в Google Play»
    GOOGLE_PLAY_URL: str = ""
    SUPPORT_EMAIL: str = "remix_993@mail.ru"
    # Загруженные администратором файлы (фото витрины). В Docker — отдельный том, чтобы не терялись при пересборке
    UPLOAD_DIR: str = "data/uploads"
    # Контакты администратора на лендинге (кнопки с логотипами; пустое значение — кнопка скрыта)
    ADMIN_TELEGRAM: str = ""   # @username, номер телефона или ссылка t.me
    ADMIN_WHATSAPP: str = ""   # номер телефона в международном формате, например +992901234567
    ADMIN_EMAIL: str = ""      # адрес Gmail; пусто — используется SUPPORT_EMAIL
    ADMIN_PHONE: str = ""      # телефон для звонков; администратор может задать его и в админке
    # Сколько машин мойка обслуживает одновременно: столько подтверждённых заявок может пересекаться по времени
    WASH_BAYS: int = 1
    # Срок хранения журнала действий по умолчанию, дней (0 — 1 год). Администратор меняет его в «Хранилище»
    ACTION_LOG_RETENTION_DAYS: int = 0
    # Комментарии к завершённым заявкам на мойку (машина, госномер) стираются через N дней (0 — не стирать)
    WASH_COMMENT_RETENTION_DAYS: int = 365
    APP_TIMEZONE: str = "Asia/Dushanbe"
    # Валюта по умолчанию (TJS, RUB, USD); администратор может сменить её в админке
    DEFAULT_CURRENCY: str = "TJS"

    MAX_REDEMPTION_PERCENT: int = 100
    BONUS_EXPIRY_MONTHS: int = 12

    @model_validator(mode="after")
    def _check_production_secrets(self) -> "Settings":
        if self.APP_ENV.strip().lower() not in {"production", "prod"}:
            return self

        problems = []
        if self.SECRET_KEY.strip().lower() in WEAK_SECRETS or len(self.SECRET_KEY) < MIN_SECRET_KEY_LENGTH:
            problems.append(f"SECRET_KEY должен быть случайной строкой не короче {MIN_SECRET_KEY_LENGTH} символов")
        if self.ADMIN_PASSWORD.strip().lower() in WEAK_SECRETS:
            problems.append("ADMIN_PASSWORD не задан или слишком простой")
        if self.MOBILE_AUTH_USE_TEST_CODE:
            problems.append("MOBILE_AUTH_USE_TEST_CODE должен быть false")
        if self.SMS_STUB_EXPOSE_CODE:
            problems.append("SMS_STUB_EXPOSE_CODE должен быть false")
        if self.MOBILE_AUTH_SEND_CODE and self.SMS_PROVIDER.strip().lower() in {"", "stub"}:
            problems.append("MOBILE_AUTH_SEND_CODE=true требует настоящий SMS_PROVIDER")
        if problems:
            raise ValueError("Небезопасная конфигурация для production: " + "; ".join(problems))
        return self


settings = Settings()
