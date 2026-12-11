"""Баннер (афиша) события: загрузка файла и отдача его по URL.

Организатор загружает картинку из формы события, мы храним её файлом на диске
и отдаём по `/media/events/<имя>`. В базе лежит только имя файла: путь к
каталогу зависит от машины (dev/прод), имя — нет.

Почему не принимаем файл как есть:
- расширение и Content-Type приходят от клиента и врут; формат определяем по
  сигнатуре файла, а не по имени и не по заголовку;
- имя файла тоже клиентское — генерируем своё (`event-<id>-<случайное>`),
  поэтому обойтись `../` в пути невозможно;
- размер ограничен: без лимита один загруженный файл на 200 МБ переполнит диск.

Каталог переопределяется `AFISHA_MEDIA_DIR` — тесты пишут в tmp, прод в `media/`.
"""

from __future__ import annotations

import os
import re
import secrets
from io import BytesIO
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

PROJECT_ROOT = Path(__file__).resolve().parents[2]
POSTERS_SUBDIR = "events"

# Ограничение на файл: достаточно для афиши в вебе, но не для «положите мне
# PSD». 5 МБ — это картинка 2000×2000 JPEG высокого качества.
MAX_POSTER_BYTES = 5 * 1024 * 1024

# HEIC пересохраняем в JPEG: этот формат отдаёт камера iPhone, а Chrome и
# Firefox его не рисуют вообще — то есть принять файл «как есть» значит
# положить на сайт картинку, которую у половины посетителей не видно.
# Длинную сторону ужимаем до 2400 px: на карточке баннер шириной ~400,
# в карточке события — до 1200, и 4032 px с телефона — это лишние мегабайты.
HEIC_MAX_SIDE = 2400
HEIC_JPEG_QUALITY = 88

# Разрешённые форматы: то, что действительно нужно для афиши и что умеют все
# браузеры. SVG не берём намеренно — в него встраивается скрипт, а файл
# отдаётся с того же origin, что и сайт.
_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
)

# HEIC/HEIF — это ISO BMFF: `....ftyp<brand>`. Бренды различаются кодеком
# (heic/heix — HEVC, mif1/msf1 — HEIF общего вида); принимаем весь семейный
# набор, декодер всё равно один.
_HEIC_BRANDS = {
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"heim",
    b"heis",
    b"hevm",
    b"hevs",
    b"mif1",
    b"msf1",
}

_MEDIA_TYPES = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}

# Имя файла генерируем сами, поэтому при отдаче можно требовать строгий формат
# и не беспокоиться о обходе каталога.
_NAME_RE = re.compile(r"^event-(\d+)-([0-9a-f]{12})\.(jpg|png|webp)$")


def media_root() -> Path:
    """Каталог медиа. Читаем env при каждом вызове: тесты подменяют его после импорта."""
    override = os.environ.get("AFISHA_MEDIA_DIR")
    if override:
        return Path(override)
    return PROJECT_ROOT / "media"


def posters_dir() -> Path:
    path = media_root() / POSTERS_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def sniff_image(data: bytes) -> tuple[str, str] | None:
    """Определяет формат по содержимому. Возвращает (расширение, MIME) или None."""
    for signature, ext, mime in _SIGNATURES:
        if data.startswith(signature):
            return ext, mime
    # WebP: RIFF....WEBP — четыре байта размера между метками.
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    # HEIC/HEIF: `....ftyp<brand>`, бренд сравниваем без учёта регистра — в
    # файлах встречается и `MIF1` в верхнем регистре.
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12].lower() in _HEIC_BRANDS:
        return "heic", "image/heic"
    return None


def _heic_to_jpeg(data: bytes) -> bytes:
    """Пересохраняет HEIC/HEIF в JPEG. Ошибки декодирования — 400, не 500."""
    try:
        import pillow_heif
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:  # pragma: no cover - зависит от окружения
        raise HTTPException(
            status_code=400,
            detail="HEIC пока не поддерживается — перешлите афишу в JPEG или PNG",
        ) from None

    pillow_heif.register_heif_opener()
    try:
        with Image.open(BytesIO(data)) as source:
            # exif_transpose обязателен: iPhone пишет ориентацию в EXIF, а не
            # поворачивает пиксели, и без него вертикальное фото ляжет боком.
            image = ImageOps.exif_transpose(source)
            image = image.convert("RGB")
            image.thumbnail((HEIC_MAX_SIDE, HEIC_MAX_SIDE))
            out = BytesIO()
            image.save(out, format="JPEG", quality=HEIC_JPEG_QUALITY, optimize=True)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="Файл повреждён или это не картинка",
        ) from None


def save_poster(event_id: int, data: bytes) -> str:
    """Кладёт файл на диск, возвращает имя для БД. Старый файл удаляет вызывающий."""
    detected = sniff_image(data)
    if detected is None:
        raise HTTPException(
            status_code=400,
            detail="Поддерживаются только JPEG, PNG, WebP и HEIC",
        )
    ext, _mime = detected
    if ext == "heic":
        # Декодируем и пересохраняем: браузеры HEIC не показывают, а JPEG
        # спокойно отдаётся и кэшируется. EXIF при этом теряется — для афиши
        # это плюс: в нём геометка места съёмки.
        data = _heic_to_jpeg(data)
        ext = "jpg"
    filename = f"event-{event_id}-{secrets.token_hex(6)}.{ext}"
    (posters_dir() / filename).write_bytes(data)
    return filename


def delete_poster(filename: str | None) -> None:
    """Удаляет файл, если он есть. Ошибки игнорируем: файл мог пропасть."""
    if not filename or not _NAME_RE.match(filename):
        return
    try:
        (posters_dir() / filename).unlink()
    except FileNotFoundError:
        pass


def poster_media_type(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1]
    return _MEDIA_TYPES.get(ext, "application/octet-stream")


def serve_poster(filename: str) -> FileResponse:
    """Отдача файла. Имя проверяем регуляркой — чужой путь сюда не пролезет."""
    if not _NAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="Not found")
    path = posters_dir() / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(
        path,
        media_type=poster_media_type(filename),
        headers={
            # Имя файла содержит случайную часть и не переиспользуется, поэтому
            # кэшировать можно навсегда: при замене баннера меняется URL.
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )


def register_media_routes(app: FastAPI) -> None:
    app.add_api_route(
        "/media/events/{filename}",
        serve_poster,
        methods=["GET"],
        name="media-event-poster",
        include_in_schema=False,
    )
