"""Сборка юридических страниц сайта из текстов документов.

Источники правды — markdown-файлы в `docs/legal/src/` (тексты вычитанных
документов, опубликованных без правок). Скрипт собирает из них самодостаточные
HTML-страницы в `docs/legal/`, которые бэкенд отдаёт по коротким адресам
`/terms`, `/privacy`, `/cookies`, `/recommendations` (см. `app/legal.py`).

Запуск (нужен только стандартный Python, сторонних зависимостей нет):

    python backend/build_legal_pages.py

Правки текста — только в `docs/legal/src/*.md`, затем пересборка. Ручные
правки в `docs/legal/*.html` потеряются: файлы генерируются.

Рядом с HTML лежат исходные PDF этих же документов (`docs/legal/<slug>.pdf`),
они отдаются как скачиваемые файлы. PDF — оригиналы, полученные от заказчика;
скрипт их не создаёт и не трогает.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "docs" / "legal" / "src"
OUT_DIR = ROOT / "docs" / "legal"

SITE = "чотамзавтра.рф"
SITE_URL = "https://чотамзавтра.рф"

# slug → (заголовок для <title> и шапки, подпись под заголовком)
DOCS: list[tuple[str, str, str]] = [
    (
        "terms",
        "Пользовательское соглашение",
        "Условия использования сайта и размещения событий. Документ не является публичной офертой.",
    ),
    (
        "privacy",
        "Политика конфиденциальности",
        "Порядок обработки и защиты персональных данных в соответствии с 152-ФЗ.",
    ),
    (
        "cookies",
        "Политика cookie",
        "Какие файлы cookie и записи локального хранилища использует сайт.",
    ),
    (
        "recommendations",
        "Правила применения рекомендательных технологий",
        "Какие данные и алгоритмы используются для подбора событий и как отказаться от персонализации.",
    ),
]

# Порядок ссылок в навигации между документами.
NAV_ORDER = ["terms", "privacy", "cookies", "recommendations"]

TERMINAL = ".!?;:»…"
LIST_MARKERS = ("- ", "* ")


def _inline(text: str) -> str:
    """Мини-markdown: экранирование, ссылки, жирный, курсив, <u>."""
    text = html.escape(text, quote=False)
    text = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)\)",
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}" rel="noopener">{m.group(1)}</a>',
        text,
    )
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", text)
    for tag in ("u", "b", "i", "strong", "em"):
        text = text.replace(f"&lt;{tag}&gt;", f"<{tag}>").replace(f"&lt;/{tag}&gt;", f"</{tag}>")
    return text


def _unwrap(text: str) -> str:
    """Текст без разметки — для оглавления и служебных проверок."""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = text.replace("**", "").replace("<u>", "").replace("</u>", "")
    return re.sub(r"\s+", " ", text).strip()


def _join_wrapped(lines: list[str]) -> list[str]:
    """Склеивает строки, разорванные переносом внутри абзаца.

    В PDF часть абзацев и даже заголовков переносится на следующую строку;
    после извлечения текста они выглядят как отдельные абзацы. Признак
    продолжения — предыдущая строка не заканчивается знаком конца фразы,
    а следующая начинается со строчной буквы или с «.

    Часть переносов в исходных PDF попала в текст через пустую строку
    («…обеспечение безопасности» / «аккаунта.»), поэтому сначала склеиваем
    такие пары, затем — обычные соседние строки.
    """
    joined: list[str] = list(lines)

    def _split_inside(prev: str, nxt: str) -> bool:
        """Строка продолжается, если рвётся внутри скобки или со строчной."""
        if not prev or not nxt or prev.lstrip().startswith("|"):
            return False
        if nxt.startswith(("|", "#", "- ", "* ")):
            return False
        if prev.count("(") > prev.count(")"):
            return True  # разрыв посреди вводной скобки — даже если дальше цифра
        if prev.startswith(LIST_MARKERS):
            return False
        return re.match(r"^[а-яёa-z(«]", nxt) is not None

    i = 0
    while i + 2 < len(joined):
        prev, gap, nxt = joined[i].rstrip(), joined[i + 1].strip(), joined[i + 2].lstrip()
        if not gap and not prev.endswith(TERMINAL) and _split_inside(prev, nxt):
            joined[i] = prev + " " + nxt
            del joined[i + 1 : i + 3]
            continue
        i += 1

    out: list[str] = []
    for raw in joined:
        line = raw.rstrip()
        prev = out[-1] if out else ""
        continues = (
            prev
            and line
            and not prev.endswith(TERMINAL)
            and _split_inside(prev, line.lstrip())
        )
        if continues:
            out[-1] = prev.rstrip() + " " + line.lstrip()
        else:
            out.append(line)
    return out


def _is_heading(text: str) -> bool:
    """Заголовок раздела — нумерация + КАПС (так размечены разделы в документах)."""
    body = re.sub(r"^\d+(\.\d+)*\.?\s*", "", text)
    return bool(re.search(r"[А-ЯЁA-Z]", body)) and body == body.upper() and len(body) >= 4


def _is_subhead(text: str) -> bool:
    """Подзаголовок-анонс списка: «3.1. При регистрации Пользователя:»."""
    return bool(re.match(r"^\d+(\.\d+)*\.?\s", text)) and text.rstrip().endswith(":") and len(text) < 90


def _table(rows: list[str]) -> str:
    """Таблица из строк вида «|a|b|»; вторая строка — разделитель."""
    cells = [[c.strip() for c in row.strip().strip("|").split("|")] for row in rows]
    sep = re.compile(r"^:?-{2,}:?$")
    if len(cells) > 1 and all(sep.match(c or "-") for c in cells[1]):
        head, body = cells[0], cells[2:]
    else:
        head, body = None, cells
    out = ['<div class="table-wrap"><table>']
    if head:
        out.append("<thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr></thead>")
    out.append("<tbody>")
    for row in body:
        out.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in row) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def render_article(md: str) -> tuple[str, list[tuple[str, str]]]:
    """Markdown документа → (HTML тела, оглавление)."""
    lines = _join_wrapped(md.split("\n"))
    body: list[str] = []
    toc: list[tuple[str, str]] = []
    first_heading_done = False
    i = 0
    list_mode: str | None = None

    def close_list() -> None:
        nonlocal list_mode
        if list_mode:
            body.append(f"</{list_mode}>")
            list_mode = None

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            close_list()
            i += 1
            continue

        # таблица
        if stripped.startswith("|"):
            close_list()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i])
                i += 1
            body.append(_table(rows))
            continue

        # заголовок
        m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m:
            close_list()
            text = m.group(2).strip()
            if _is_heading(text):
                plain = _unwrap(text)
                if not first_heading_done:
                    body.append(f"<h1>{_inline(text)}</h1>")
                    first_heading_done = True
                else:
                    anchor = f"s{len(toc) + 1}"
                    toc.append((anchor, plain))
                    body.append(f'<h2 id="{anchor}">{_inline(text)}</h2>')
            elif _is_subhead(text):
                body.append(f'<h3>{_inline(text)}</h3>')
            else:
                body.append(f"<p>{_inline(text)}</p>")
            i += 1
            continue

        # списки
        if stripped.startswith(LIST_MARKERS):
            if list_mode != "ul":
                close_list()
                body.append("<ul>")
                list_mode = "ul"
            body.append(f"<li>{_inline(stripped[2:].strip())}</li>")
            i += 1
            continue
        ol_prefix = re.compile(r"^\d+\.(?!\d)\s*")
        if ol_prefix.match(stripped):
            if list_mode != "ol":
                close_list()
                body.append("<ol>")
                list_mode = "ol"
            body.append(f"<li>{_inline(ol_prefix.sub('', stripped))}</li>")
            i += 1
            continue

        close_list()
        body.append(f"<p>{_inline(stripped)}</p>")
        i += 1

    close_list()
    return "\n".join(body), toc


PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — {site}</title>
<meta name="description" content="{description}">
<link rel="canonical" href="{site_url}/{slug}">
<link rel="icon" href="/brand/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/fonts/fonts.css">
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f8f9fa; --surface: #fff; --ink: #0b1a33; --ink-soft: #40506a;
    --muted: #69758a; --line: #e1e6ed; --accent: #0099ff; --accent-dark: #0079ca;
    --soft-blue: #eaf6ff; --deep: #0b1a33; --on-deep: #fff;
    --radius: 16px;
    --shadow: 0 18px 40px -28px rgba(11, 26, 51, .45);
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #0b1220; --surface: #111b2e; --ink: #f2f6fc; --ink-soft: #cad6e8;
      --muted: #93a1b8; --line: #22304a; --soft-blue: #16273d;
      --shadow: 0 18px 40px -28px rgba(0, 0, 0, .8);
    }}
  }}
  * {{ box-sizing: border-box; }}
  html {{ -webkit-text-size-adjust: 100%; }}
  body {{
    margin: 0; background: var(--bg); color: var(--ink);
    font: 400 16px/1.65 var(--font-body); padding-bottom: 48px;
  }}
  a {{ color: var(--accent-dark); text-underline-offset: 2px; }}
  .wrap {{ max-width: 980px; margin: 0 auto; padding: 0 20px; }}
  header.site {{
    border-bottom: 1px solid var(--line); background: var(--surface);
    padding: 14px 0; margin-bottom: 28px;
  }}
  header.site .wrap {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }}
  .brand {{ font: 800 17px/1.1 var(--font-heading); letter-spacing: -.01em; color: var(--ink); text-decoration: none; }}
  .brand span {{ color: var(--accent); }}
  .back {{ font-size: 13.5px; color: var(--muted); text-decoration: none; }}
  .back:hover {{ color: var(--accent-dark); }}
  .head {{ margin-bottom: 22px; }}
  .eyebrow {{ font: 700 11px/1 var(--font-heading); letter-spacing: .14em; text-transform: uppercase; color: var(--accent-dark); margin-bottom: 10px; }}
  h1.doc-title {{ font: 800 clamp(26px, 4.4vw, 40px)/1.08 var(--font-heading); margin: 0 0 10px; letter-spacing: -.02em; }}
  .doc-sub {{ margin: 0; color: var(--muted); font-size: 15px; max-width: 70ch; }}
  .doc-actions {{ display: flex; gap: 10px; flex-wrap: wrap; margin-top: 18px; }}
  .btn {{
    display: inline-flex; align-items: center; gap: 8px; padding: 10px 16px; border-radius: 12px;
    font: 600 13.5px/1 var(--font-body); text-decoration: none; border: 1px solid transparent;
  }}
  .btn-primary {{ background: var(--accent); color: #fff; }}
  .btn-primary:hover {{ background: var(--accent-dark); }}
  .btn-ghost {{ background: var(--surface); color: var(--ink); border-color: var(--line); }}
  .btn-ghost:hover {{ border-color: var(--accent); color: var(--accent-dark); }}
  .layout {{ display: grid; grid-template-columns: 1fr; gap: 26px; align-items: start; }}
  @media (min-width: 940px) {{ .layout {{ grid-template-columns: 250px minmax(0, 1fr); }} }}
  nav.toc {{
    background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 16px 18px; box-shadow: var(--shadow); font-size: 13.5px;
  }}
  @media (min-width: 940px) {{ nav.toc {{ position: sticky; top: 20px; max-height: calc(100vh - 40px); overflow: auto; }} }}
  nav.toc b {{ display: block; font: 700 11px/1 var(--font-heading); letter-spacing: .12em; text-transform: uppercase; color: var(--muted); margin-bottom: 10px; }}
  nav.toc ol {{ list-style: none; margin: 0; padding: 0; counter-reset: toc; }}
  nav.toc li {{ margin-bottom: 7px; }}
  nav.toc a {{ color: var(--ink-soft); text-decoration: none; }}
  nav.toc a:hover {{ color: var(--accent-dark); }}
  article.doc {{
    background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
    padding: clamp(20px, 3.4vw, 44px); box-shadow: var(--shadow);
    overflow-wrap: break-word;
  }}
  article.doc h1 {{ font: 800 clamp(22px, 3vw, 30px)/1.15 var(--font-heading); margin: 0 0 18px; }}
  article.doc h2 {{
    font: 800 clamp(17px, 2.2vw, 21px)/1.25 var(--font-heading); margin: 34px 0 12px;
    padding-top: 16px; border-top: 1px solid var(--line); scroll-margin-top: 16px;
  }}
  article.doc h1 + h2, article.doc h2:first-of-type {{ border-top: 0; padding-top: 0; margin-top: 22px; }}
  article.doc h3 {{ font: 700 15.5px/1.4 var(--font-heading); margin: 22px 0 8px; color: var(--ink); }}
  article.doc p {{ margin: 0 0 12px; }}
  article.doc ul, article.doc ol {{ margin: 0 0 14px; padding-left: 22px; }}
  article.doc li {{ margin-bottom: 6px; }}
  article.doc strong {{ font-weight: 700; }}
  .table-wrap {{ overflow-x: auto; margin: 0 0 18px; }}
  article.doc table {{ border-collapse: collapse; width: 100%; font-size: 14px; min-width: 460px; }}
  article.doc th, article.doc td {{ border: 1px solid var(--line); padding: 9px 11px; text-align: left; vertical-align: top; }}
  article.doc th {{ background: var(--soft-blue); font: 700 13px/1.35 var(--font-heading); }}
  footer.site {{ margin-top: 34px; border-top: 1px solid var(--line); padding-top: 20px; color: var(--muted); font-size: 13px; }}
  footer.site nav {{ display: flex; gap: 8px 18px; flex-wrap: wrap; margin-bottom: 12px; }}
  footer.site nav a {{ color: var(--ink-soft); text-decoration: none; }}
  footer.site nav a:hover {{ color: var(--accent-dark); }}
  footer.site p {{ margin: 0 0 6px; }}
  @media print {{
    header.site, nav.toc, .doc-actions, footer.site nav {{ display: none !important; }}
    body {{ background: #fff; color: #000; }}
    article.doc {{ border: 0; box-shadow: none; padding: 0; }}
    article.doc h2 {{ page-break-after: avoid; }}
  }}
</style>
</head>
<body>
<header class="site">
  <div class="wrap">
    <a class="brand" href="/">что у нас там <span>завтра</span></a>
    <a class="back" href="/">← На главную</a>
  </div>
</header>
<main class="wrap">
  <div class="head">
    <div class="eyebrow">Документы сайта</div>
    <h1 class="doc-title">{title}</h1>
    <p class="doc-sub">{description}</p>
    <div class="doc-actions">
      <a class="btn btn-primary" href="/legal/{slug}.pdf" download>Скачать PDF</a>
      <a class="btn btn-ghost" href="/">Открыть афишу</a>
    </div>
  </div>
  <div class="layout">
    {toc}
    <article class="doc">
{article}
    </article>
  </div>
  <footer class="site">
    <nav>{docnav}</nav>
    <p>Оператор: Осмольский Егор Александрович, ИНН 422193686126, самозанятый (НПД), г. Новокузнецк.</p>
    <p>Почта для обращений: <a href="mailto:chetamzavtra@ya.ru">chetamzavtra@ya.ru</a></p>
    <p><a href="{site_url}/">{site}</a> · документ опубликован на сайте, PDF-версия доступна по ссылке выше.</p>
  </footer>
</main>
</body>
</html>
"""


