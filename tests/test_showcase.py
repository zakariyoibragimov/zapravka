from __future__ import annotations

import io

import pytest
from httpx import AsyncClient
from PIL import Image

from app.config import settings


@pytest.fixture(autouse=True)
def isolated_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    return tmp_path


def _jpeg_bytes(width: int = 2400, height: int = 1600) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 80, 40)).save(out, format="JPEG")
    return out.getvalue()


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/admin/login",
        json={"username": settings.ADMIN_USERNAME, "password": settings.ADMIN_PASSWORD},
    )
    assert resp.status_code == 200


async def test_showcase_upload_requires_admin(client: AsyncClient):
    resp = await client.post("/api/admin/showcase/drinks", files={"file": ("a.jpg", _jpeg_bytes(), "image/jpeg")})
    assert resp.status_code == 401


async def test_admin_uploads_several_photos_and_landing_shows_them(client: AsyncClient, isolated_upload_dir):
    await _login_admin(client)

    landing_before = await client.get("/")
    assert 'aria-label="Напитки"' in landing_before.text  # иллюстрация

    first = await client.post("/api/admin/showcase/drinks", files={"file": ("a.jpg", _jpeg_bytes(), "image/jpeg")})
    second = await client.post("/api/admin/showcase/drinks", files={"file": ("b.jpg", _jpeg_bytes(800, 600), "image/jpeg")})
    assert first.status_code == 200 and second.status_code == 200
    url1, url2 = first.json()["url"], second.json()["url"]
    assert url1.startswith("/uploads/showcase/drinks-") and url1.endswith(".webp")

    saved = isolated_upload_dir / "showcase" / first.json()["id"]
    with Image.open(saved) as image:
        assert image.format == "WEBP"
        assert max(image.size) <= 1600

    landing_after = (await client.get("/")).text
    assert f'src="{url1}"' in landing_after and f'src="{url2}"' in landing_after

    listing = (await client.get("/api/admin/showcase")).json()
    drinks = next(item for item in listing if item["slot"] == "drinks")
    assert [photo["url"] for photo in drinks["photos"]] == [url1, url2]
    assert (await client.get("/api/public/landing")).json()["photos"]["drinks"] == [url1, url2]

    delete_resp = await client.delete(f"/api/admin/showcase/drinks/{first.json()['id']}")
    assert delete_resp.status_code == 200
    assert not saved.exists()
    landing_final = (await client.get("/")).text
    assert f'src="{url1}"' not in landing_final and f'src="{url2}"' in landing_final

    missing = await client.delete("/api/admin/showcase/drinks/../../secret.webp")
    assert missing.status_code in (404, 405)


async def test_showcase_limits_photos_per_slot(client: AsyncClient):
    from app.services.showcase import MAX_PHOTOS_PER_SLOT

    await _login_admin(client)
    small = _jpeg_bytes(200, 120)
    for _ in range(MAX_PHOTOS_PER_SLOT):
        assert (await client.post("/api/admin/showcase/wash", files={"file": ("a.jpg", small, "image/jpeg")})).status_code == 200
    over = await client.post("/api/admin/showcase/wash", files={"file": ("a.jpg", small, "image/jpeg")})
    assert over.status_code == 400


async def test_showcase_rejects_non_images_and_unknown_slots(client: AsyncClient):
    await _login_admin(client)

    not_image = await client.post("/api/admin/showcase/drinks", files={"file": ("a.jpg", b"not an image", "image/jpeg")})
    assert not_image.status_code == 400

    unknown = await client.post("/api/admin/showcase/secret", files={"file": ("a.jpg", _jpeg_bytes(), "image/jpeg")})
    assert unknown.status_code == 400
