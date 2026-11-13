from __future__ import annotations

import io

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from tests.test_api_cash import _cashier_headers


@pytest.fixture(autouse=True)
def isolated_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    return tmp_path


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post("/api/admin/login", json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD})
    assert resp.status_code == 200


def _jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (900, 600), (30, 120, 200)).save(out, format="JPEG")
    return out.getvalue()


async def test_catalog_is_managed_by_admin_and_hidden_until_enabled(client: AsyncClient, db_session: AsyncSession, isolated_upload_dir):
    cashier = await _cashier_headers(client, db_session)
    assert (await client.post("/api/admin/shop/categories", json={"name": "Напитки"}, headers=cashier)).status_code in (401, 403)
    client.cookies.clear()

    await _login_admin(client)
    drinks = (await client.post("/api/admin/shop/categories", json={"name": "Напитки", "emoji": "🥤"})).json()
    hidden_cat = (await client.post("/api/admin/shop/categories", json={"name": "Скрытая", "is_active": False})).json()
    cola = (await client.post("/api/admin/shop/products", json={
        "category_id": drinks["id"], "name": "Кола 0.5", "price": "7.50", "is_hit": True})).json()
    await client.post("/api/admin/shop/products", json={"category_id": drinks["id"], "name": "Вода", "price": "3", "in_stock": False})
    await client.post("/api/admin/shop/products", json={"category_id": drinks["id"], "name": "Черновик", "is_active": False})
    await client.post("/api/admin/shop/products", json={"category_id": hidden_cat["id"], "name": "В скрытой категории"})
    assert (await client.post("/api/admin/shop/products", json={"category_id": 9999, "name": "X"})).status_code == 404

    # Раздел выключен — клиенты каталог не видят
    assert (await client.get("/api/public/landing")).json()["catalog"] is None
    assert (await client.put("/api/admin/shop/enabled", json={"enabled": True})).json() == {"enabled": True}

    catalog = (await client.get("/api/public/landing")).json()["catalog"]
    assert [c["name"] for c in catalog["categories"]] == ["Напитки"]
    names = {p["name"]: p for p in catalog["products"]}
    assert set(names) == {"Кола 0.5", "Вода"}
    assert names["Кола 0.5"]["price"] == "7.50" and names["Кола 0.5"]["is_hit"] is True
    assert names["Вода"]["in_stock"] is False

    # Фото товара: сохраняется в WebP, показывается на сайте, старое удаляется при замене
    first = await client.post(f"/api/admin/shop/products/{cola['id']}/photo", files={"file": ("a.jpg", _jpeg(), "image/jpeg")})
    assert first.status_code == 200 and first.json()["photo_url"].endswith(".webp")
    second = (await client.post(f"/api/admin/shop/products/{cola['id']}/photo", files={"file": ("b.jpg", _jpeg(), "image/jpeg")})).json()
    files = list((isolated_upload_dir / "shop").iterdir())
    assert len(files) == 4 and len(second["photos"]) == 2  # по полной копии и миниатюре на каждое фото
    assert second["photo_url"] == first.json()["photo_url"] == second["photos"][0]["url"]
    pub = (await client.get("/api/public/landing")).json()["catalog"]["products"]
    assert next(p for p in pub if p["name"] == "Кола 0.5")["photos"] == [x["url"] for x in second["photos"]]
    extra = second["photos"][1]["url"].rsplit("/", 1)[-1]
    covered = (await client.post(f"/api/admin/shop/products/{cola['id']}/photo/cover?name={extra}")).json()
    assert covered["photo_url"].endswith(extra) and len(covered["photos"]) == 2
    removed = (await client.delete(f"/api/admin/shop/products/{cola['id']}/photo?name={extra}")).json()
    assert len(removed["photos"]) == 1
    assert len(list((isolated_upload_dir / "shop").iterdir())) == 2
    second = (await client.post(f"/api/admin/shop/products/{cola['id']}/photo", files={"file": ("c.jpg", _jpeg(), "image/jpeg")})).json()
    bad = await client.post(f"/api/admin/shop/products/{cola['id']}/photo", files={"file": ("a.jpg", b"nope", "image/jpeg")})
    assert bad.status_code == 400
    landing = (await client.get("/")).text
    assert "Кола 0.5" in landing and second["photo_url"] in landing
    shared = (await client.get(f"/?product={cola['id']}")).text
    assert 'property="og:title" content="Кола 0.5' in shared and f'id="product-{cola["id"]}"' in shared and "product-card shared" in shared

    # Изменение цены сразу видно клиентам
    await client.put(f"/api/admin/shop/products/{cola['id']}", json={"category_id": drinks["id"], "name": "Кола 0.5", "price": "8.00"})
    catalog = (await client.get("/api/public/landing")).json()["catalog"]
    assert next(p for p in catalog["products"] if p["name"] == "Кола 0.5")["price"] == "8.00"

    # Старая цена (скидка): должна быть больше текущей, показывается зачёркнутой
    sale = {"category_id": drinks["id"], "name": "Кола 0.5", "price": "8.00"}
    assert (await client.put(f"/api/admin/shop/products/{cola['id']}", json={**sale, "old_price": "8.00"})).status_code == 400
    assert (await client.put(f"/api/admin/shop/products/{cola['id']}", json={**sale, "old_price": "10.00"})).json()["old_price"] == "10.00"
    catalog = (await client.get("/api/public/landing")).json()["catalog"]
    assert next(p for p in catalog["products"] if p["name"] == "Кола 0.5")["old_price"] == "10.00"
    landing = (await client.get("/")).text
    assert 'class="product-old"' in landing and "−20%" in landing

    # Удаление категории оставляет товары без категории
    assert (await client.delete(f"/api/admin/shop/categories/{drinks['id']}")).status_code == 200
    admin_view = (await client.get("/api/admin/shop")).json()
    assert all(p["category_id"] != drinks["id"] for p in admin_view["products"])

    # Удаление товара удаляет и его фото
    assert (await client.delete(f"/api/admin/shop/products/{cola['id']}")).status_code == 200
    assert list((isolated_upload_dir / "shop").iterdir()) == []


