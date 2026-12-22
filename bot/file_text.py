"""Текст из файлов клиента: .txt, .docx, .pdf (issues.md #45).

Только извлечение — что в тексте, решает bot/methodics.py (модель) и код. Модуль чистый: ни модели, ни БД, ни
Telegram. Функции блокирующие (чтение диска, разбор PDF) — agent вызывает их в asyncio.to_thread.
Любая ошибка → None: файл просто не прочитан, ход идёт как раньше.
"""
import logging
import re
import zipfile
from html import unescape
from pathlib import Path

logger = logging.getLogger(__name__)
logging.getLogger("pypdf").setLevel(logging.ERROR)   # битый PDF — одна строка от нас, не поток предупреждений

READABLE_EXTENSIONS = (".txt", ".docx", ".pdf")
FILE_TEXT_LIMIT = 8000          # символов текста одного файла, которые уходят модели
MIN_TEXT_CHARS = 40             # меньше — считаем, что текста нет (скан, пустой файл)
_MAX_DOCX_XML_BYTES = 8_000_000  # не распаковываем «zip-бомбу» целиком
_MAX_TXT_BYTES = 2_000_000
_MAX_PDF_PAGES = 40


def is_readable(path: str) -> bool:
    return Path(path).suffix.lower() in READABLE_EXTENSIONS


def _clean(text: str, limit: int) -> str | None:
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    if len(re.sub(r"\W", "", text)) < MIN_TEXT_CHARS:
        return None
    return text[:limit]


def _txt(path: Path) -> str:
    raw = path.read_bytes()[:_MAX_TXT_BYTES]
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _docx(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        with archive.open("word/document.xml") as part:
            xml = part.read(_MAX_DOCX_XML_BYTES).decode("utf-8", errors="ignore")
    xml = re.sub(r"<w:tab\s*/>", " ", xml)
    xml = re.sub(r"</w:p>|<w:br\s*/>|</w:tr>", "\n", xml)
    xml = re.sub(r"</w:tc>", " | ", xml)
    return unescape(re.sub(r"<[^>]+>", "", xml))


def _pdf(path: Path, limit: int) -> str:
    from pypdf import PdfReader   # импорт здесь: без pypdf остальные форматы читаются

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            return ""
    parts, total = [], 0
    for page in reader.pages[:_MAX_PDF_PAGES]:
        text = page.extract_text() or ""
        parts.append(text)
        total += len(text)
        if total >= limit:
            break
    return "\n".join(parts)


def extract_text(path: str, limit: int = FILE_TEXT_LIMIT) -> str | None:
    """Текст файла (не длиннее limit) или None: формат не читаем, текста нет (скан), файл битый."""
    p = Path(path)
    suffix = p.suffix.lower()
    try:
        if suffix == ".txt":
            raw = _txt(p)
        elif suffix == ".docx":
            raw = _docx(p)
        elif suffix == ".pdf":
            raw = _pdf(p, limit)
        else:
            return None
    except Exception as exc:
        logger.info("file_text: could not read %s (%s)", p.name, type(exc).__name__)
        return None
    return _clean(raw, limit)
