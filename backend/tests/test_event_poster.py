"""Баннер (афиша) события: загрузка, замена, удаление, отдача файла.

Проверяем то, что легко сломать и что важно для безопасности:
- организатор грузит картинку в своё событие и видит её в ответе и по URL;
- формат определяется по содержимому: .jpg-расширение с текстом внутри — 400;
- файл больше 5 МБ — 413, пустой — 400;
- чужое событие — 404 (не подтверждаем существование), гость — 401;
- повторная загрузка заменяет файл, старый удаляется с диска;
- имя файла в URL проверяется регуляркой: /media/events/../ что-то не отдаёт.
"""
import io
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

# 1×1 PNG — минимальная валидная картинка.
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082"
)
# Минимальный JPEG: только сигнатура и хвост — для проверки типа достаточно,
# приложение формат декодированием не проверяет.
JPEG_STUB = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


def _event_payload(slug: str) -> dict[str, object]:
    return {
        "title": f"Событие {slug}",
        "slug": slug,
        "category": "Культура",
        "date": (date.today() + timedelta(days=5)).isoformat(),
        "time": "18:00",
        "venue": "Площадка",
        "price": "Бесплатно",
    }


def _register(client, email: str) -> None:
    client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "password123", "full_name": "Тест"},
    )


def _login(client, email: str) -> str:
    return client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "password123"},
    ).json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _set_role(db_url: str, email: str, role: str) -> None:
    from sqlalchemy import select

    from app.db import build_engine, build_session_factory
    from app.models import User

    engine = build_engine(db_url)
    with build_session_factory(engine)() as session:
        user = session.scalar(select(User).where(User.email == email))
        user.role = role
        session.commit()


@pytest.fixture
def media_dir(tmp_path, monkeypatch):
    """Медиа пишем в tmp: тесты не должны мусорить в рабочем media/."""
    path = tmp_path / "media"
    monkeypatch.setenv("AFISHA_MEDIA_DIR", str(path))
    return path


@pytest.fixture
def env(tmp_path, media_dir):
    db_url = f"sqlite:///{tmp_path / 'poster.sqlite3'}"
    app = create_app(db_url)
    with TestClient(app) as client:
        _register(client, "org@example.com")
        _set_role(db_url, "org@example.com", "organizer")
        token = _login(client, "org@example.com")
        created = client.post(
            "/api/v1/events", json=_event_payload("poster-1"), headers=_auth(token)
        ).json()
        yield {
            "client": client,
            "db_url": db_url,
            "token": token,
            "event_id": created["event_id"],
            "media_dir": media_dir,
        }


def _upload(client, token, event_id, data, filename="afisha.png", mime="image/png"):
    return client.post(
        f"/api/v1/me/events/{event_id}/poster",
        files={"file": (filename, data, mime)},
        headers=_auth(token),
    )


def test_event_without_poster_has_null_url(env):
    items = env["client"].get(
        "/api/v1/me/events", headers=_auth(env["token"])
    ).json()["items"]
    assert items[0]["poster_url"] is None


def test_organizer_uploads_png_and_sees_it(env):
    client, token, event_id = env["client"], env["token"], env["event_id"]

    response = _upload(client, token, event_id, PNG_1PX)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["poster_url"].startswith("/media/events/event-")
    assert body["poster_url"].endswith(".png")

    served = client.get(body["poster_url"])
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert served.content == PNG_1PX
    assert "immutable" in served.headers["cache-control"]


def test_jpeg_is_accepted(env):
    response = _upload(
        env["client"], env["token"], env["event_id"], JPEG_STUB, "afisha.jpg", "image/jpeg"
    )

    assert response.status_code == 200, response.text
    assert response.json()["poster_url"].endswith(".jpg")


def test_format_is_detected_by_content_not_by_name(env):
    """Расширение .png с текстом внутри — не картинка."""
    response = _upload(
        env["client"],
        env["token"],
        env["event_id"],
        b"<html>not an image</html>",
        "afisha.png",
        "image/png",
    )

    assert response.status_code == 400
    assert "JPEG" in response.json()["detail"]


def test_svg_is_rejected(env):
    """SVG не принимаем: в него встраивается скрипт, а отдаём мы с своего origin."""
    response = _upload(
        env["client"],
        env["token"],
        env["event_id"],
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        "afisha.svg",
        "image/svg+xml",
    )

    assert response.status_code == 400


def test_too_large_file_is_413(env):
    big = PNG_1PX + b"\x00" * (5 * 1024 * 1024)

    response = _upload(env["client"], env["token"], env["event_id"], big)

    assert response.status_code == 413


def test_empty_file_is_400(env):
    response = _upload(env["client"], env["token"], env["event_id"], b"")

    assert response.status_code == 400