async def test_admin_shop_page(client: AsyncClient):
    assert (await client.get("/admin/shop", follow_redirects=False)).status_code in (302, 303, 307)
    await _login_admin(client)
    page = await client.get("/admin/shop")
    assert page.status_code == 200 and 'id="shopProducts"' in page.text and 'href="/admin/shop"' in page.text


async def test_public_catalog_pages_and_thumbnails(client: AsyncClient, isolated_upload_dir):
    assert (await client.get("/api/public/catalog")).status_code == 404  # раздел выключен по умолчанию
    await _login_admin(client)
    await client.put("/api/admin/shop/enabled", json={"enabled": True})
    drinks = (await client.post("/api/admin/shop/categories", json={"name": "Напитки"})).json()
    for i in range(25):
        await client.post("/api/admin/shop/products", json={"category_id": drinks["id"], "name": f"Товар {i:02d}", "price": "5"})

    page1 = (await client.get("/api/public/catalog")).json()
    page2 = (await client.get("/api/public/catalog?page=2")).json()
    assert len(page1["products"]) == 24 and page1["has_more"] is True and page1["total"] == 25
    assert len(page2["products"]) == 1 and page2["has_more"] is False
    assert {p["name"] for p in page1["products"]}.isdisjoint({p["name"] for p in page2["products"]})
    assert (await client.get("/api/public/catalog?page=0")).status_code == 422

    product = page2["products"][0]
    photo = await client.post(f"/api/admin/shop/products/{product['id']}/photo", files={"file": ("a.jpg", _jpeg(), "image/jpeg")})
    thumb = (await client.get("/api/public/catalog?page=2")).json()["products"][0]
    thumb_name = thumb["thumb_url"].rsplit("/", 1)[-1]
    assert thumb_name.endswith("_thumb.webp") and (isolated_upload_dir / "shop" / thumb_name).is_file()
    assert thumb["photo_url"] == photo.json()["photo_url"]

    # Без файла миниатюры (старые фото) вместо неё отдаётся полное фото
    (isolated_upload_dir / "shop" / thumb_name).unlink()
    fallback = (await client.get("/api/public/catalog?page=2")).json()["products"][0]
    assert fallback["thumb_url"] == fallback["photo_url"]


