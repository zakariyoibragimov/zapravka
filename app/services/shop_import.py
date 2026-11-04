"""Импорт товаров из 1С через файл Excel (или CSV).

В 1С: открыть список номенклатуры / прайс-лист / остатки → «Сохранить как» → Excel (.xlsx).
Файл загружается в админке («Магазин» → «Импорт из 1С»). Сначала показывается, что изменится,
и только после подтверждения изменения сохраняются.

Столбцы находятся сами по названиям в шапке (шапка может быть не в первой строке — у 1С сверху
бывает заголовок отчёта): «Код» / «Артикул», «Наименование», «Цена», «Остаток», «Группа».
Строки-группы прайс-листа 1С (название без цены) становятся категориями для товаров под ними.
Товар находится по коду 1С, если кода нет — по точному названию.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ShopCategory, ShopProduct

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
HEADER_SCAN_ROWS = 40
PREVIEW_ROWS = 200

# Варианты названий столбцов в выгрузках 1С (сравниваются без регистра и лишних пробелов)
COLUMN_NAMES = {
    "code": ("артикул", "код", "код 1с", "код товара", "код номенклатуры", "артикул товара", "sku"),
    "name": ("наименование", "номенклатура", "товар", "название", "наименование товара", "номенклатура, характеристика"),
    "price": ("цена", "розничная цена", "цена розничная", "цена продажи", "цена, руб", "цена, сом", "цена (розн.)", "розница"),
    "qty": ("остаток", "количество", "кол-во", "в наличии", "остаток на складе", "конечный остаток", "свободный остаток"),
    "category": ("группа", "категория", "группа номенклатуры", "вид номенклатуры", "родитель"),
}


class ImportError_(ValueError):
    pass


@dataclass
class ImportOptions:
    update_prices: bool = True
    update_stock: bool = True
    create_new: bool = True
    new_hidden: bool = True  # новые товары скрыты, пока администратор не проверит и не добавит фото
    create_categories: bool = True


@dataclass
class ImportRow:
    line: int
    code: Optional[str]
    name: str
    price: Optional[Decimal]
    qty: Optional[int]
    category: Optional[str]


@dataclass
class ImportPlan:
    columns: dict[str, str]
    created: list[dict[str, Any]] = field(default_factory=list)
    updated: list[dict[str, Any]] = field(default_factory=list)
    unchanged: int = 0
    skipped: list[dict[str, Any]] = field(default_factory=list)
    new_categories: list[str] = field(default_factory=list)


# ---- Чтение файла ---------------------------------------------------------------- #

def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower().rstrip(":")


def _read_rows(data: bytes, filename: str) -> list[list[Any]]:
    name = (filename or "").lower()
    if name.endswith(".xls") and not name.endswith(".xlsx"):
        raise ImportError_("Старый формат .xls не поддерживается — в 1С выберите «Сохранить как» → «Лист Excel 2007 (.xlsx)»")
    if name.endswith(".csv") or name.endswith(".txt"):
        for encoding in ("utf-8-sig", "cp1251"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ImportError_("Не удалось прочитать файл CSV")
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t") if text.strip() else csv.excel
        return [row for row in csv.reader(io.StringIO(text), dialect)]
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 — любой битый файл
        raise ImportError_("Это не файл Excel (.xlsx). В 1С: «Сохранить как» → «Лист Excel 2007 (.xlsx)»") from exc
    sheet = workbook.active
    rows = [list(row) for row in sheet.iter_rows(values_only=True, max_row=MAX_ROWS + HEADER_SCAN_ROWS)]
    workbook.close()
    return rows


def _find_header(rows: list[list[Any]]) -> tuple[int, dict[str, int]]:
    for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        cells = [_norm(c) for c in row]
        found: dict[str, int] = {}
        for key, names in COLUMN_NAMES.items():
            for col, cell in enumerate(cells):
                if cell and col not in found.values() and (cell in names or any(cell.startswith(n + " ") or cell.startswith(n + ",") for n in names)):
                    found[key] = col
                    break
        if "name" in found and ("price" in found or "qty" in found or "code" in found):
            return index, found
    raise ImportError_("Не найдена шапка таблицы: нужен столбец «Наименование» и хотя бы один из «Цена», «Остаток», «Код»/«Артикул»")


def _price(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, Decimal)):
        number = Decimal(str(value))
    else:
        text = re.sub(r"[^\d,.\-]", "", str(value).replace("\xa0", "").replace(" ", ""))
        if text.count(",") == 1 and text.count(".") == 0:
            text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None
    return number.quantize(Decimal("0.01")) if number >= 0 else None


def _qty(value: Any) -> Optional[int]:
    number = _price(value)
    return None if number is None else int(number)


def _code(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text[:60] or None


def parse_file(data: bytes, filename: str) -> tuple[list[ImportRow], dict[str, str], list[dict[str, Any]]]:
    if not data:
        raise ImportError_("Файл пустой")
    if len(data) > MAX_FILE_BYTES:
        raise ImportError_("Файл больше 5 МБ")
    rows = _read_rows(data, filename)
    header_index, columns = _find_header(rows)
    header = rows[header_index]
    column_titles = {key: str(header[col]).strip() for key, col in columns.items()}

    def cell(row: list[Any], key: str) -> Any:
        col = columns.get(key)
        return row[col] if col is not None and col < len(row) else None

    result: list[ImportRow] = []
    skipped: list[dict[str, Any]] = []
    group: Optional[str] = None
    for offset, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        if len(result) >= MAX_ROWS:
            raise ImportError_(f"В файле больше {MAX_ROWS} товаров — разделите его на части")
        name = re.sub(r"\s+", " ", str(cell(row, "name") or "")).strip()
        if not name:
            continue
        code, price, qty = _code(cell(row, "code")), _price(cell(row, "price")), _qty(cell(row, "qty"))
        category = re.sub(r"\s+", " ", str(cell(row, "category") or "")).strip() or None
        if name.lower() in ("итого", "всего", "итого:", "всего:"):
            continue
        # Строка-группа прайс-листа 1С: только название, без кода, цены и остатка
        if code is None and price is None and qty is None:
            if "category" not in columns:
                group = name[:80]
            continue
        if price is None and "price" in columns and qty is None:
            skipped.append({"line": offset, "name": name, "reason": "нет цены"})
            continue
        result.append(ImportRow(line=offset, code=code, name=name[:120], price=price, qty=qty, category=(category or group)))
    if not result:
        raise ImportError_("В файле не найдено ни одного товара")
    return result, column_titles, skipped


# ---- План и применение ------------------------------------------------------------ #

def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else f"{value:.2f}"


async def build_plan(session: AsyncSession, rows: list[ImportRow], columns: dict[str, str], skipped: list[dict[str, Any]],
                     options: ImportOptions, apply: bool = False) -> ImportPlan:
    products = list((await session.execute(select(ShopProduct))).scalars())
    by_code = {p.external_code.lower(): p for p in products if p.external_code}
    by_name: dict[str, ShopProduct] = {}
    for p in products:
        by_name.setdefault(p.name.strip().lower(), p)
    categories = {c.name.strip().lower(): c for c in (await session.execute(select(ShopCategory))).scalars()}

    plan = ImportPlan(columns=columns, skipped=list(skipped))
    seen: set[int] = set()
    for row in rows:
        product = (by_code.get(row.code.lower()) if row.code else None) or by_name.get(row.name.lower())
        if product is not None and product.id in seen:
            plan.skipped.append({"line": row.line, "name": row.name, "reason": "повтор в файле"})
            continue

        async def ensure_category() -> Optional[ShopCategory]:
            """Категория из группы 1С — создаётся, только если в неё действительно попадает товар."""
            if not row.category or not options.create_categories:
                return None
            existing = categories.get(row.category.lower())
            if existing is not None:
                return existing
            if row.category not in plan.new_categories:
                plan.new_categories.append(row.category)
            if not apply:
                return None
            created = ShopCategory(name=row.category[:80], sort_order=0, is_active=True)
            session.add(created)
            await session.flush()
            categories[row.category.lower()] = created
            return created

        if product is None:
            if not options.create_new:
                plan.skipped.append({"line": row.line, "name": row.name, "reason": "нового товара нет в каталоге"})
                continue
            if row.price is None:
                plan.skipped.append({"line": row.line, "name": row.name, "reason": "нет цены"})
                continue
            category = await ensure_category()
            plan.created.append({"line": row.line, "code": row.code, "name": row.name, "price": _money(row.price),
                                 "qty": row.qty, "category": row.category if options.create_categories else None})
            if apply:
                new = ShopProduct(
                    name=row.name, external_code=row.code, price=row.price,
                    stock_qty=row.qty if options.update_stock else None,
                    in_stock=(row.qty is None or row.qty > 0) if options.update_stock else True,
                    is_active=not options.new_hidden, category_id=category.id if category is not None else None,
                    extra_photos=[],
                )
                session.add(new)
                await session.flush()
                if row.code:
                    by_code[row.code.lower()] = new
                by_name.setdefault(row.name.lower(), new)
                seen.add(new.id)
            continue

        seen.add(product.id)
        changes: dict[str, list[Any]] = {}
        if row.code and product.external_code != row.code:
            changes["code"] = [product.external_code, row.code]
        if options.update_prices and row.price is not None and product.price != row.price:
            changes["price"] = [_money(product.price), _money(row.price)]
            # Новая цена выше «старой» — скидка больше не действует
            if product.old_price is not None and product.old_price <= row.price:
                changes["old_price"] = [_money(product.old_price), None]
        if options.update_stock and row.qty is not None:
            if product.stock_qty != row.qty:
                changes["qty"] = [product.stock_qty, row.qty]
            if product.in_stock != (row.qty > 0):
                changes["in_stock"] = [product.in_stock, row.qty > 0]
        category = await ensure_category() if product.category_id is None else None
        if product.category_id is None and row.category and options.create_categories:
            changes["category"] = [None, row.category]
        if not changes:
            plan.unchanged += 1
            continue
        plan.updated.append({"line": row.line, "id": product.id, "name": product.name, "changes": changes})
        if apply:
            if "code" in changes:
                product.external_code = row.code
            if "price" in changes:
                product.price = row.price
            if "old_price" in changes:
                product.old_price = None
            if "qty" in changes:
                product.stock_qty = row.qty
            if "in_stock" in changes:
                product.in_stock = row.qty > 0
            if "category" in changes and category is not None:
                product.category_id = category.id
    if apply:
        await session.commit()
    return plan


def plan_payload(plan: ImportPlan) -> dict[str, Any]:
    return {
        "columns": plan.columns,
        "counts": {"created": len(plan.created), "updated": len(plan.updated), "unchanged": plan.unchanged,
                   "skipped": len(plan.skipped), "new_categories": len(plan.new_categories)},
        "created": plan.created[:PREVIEW_ROWS],
        "updated": plan.updated[:PREVIEW_ROWS],
        "skipped": plan.skipped[:PREVIEW_ROWS],
        "new_categories": plan.new_categories,
    }


async def import_products(session: AsyncSession, data: bytes, filename: str, options: ImportOptions, apply: bool) -> dict[str, Any]:
    rows, columns, skipped = parse_file(data, filename)
    plan = await build_plan(session, rows, columns, skipped, options, apply=apply)
    return plan_payload(plan)