def test_foreign_event_is_404(env):
    client = env["client"]
    _register(client, "other@example.com")
    _set_role(env["db_url"], "other@example.com", "organizer")
    other_token = _login(client, "other@example.com")

    response = _upload(client, other_token, env["event_id"], PNG_1PX)

    assert response.status_code == 404


def test_guest_cannot_upload(env):
    response = env["client"].post(
        f"/api/v1/me/events/{env['event_id']}/poster",
        files={"file": ("a.png", PNG_1PX, "image/png")},
    )

    assert response.status_code in (401, 403)


def test_second_upload_replaces_file_and_deletes_old(env):
    client, token, event_id = env["client"], env["token"], env["event_id"]
    first = _upload(client, token, event_id, PNG_1PX).json()["poster_url"]
    old_file = Path(env["media_dir"]) / "events" / first.rsplit("/", 1)[-1]
    assert old_file.is_file()

    second = _upload(client, token, event_id, JPEG_STUB, "new.jpg", "image/jpeg").json()[
        "poster_url"
    ]

    assert second != first
    assert not old_file.exists(), "старый файл должен быть удалён"
    assert client.get(first).status_code == 404
    assert client.get(second).status_code == 200


def test_delete_removes_poster(env):
    client, token, event_id = env["client"], env["token"], env["event_id"]
    url = _upload(client, token, event_id, PNG_1PX).json()["poster_url"]
    stored = Path(env["media_dir"]) / "events" / url.rsplit("/", 1)[-1]

    response = client.delete(
        f"/api/v1/me/events/{event_id}/poster", headers=_auth(token)
    )

    assert response.status_code == 200
    assert response.json()["poster_url"] is None
    assert not stored.exists()
    assert client.get(url).status_code == 404


# === HEIC (iPhone) ===
# Организаторы снимают афиши на iPhone, а камера отдаёт HEIC, который Chrome и
# Firefox не рисуют. Сервер пересохраняет его в JPEG — эти тесты проверяют,
# что конвертация реально происходит и не портит файл.

def _heic_bytes(size=(640, 360), color=(20, 120, 90)):
    """Валидный HEIC, собранный тем же pillow-heif, что стоит на сервере."""
    pillow_heif = pytest.importorskip("pillow_heif", reason="нужен pillow-heif")
    from PIL import Image

    pillow_heif.register_heif_opener()
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="HEIF", quality=80)
    return buffer.getvalue()


def test_heic_is_converted_to_jpeg(env):
    client, token, event_id = env["client"], env["token"], env["event_id"]

    response = _upload(client, token, event_id, _heic_bytes(), "IMG_0001.HEIC", "image/heic")

    assert response.status_code == 200, response.text
    url = response.json()["poster_url"]
    assert url.endswith(".jpg"), "HEIC должен лечь на диск как JPEG"

    served = client.get(url)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/jpeg"
    assert served.content.startswith(b"\xff\xd8\xff")

    from PIL import Image

    with Image.open(io.BytesIO(served.content)) as image:
        assert image.format == "JPEG"
        assert image.size == (640, 360), "маленькую картинку не увеличиваем"


def test_large_heic_is_downscaled(env):
    client, token, event_id = env["client"], env["token"], env["event_id"]

    response = _upload(
        client, token, event_id, _heic_bytes((3000, 1500)), "IMG_0002.HEIC", "image/heic"
    )

    assert response.status_code == 200, response.text
    from PIL import Image

    with Image.open(io.BytesIO(client.get(response.json()["poster_url"]).content)) as image:
        assert max(image.size) == 2400
        assert image.size == (2400, 1200), "пропорции должны сохраниться"


def test_broken_heic_is_400_not_500(env):
    """Битый файл с правильной сигнатурой — понятная ошибка, а не падение."""
    broken = b"\x00\x00\x00\x18ftypheic" + b"\xff" * 200

    response = _upload(env["client"], env["token"], env["event_id"], broken, "IMG.HEIC", "image/heic")

    assert response.status_code == 400
    assert "поврежд" in response.json()["detail"]


def test_sniff_recognises_heic_brands():
    from app.media import sniff_image

    for brand in (b"heic", b"HEIX", b"mif1", b"MIF1", b"hevc"):
        data = b"\x00\x00\x00\x18ftyp" + brand + b"\x00" * 32
        assert sniff_image(data) == ("heic", "image/heic"), brand


def test_unsupported_format_mentions_heic(env):
    response = _upload(env["client"], env["token"], env["event_id"], b"GIF89a....", "a.gif", "image/gif")

    assert response.status_code == 400
    assert "HEIC" in response.json()["detail"]


def test_media_route_rejects_other_names(env):
    client = env["client"]

    for name in ("..%2F..%2Fapp.db", "app.db", "event-1-zzzzzzzzzzzz.png", "x.png"):
        assert client.get(f"/media/events/{name}").status_code == 404