async def test_shop_photos_are_cached_long_term(isolated_upload_dir):
    from fastapi import FastAPI

    from app.main import _ImmutableStaticFiles

    shop = isolated_upload_dir / "shop"
    shop.mkdir()
    (shop / "product-1-abc.webp").write_bytes(b"RIFFxxxxWEBP")
    mini = FastAPI()
    mini.mount("/uploads/shop", _ImmutableStaticFiles(directory=shop))
    transport = ASGITransport(app=mini)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        hit = await http.get("/uploads/shop/product-1-abc.webp")
        miss = await http.get("/uploads/shop/nope.webp")
    assert hit.status_code == 200 and hit.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert miss.status_code == 404 and "cache-control" not in miss.headers


def _xlsx_like_1c() -> bytes:
    """Прайс-лист в виде, как его сохраняет 1С: заголовок отчёта, шапка не в первой строке, строки-группы."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["Прайс-лист на 29.10.2026"])
    ws.append([])
    ws.append(["Артикул", "Номенклатура", "Цена розничная", "Остаток"])
    ws.append([None, "Напитки", None, None])                 # группа
    ws.append(["0001", "Кола 0.5", "9,00", 12])              # цена изменится, код появится
    ws.append([2, "Сок яблочный", "1 250,50", 0])            # новый, нет в наличии
    ws.append([None, "Снеки", None, None])                   # группа
    ws.append(["0003", "Чипсы", None, 5])                    # новый без цены — пропуск
    ws.append([None, "Итого", None, None])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


async def test_import_products_from_1c_excel(client: AsyncClient, db_session: AsyncSession):
    await _login_admin(client)
    cola = (await client.post("/api/admin/shop/products", json={"name": "Кола 0.5", "price": "7.50"})).json()
    files = {"file": ("price.xlsx", _xlsx_like_1c(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}

    preview = (await client.post("/api/admin/shop/import", files=files)).json()
    assert preview["applied"] is False
    assert preview["counts"] == {"created": 1, "updated": 1, "unchanged": 0, "skipped": 1, "new_categories": 1}
    assert preview["updated"][0]["changes"]["price"] == ["7.50", "9.00"]
    assert preview["created"][0]["price"] == "1250.50" and preview["created"][0]["category"] == "Напитки"
    # Предпросмотр ничего не меняет
    assert (await client.get("/api/admin/shop")).json()["products"][0]["price"] == "7.50"

    files = {"file": ("price.xlsx", _xlsx_like_1c(), "application/octet-stream")}
    applied = (await client.post("/api/admin/shop/import?apply=true", files=files)).json()
    assert applied["applied"] is True
    shop = (await client.get("/api/admin/shop")).json()
    by_name = {p["name"]: p for p in shop["products"]}
    assert by_name["Кола 0.5"]["price"] == "9.00" and by_name["Кола 0.5"]["external_code"] == "0001" and by_name["Кола 0.5"]["stock_qty"] == 12
    juice = by_name["Сок яблочный"]
    assert juice["external_code"] == "2" and juice["in_stock"] is False and juice["is_active"] is False
    assert [c["name"] for c in shop["categories"]] == ["Напитки"] and juice["category_id"] == shop["categories"][0]["id"]

    # Повторная загрузка того же файла: всё совпадает, ничего не создаётся
    files = {"file": ("price.xlsx", _xlsx_like_1c(), "application/octet-stream")}
    again = (await client.post("/api/admin/shop/import", files=files)).json()
    assert again["counts"]["created"] == 0 and again["counts"]["updated"] == 0 and again["counts"]["unchanged"] == 2
    assert cola["id"] == by_name["Кола 0.5"]["id"]

    bad = await client.post("/api/admin/shop/import", files={"file": ("old.xls", b"x", "application/vnd.ms-excel")})
    assert bad.status_code == 400 and ".xlsx" in bad.json()["detail"]


async def test_import_csv_semicolon_cp1251(client: AsyncClient):
    await _login_admin(client)
    data = "Код;Наименование;Цена\n10;Вода 1,5 л;4,00\n".encode("cp1251")
    res = (await client.post("/api/admin/shop/import?apply=true", files={"file": ("p.csv", data, "text/csv")})).json()
    assert res["counts"]["created"] == 1
    product = (await client.get("/api/admin/shop")).json()["products"][0]
    assert product["name"] == "Вода 1,5 л" and product["price"] == "4.00" and product["external_code"] == "10"
