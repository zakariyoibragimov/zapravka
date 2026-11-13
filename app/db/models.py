from __future__ import annotations

import enum
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    Index,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class ClientLevel(str, enum.Enum):
    bronze = "bronze"
    silver = "silver"
    gold = "gold"


class TransactionType(str, enum.Enum):
    accrual = "accrual"
    redemption = "redemption"


class Location(str, enum.Enum):
    fuel = "fuel"
    base = "base"
    wash = "wash"
    promo = "promo"  # бонусы по акциям: «Приведи друга», день рождения


class AccrualType(str, enum.Enum):
    percent = "percent"
    bonus_per_liter = "bonus_per_liter"
    fixed = "fixed"


# --------------------------------------------------------------------------- #
#  Client
# --------------------------------------------------------------------------- #
class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    phone: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    phone_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    password_hash: Mapped[Optional[str]] = mapped_column(String(255))
    name: Mapped[Optional[str]] = mapped_column(String(200))
    first_name: Mapped[Optional[str]] = mapped_column(String(100))
    last_name: Mapped[Optional[str]] = mapped_column(String(100))
    patronymic: Mapped[Optional[str]] = mapped_column(String(100))
    photo_data_url: Mapped[Optional[str]] = mapped_column(Text)
    bonus_balance: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    level: Mapped[ClientLevel] = mapped_column(
        Enum(ClientLevel, name="client_level_enum"), default=ClientLevel.bronze
    )
    total_spent: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    birth_date: Mapped[Optional[date]] = mapped_column(Date)
    reg_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Клиент очистил историю в приложении: более ранние записи скрываются только у него,
    # для кассы, админки и бухгалтерии они остаются
    history_cleared_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # «Приведи друга»: личный код клиента, кто его пригласил и когда выданы бонусы за приглашение
    referral_code: Mapped[Optional[str]] = mapped_column(String(12), unique=True, index=True)
    referred_by_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("clients.id"), index=True)
    referral_rewarded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # День рождения: за какой год уже выдан бонус и когда клиент последний раз менял дату рождения
    birthday_bonus_year: Mapped[Optional[int]] = mapped_column(Integer)
    birth_date_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    transactions: Mapped[list["Transaction"]] = relationship(back_populates="client")
    bonus_expiries: Mapped[list["BonusExpiry"]] = relationship(back_populates="client")
    fuel_sales: Mapped[list["FuelSale"]] = relationship(back_populates="client")


# --------------------------------------------------------------------------- #
#  News
# --------------------------------------------------------------------------- #
class NewsItem(Base):
    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(String(2000), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


# --------------------------------------------------------------------------- #
#  Мойка и магазин (лендинг): прайс-лист мойки и акции магазина
# --------------------------------------------------------------------------- #
class WashService(Base):
    __tablename__ = "wash_services"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(300))
    duration_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    # Цена по классу машины; пусто — услуга для этого класса не оказывается
    price_sedan: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    price_crossover: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    price_suv: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ShopPromo(Base):
    __tablename__ = "shop_promos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(300))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    ends_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ShopCategory(Base):
    """Категория каталога магазина (напитки, кофе, снеки, автотовары…). Ведёт администратор."""

    __tablename__ = "shop_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    emoji: Mapped[Optional[str]] = mapped_column(String(8))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class ShopProduct(Base):
    """Товар магазина: цена, фото и отметки «Хит», «Новинка», «Нет в наличии»."""

    __tablename__ = "shop_products"
    # Публичный каталог фильтрует по is_active и сортирует по sort_order, id — постраничная выборка идёт по индексу
    __table_args__ = (Index("ix_shop_products_catalog", "is_active", "sort_order", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("shop_categories.id", ondelete="SET NULL"), index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(300))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    # Код или артикул из 1С — по нему импорт из Excel находит товар
    external_code: Mapped[Optional[str]] = mapped_column(String(60), index=True)
    # Остаток в штуках из 1С (None — не ведётся); 0 — «Нет в наличии»
    stock_qty: Mapped[Optional[int]] = mapped_column(Integer)
    # Старая цена — показывается зачёркнутой красным (скидка)
    old_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    photo: Mapped[Optional[str]] = mapped_column(String(80))
    is_hit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_new: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    in_stock: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Дополнительные фото; главное хранится в photo
    extra_photos: Mapped[list["ShopProductPhoto"]] = relationship(
        "ShopProductPhoto", lazy="selectin", order_by="ShopProductPhoto.id", cascade="all, delete-orphan", passive_deletes=True
    )


class ShopProductPhoto(Base):
    __tablename__ = "shop_product_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("shop_products.id", ondelete="CASCADE"), nullable=False, index=True)
    filename: Mapped[str] = mapped_column(String(80), nullable=False)


class WashBooking(Base):
    """Заявка клиента на мойку: кассир подтверждает или отвечает, что время занято."""

    __tablename__ = "wash_bookings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    service_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("wash_services.id", ondelete="SET NULL"))
    # Название, цена и длительность на момент заявки — прайс может поменяться
    service_name: Mapped[str] = mapped_column(String(120), nullable=False)
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    desired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    # pending, confirmed, rejected (время занято), cancelled (клиентом), done
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)
    comment: Mapped[Optional[str]] = mapped_column(String(300))
    staff_note: Mapped[Optional[str]] = mapped_column(String(300))
    handled_by: Mapped[Optional[str]] = mapped_column(String(200))
    # Бонусы, начисленные клиенту, когда кассир отметил мойку выполненной
    bonus_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    client: Mapped["Client"] = relationship()


