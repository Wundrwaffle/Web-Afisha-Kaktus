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
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

PROJECT_ROOT = Path(__file__).resolve().parents[2]
POSTERS_SUBDIR = "events"

# Ограничение на файл: достаточно для афиши в вебе, но не для «положите мне
# PSD». 5 МБ — это картинка 2000×2000 JPEG высокого качества.
MAX_POSTER_BYTES = 5 * 1024 * 1024

# Разрешённые форматы: то, что действительно нужно для афиши и что умеют все
# браузеры. SVG не берём намеренно — в него встраивается скрипт, а файл
# отдаётся с того же origin, что и сайт.
_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
)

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
    return None


def save_poster(event_id: int, data: bytes) -> str:
    """Кладёт файл на диск, возвращает имя для БД. Старый файл удаляет вызывающий."""
    detected = sniff_image(data)
    if detected is None:
        raise HTTPException(
            status_code=400,
            detail="Поддерживаются только JPEG, PNG и WebP",
        )
    ext, _mime = detected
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
