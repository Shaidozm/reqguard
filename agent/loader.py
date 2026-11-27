"""Чтение входного документа: Markdown / TXT / PDF / DOCX / HTML.

Ядро без внешних зависимостей; для PDF используется pypdf (requirements.txt).
"""
from __future__ import annotations

import hashlib
import html
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Document:
    path: Path
    title: str
    text: str
    lines: list[str] = field(default_factory=list)
    sha256: str = ""
    fmt: str = ""

    def numbered(self) -> str:
        """Текст документа с номерами строк — для ссылок в отчёте."""
        return "\n".join(f"L{i:03d}: {ln}" for i, ln in enumerate(self.lines, 1))


class LoadError(RuntimeError):
    pass


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise LoadError(
            "Для чтения PDF установите зависимости: pip install -r requirements.txt"
        ) from exc
    reader = PdfReader(str(path))
    pages = []
    for i, page in enumerate(reader.pages, 1):
        txt = page.extract_text() or ""
        pages.append(f"<!-- страница {i} -->\n{txt}")
    text = "\n".join(pages)
    if not text.strip():
        raise LoadError("PDF не содержит извлекаемого текста (скан?). Нужен OCR.")
    return text


def _read_docx(path: Path) -> str:
    """DOCX без зависимостей: абзацы и строки таблиц из word/document.xml."""
    with zipfile.ZipFile(path) as zf:
        xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    out: list[str] = []
    for block in re.finditer(r"<w:(p|tr)[ >].*?</w:\1>", xml, flags=re.S):
        tag = block.group(1)
        if tag == "tr":
            cells = re.findall(r"<w:tc[ >].*?</w:tc>", block.group(0), flags=re.S)
            vals = [" ".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", c, flags=re.S)) for c in cells]
            out.append("| " + " | ".join(html.unescape(v).strip() for v in vals) + " |")
        else:
            # абзацы внутри таблиц уже учтены строкой таблицы
            t = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", block.group(0), flags=re.S))
            if t.strip():
                out.append(html.unescape(t))
    # убираем абзацы-дубликаты ячеек таблиц
    return "\n".join(out)


def _read_html(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.S | re.I)
    raw = re.sub(r"<br\s*/?>|</(p|div|li|tr|h\d)>", "\n", raw, flags=re.I)
    raw = re.sub(r"<[^>]+>", " ", raw)
    return html.unescape(raw)


def load_document(path: str | Path) -> Document:
    p = Path(path)
    if not p.exists():
        raise LoadError(f"Файл не найден: {p}")
    ext = p.suffix.lower()
    if ext == ".pdf":
        text, fmt = _read_pdf(p), "PDF"
    elif ext == ".docx":
        text, fmt = _read_docx(p), "DOCX"
    elif ext in (".html", ".htm"):
        text, fmt = _read_html(p), "HTML"
    else:
        text, fmt = p.read_text(encoding="utf-8-sig", errors="replace"), (
            "Markdown" if ext in (".md", ".markdown") else "Text"
        )
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = text.split("\n")
    title = next(
        (re.sub(r"^#+\s*", "", ln).strip() for ln in lines if ln.strip().startswith("#")),
        None,
    ) or next((ln.strip() for ln in lines if ln.strip()), p.stem)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    return Document(path=p, title=title, text=text, lines=lines, sha256=sha, fmt=fmt)
