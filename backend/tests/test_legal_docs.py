"""Юридические документы по коротким адресам.

Проверяем то, что требует ТЗ и что легко сломать:
- /terms, /privacy, /cookies, /recommendations отдают HTML-страницу без авторизации;
- на странице лежит действующая редакция, а не заглушка;
- PDF-версия того же документа скачивается с читаемым русским именем;
- /offer не существует отдельным документом и редиректит на /terms (301);
- в публичном режиме static-mount на «/» не перехватывает эти адреса.
"""
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.legal import LEGAL_DIR, LEGAL_TITLES
from app.main import create_app

DOC_SLUGS = ["terms", "privacy", "cookies", "recommendations"]

# Слова, которых не должно быть в опубликованном документе: иначе проверяющий
# увидит, что редакция не вступила в силу.
PLACEHOLDER_MARKERS = ("заглушк", "черновик", "не вступил", "техническая заглушка")


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'legal.sqlite3'}"


@pytest.fixture
def client(db_url):
    return TestClient(create_app(database_url=db_url))


def _download_name(response) -> str:
    """Имя файла из Content-Disposition (RFC 5987, utf-8''...)."""
    disposition = response.headers["content-disposition"]
    encoded = disposition.split("filename*=utf-8''", 1)[1].strip()
    return unquote(encoded.strip('"'))


def test_all_legal_documents_present_on_disk():
    missing = [
        f"{slug}.{suffix}"
        for slug in DOC_SLUGS
        for suffix in ("html", "pdf")
        if not (LEGAL_DIR / f"{slug}.{suffix}").is_file()
    ]
    assert missing == [], f"нет файлов документов: {missing}"


@pytest.mark.parametrize("slug", DOC_SLUGS)
def test_document_page_is_public_html(client, slug):
    response = client.get(f"/{slug}")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert LEGAL_TITLES[slug] in body
    assert "Действующая редакция" in body
    # Полный текст, а не пара абзацев-заглушек.
    assert len(body) > 15_000
    assert len(body.split("<p>")) > 20


@pytest.mark.parametrize("slug", DOC_SLUGS)
def test_document_page_has_no_placeholder_markers(client, slug):
    body = client.get(f"/{slug}").text.lower()

    found = [marker for marker in PLACEHOLDER_MARKERS if marker in body]
    assert found == [], f"в документе {slug} остались следы заглушки: {found}"


@pytest.mark.parametrize("slug", DOC_SLUGS)
def test_pdf_version_is_downloadable(client, slug):
    response = client.get(f"/legal/{slug}.pdf")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert response.headers["content-disposition"].startswith("attachment")


@pytest.mark.parametrize("slug", DOC_SLUGS)
def test_pdf_download_name_is_human_readable(client, slug):
    name = _download_name(client.get(f"/legal/{slug}.pdf"))

    assert name.endswith(".pdf")
    assert "чотамзавтра.рф" in name
    assert "черновик" not in name.lower()


def test_offer_redirects_to_terms(client):
    response = client.get("/offer", follow_redirects=False)

    assert response.status_code == 301
    assert response.headers["location"] == "/terms"


def test_public_mode_static_mount_does_not_shadow_documents(db_url):
    """В публичном режиме StaticFiles висит на «/» — роуты должны быть раньше."""
    client = TestClient(create_app(database_url=db_url, serve_static=True))

    response = client.get("/terms")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("slug", DOC_SLUGS)
def test_unknown_document_is_404(client, slug):
    assert client.get(f"/legal/{slug}-missing.pdf").status_code == 404


def test_documents_are_not_exposed_in_openapi(client):
    schema = client.get("/openapi.json").json()

    assert not [path for path in schema["paths"] if path in {f"/{s}" for s in DOC_SLUGS}]