class ShopOrder(Base):
    """Заказ из корзины магазина: самовывоз или доставка, оплата переводом на карту или при получении."""

    __tablename__ = "shop_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    # new → confirmed → ready → done; cancelled — отменён клиентом или администратором
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="new", index=True)
    delivery_method: Mapped[str] = mapped_column(String(20), nullable=False)  # pickup | delivery
    # transfer — перевод на карту, on_site — оплата при получении (только самовывоз)
    payment_method: Mapped[str] = mapped_column(String(20), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    address: Mapped[Optional[str]] = mapped_column(String(300))
    comment: Mapped[Optional[str]] = mapped_column(String(300))
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False, default=0)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    # Клиент сообщил о переводе (и, по желанию, приложил скриншот); администратор подтверждает оплату
    payment_reported_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    receipt_image: Mapped[Optional[bytes]] = mapped_column(LargeBinary, deferred=True)
    has_receipt: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    staff_note: Mapped[Optional[str]] = mapped_column(String(300))
    handled_by: Mapped[Optional[str]] = mapped_column(String(200))
    bonus_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    client: Mapped[Optional["Client"]] = relationship()
    items: Mapped[list["ShopOrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="ShopOrderItem.id"
    )


class ShopOrderItem(Base):
    """Строка заказа: название и цена на момент заказа — каталог может поменяться."""

    __tablename__ = "shop_order_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("shop_orders.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("shop_products.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    order: Mapped["ShopOrder"] = relationship(back_populates="items")


# --------------------------------------------------------------------------- #
#  AppSetting
# --------------------------------------------------------------------------- #
class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    value: Mapped[str] = mapped_column(String(500), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), index=True
    )


# --------------------------------------------------------------------------- #
#  ReceiptCancellation
# --------------------------------------------------------------------------- #
class ReceiptCancellation(Base):
    __tablename__ = "receipt_cancellations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    original_check_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    canceled_check_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    cashier_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("cashiers.id"), index=True)
    client_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("clients.id"), index=True)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


# --------------------------------------------------------------------------- #
#  ActionLog
# --------------------------------------------------------------------------- #
class ActionLog(Base):
    __tablename__ = "action_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_type: Mapped[str] = mapped_column(String(20), index=True)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    actor_name: Mapped[str] = mapped_column(String(200), index=True)
    action: Mapped[str] = mapped_column(String(100), index=True)
    entity_type: Mapped[Optional[str]] = mapped_column(String(50), index=True)
    entity_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    check_id: Mapped[Optional[str]] = mapped_column(String(100), index=True)
    details: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


