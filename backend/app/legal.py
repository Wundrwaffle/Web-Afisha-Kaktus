"""Юридические документы: страницы по коротким адресам + скачивание PDF.

ТЗ требует, чтобы `/terms`, `/privacy`, `/cookies` и `/recommendations`
открывались без авторизации и содержали действующую редакцию документа.
Поэтому по короткому адресу отдаём HTML-страницу с полным текстом (её видит
и человек, и проверяющий), а рядом кладём исходный PDF на скачивание по
`/legal/<slug>.pdf`.

HTML собирается из текстов в `docs/legal/src/*.md` скриптом
`backend/build_legal_pages.py`; PDF — оригиналы документов в `docs/legal/`.
Оба вида файлов отдаются FileResponse-ом, а не статикой: StaticFiles отдал бы
имя файла на диске, а нам нужны читаемые имена при скачивании.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

LEGAL_DIR = Path(__file__).resolve().parents[2] / "docs" / "legal"

# slug в адресе → название документа (для логи/тестов; текст лежит в файле)
LEGAL_TITLES: dict[str, str] = {
    "terms": "Пользовательское соглашение",
    "privacy": "Политика конфиденциальности",
    "cookies": "Политика cookie",
    "recommendations": "Правила применения рекомендательных технологий",
}

LEGAL_DOCS: dict[str, tuple[str, str]] = {
    slug: (f"{slug}.html", f"{title} — чотамзавтра.рф")
    for slug, title in LEGAL_TITLES.items()
}

PDF_PREFIX = "legal/"


def _file(slug: str, suffix: str) -> Path:
    if slug not in LEGAL_DOCS:
        raise HTTPException(status_code=404, detail="Document not found")
    path = LEGAL_DIR / f"{slug}.{suffix}"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Document not found")
    return path


def legal_document(slug: str) -> FileResponse:
    """HTML-страница документа по короткому адресу."""
    return FileResponse(_file(slug, "html"), media_type="text/html; charset=utf-8")


def download_legal_document(slug: str) -> FileResponse:
    """PDF-версия: тот же документ, оригинал от заказчика."""
    return FileResponse(
        _file(slug, "pdf"),
        media_type="application/pdf",
        filename=LEGAL_DOCS[slug][1] + ".pdf",
    )


def offer_redirect() -> RedirectResponse:
    """/offer не существует как отдельный документ: ТЗ требует вести на /terms."""
    return RedirectResponse(url="/terms", status_code=301)


def register_legal_routes(app: FastAPI) -> None:
    for slug in LEGAL_DOCS:
        app.add_api_route(
            f"/{slug}",
            partial(legal_document, slug=slug),
            methods=["GET"],
            name=f"legal-{slug}",
            include_in_schema=False,
        )
        app.add_api_route(
            f"/{PDF_PREFIX}{slug}.pdf",
            partial(download_legal_document, slug=slug),
            methods=["GET"],
            name=f"legal-{slug}-pdf",
            include_in_schema=False,
        )
    app.add_api_route(
        "/offer",
        offer_redirect,
        methods=["GET"],
        name="legal-offer-redirect",
        include_in_schema=False,
    )