def build_doc(slug: str, title: str, description: str) -> Path:
    md_path = SRC_DIR / f"{slug}.md"
    if not md_path.is_file():
        raise SystemExit(f"нет исходника текста: {md_path}")
    article, toc = render_article(md_path.read_text(encoding="utf-8"))

    toc_html = ""
    if toc:
        items = "".join(f'<li><a href="#{anchor}">{html.escape(plain)}</a></li>' for anchor, plain in toc)
        toc_html = f'<nav class="toc" aria-label="Содержание"><b>Содержание</b><ol>{items}</ol></nav>'

    docnav = "".join(
        f'<a href="/{s}">{html.escape(t)}</a>'
        for s, t, _ in DOCS
        if s != slug
    )

    out = PAGE.format(
        title=html.escape(title),
        description=html.escape(description),
        article=article,
        toc=toc_html,
        docnav=docnav,
        slug=slug,
        site=SITE,
        site_url=SITE_URL,
    )
    out_path = OUT_DIR / f"{slug}.html"
    out_path.write_text(out, encoding="utf-8")
    return out_path


def main() -> None:
    for slug, title, description in DOCS:
        path = build_doc(slug, title, description)
        print(f"{path.relative_to(ROOT)}  ({path.stat().st_size} байт)")


if __name__ == "__main__":
    main()