# --------------------------------------------------------------------------- #
#  Transaction
# --------------------------------------------------------------------------- #
class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    type: Mapped[TransactionType] = mapped_column(Enum(TransactionType, name="transaction_type_enum"))
    amount_bonus: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    purchase_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2))
    location: Mapped[Location] = mapped_column(Enum(Location, name="location_enum"))
    fuel_liters: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 3))
    cashier_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("cashiers.id"))
    check_id: Mapped[Optional[str]] = mapped_column(String(100), unique=True, index=True)

    client: Mapped["Client"] = relationship(back_populates="transactions")
    cashier: Mapped[Optional["Cashier"]] = relationship()


# --------------------------------------------------------------------------- #
#  AccrualRule
# --------------------------------------------------------------------------- #
class AccrualRule(Base):
    __tablename__ = "accrual_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    location: Mapped[Location] = mapped_column(Enum(Location, name="location_enum2"))
    client_level: Mapped[ClientLevel] = mapped_column(Enum(ClientLevel, name="client_level_enum2"))
    accrual_type: Mapped[AccrualType] = mapped_column(Enum(AccrualType, name="accrual_type_enum"))
    accrual_value: Mapped[Decimal] = mapped_column(Numeric(10, 4))
    min_purchase: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=0)
    active_from: Mapped[date] = mapped_column(Date)
    active_to: Mapped[Optional[date]] = mapped_column(Date)


# --------------------------------------------------------------------------- #
#  Campaign
# --------------------------------------------------------------------------- #
class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200))
    multiplier: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=1)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[Optional[date]] = mapped_column(Date)
    days_of_week: Mapped[Optional[str]] = mapped_column(String(20))  # "0,1,2,3,4,5,6" (Mon=0)
    hours_start: Mapped[Optional[int]] = mapped_column(Integer)
    hours_end: Mapped[Optional[int]] = mapped_column(Integer)


# --------------------------------------------------------------------------- #
#  BonusExpiry
# --------------------------------------------------------------------------- #
class BonusExpiry(Base):
    __tablename__ = "bonus_expiry"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(Integer, ForeignKey("clients.id"), nullable=False, index=True)
    bonus_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    expiry_date: Mapped[date] = mapped_column(Date, index=True)
    remaining: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    client: Mapped["Client"] = relationship(back_populates="bonus_expiries")


# --------------------------------------------------------------------------- #
#  FuelSale
# --------------------------------------------------------------------------- #
class FuelSale(Base):
    __tablename__ = "fuel_sales"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sale_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    cashier_name: Mapped[Optional[str]] = mapped_column(String(200))
    cashier_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("cashiers.id"), index=True)
    fuel_type: Mapped[Optional[str]] = mapped_column(String(50))
    liters: Mapped[Decimal] = mapped_column(Numeric(10, 3))
    price_per_liter: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    total_rub: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    client_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("clients.id"))
    check_id: Mapped[Optional[str]] = mapped_column(String(100), index=True)

    client: Mapped[Optional["Client"]] = relationship(back_populates="fuel_sales")
    cashier: Mapped[Optional["Cashier"]] = relationship()


# --------------------------------------------------------------------------- #
#  Cashier
# --------------------------------------------------------------------------- #
class Cashier(Base):
    __tablename__ = "cashiers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    username: Mapped[Optional[str]] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[Optional[str]] = mapped_column(String(255))
    azs_id: Mapped[Optional[int]] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    shifts: Mapped[list["CashierShift"]] = relationship(back_populates="cashier")


# --------------------------------------------------------------------------- #
#  CashierShift
# --------------------------------------------------------------------------- #
class CashierShift(Base):
    __tablename__ = "cashier_shifts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cashier_id: Mapped[int] = mapped_column(Integer, ForeignKey("cashiers.id"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)

    cashier: Mapped["Cashier"] = relationship(back_populates="shifts")


# --------------------------------------------------------------------------- #
#  FuelPrice
# --------------------------------------------------------------------------- #
class FuelPrice(Base):
    __tablename__ = "fuel_prices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)   # ai92, ai95, ai98, diesel, gas
    name: Mapped[str] = mapped_column(String(100), nullable=False)               # АИ-92, АИ-95 …
    price_per_liter: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
