"""Build a lightweight local knowledge index for CozyMind.

Usage:
    python3 scripts/build_knowledge_index.py path/to/book.txt
    python3 scripts/build_knowledge_index.py book1.docx book2.md --output knowledge/index.json

Supported input formats:
    - .txt
    - .md
    - .docx
    - .pdf (requires `pypdf`)
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import zipfile
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from search_text import tokenize_for_search

DEFAULT_OUTPUT = ROOT_DIR / "knowledge" / "index.json"

LETTER_RE = re.compile(r"[A-Za-zА-Яа-яЁё]")
WHITESPACE_RE = re.compile(r"[ \t]+")
BLANK_LINES_RE = re.compile(r"\n{3,}")
PAGE_NUMBER_RE = re.compile(r"^\s*\d+\s*$", re.MULTILINE)
SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?%)\]»])")
SPACE_AFTER_OPEN_RE = re.compile(r"([(\[«])\s+")
HYPHEN_BETWEEN_WORDS_RE = re.compile(r"(?<=\w)\s*-\s*(?=\w)")
MULTI_SPACE_RE = re.compile(r" {2,}")
DISALLOWED_CHAR_RE = re.compile(r"[^0-9A-Za-zА-Яа-яЁё\s,.;:!?%()\[\]«»\"'/\-—…:+]")

SKIP_MARKERS = (
    "all rights reserved",
    "authorized translation",
    "published by",
    "все права защищены",
    "никакая часть",
)

LOW_VALUE_MARKERS = {
    "содержание": 0.35,
    "отзывы о книге": 0.45,
    "об авторах": 0.50,
    "благодарности": 0.55,
    "предисловие": 0.70,
    "список литературы": 0.55,
    "приложение": 0.70,
    "шкала депрессии бека": 0.65,
}


def tokenize(text: str) -> list[str]:
    return tokenize_for_search(text)


def normalize_inline_spacing(text: str) -> str:
    text = HYPHEN_BETWEEN_WORDS_RE.sub("-", text)
    text = SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    text = SPACE_AFTER_OPEN_RE.sub(r"\1", text)
    text = MULTI_SPACE_RE.sub(" ", text)
    return text.strip()


def clean_text(text: str) -> str:
    text = text.replace("\u00ad", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = DISALLOWED_CHAR_RE.sub(" ", text)
    text = PAGE_NUMBER_RE.sub("\n", text)
    text = WHITESPACE_RE.sub(" ", text)
    text = BLANK_LINES_RE.sub("\n\n", text)
    paragraphs = [normalize_inline_spacing(p) for p in text.split("\n\n")]
    paragraphs = [p for p in paragraphs if p]
    return "\n\n".join(paragraphs).strip()


def read_txt(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def read_docx(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        raw = archive.read("word/document.xml")
    root = ElementTree.fromstring(raw)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs: list[str] = []
    for para in root.findall(".//w:p", ns):
        parts = [node.text or "" for node in para.findall(".//w:t", ns)]
        line = "".join(parts).strip()
        if line:
            paragraphs.append(line)
    return "\n\n".join(paragraphs)


def clean_pdf_page_text(text: str) -> str:
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines()]
    nonempty = [line for line in lines if line]
    if not nonempty:
        return ""

    short_line_ratio = sum(1 for line in nonempty if len(tokenize(line)) <= 2) / len(nonempty)
    if short_line_ratio >= 0.55:
        page_text = " ".join(nonempty)
        return normalize_inline_spacing(page_text)

    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line:
            if current:
                paragraphs.append(normalize_inline_spacing(" ".join(current)))
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append(normalize_inline_spacing(" ".join(current)))

    return "\n\n".join(p for p in paragraphs if p)


def read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError(
            "Для PDF нужен пакет pypdf. Установи его или конвертируй книгу в .txt/.docx."
        ) from exc
    reader = PdfReader(str(path))
    pages: list[str] = []
    for page in reader.pages:
        page_text = clean_pdf_page_text(page.extract_text() or "")
        if page_text:
            pages.append(page_text)
    return "\n\n".join(pages)


def read_source(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        return read_txt(path)
    if suffix == ".docx":
        return read_docx(path)
    if suffix == ".pdf":
        return read_pdf(path)
    raise RuntimeError(f"Неподдерживаемый формат: {path.name}")


def split_paragraphs(text: str) -> list[str]:
    return [p.strip() for p in text.split("\n\n") if p.strip()]


def extract_title(text: str) -> str:
    cleaned = normalize_inline_spacing(text)
    if not cleaned:
        return "Фрагмент"

    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    for sentence in sentences[:3]:
        sentence = sentence.strip(" -\n")
        if len(tokenize(sentence)) >= 4:
            return sentence[:90]
    return " ".join(cleaned.split()[:14])[:90]


def uppercase_ratio(text: str) -> float:
    letters = LETTER_RE.findall(text)
    if not letters:
        return 0.0
    upper = sum(1 for ch in letters if ch.isupper())
    return upper / len(letters)


def is_low_value_chunk(text: str, chunk_index: int) -> bool:
    lower = text.lower()
    skip_hits = sum(1 for marker in SKIP_MARKERS if marker in lower)
    if skip_hits >= 2:
        return True
    if "содержание" in lower and lower.count("глава") >= 3:
        return True
    if chunk_index <= 6 and skip_hits >= 1:
        return True
    if chunk_index <= 6 and uppercase_ratio(text) >= 0.62:
        return True
    return False


def quality_weight(text: str) -> float:
    lower = text.lower()
    weight = 1.0
    for marker, factor in LOW_VALUE_MARKERS.items():
        if marker in lower:
            weight *= factor
    if "суицидаль" in lower:
        weight *= 0.88
    return weight


def chunk_text(text: str, chunk_size: int = 1200, overlap: int = 1) -> list[dict]:
    paragraphs = split_paragraphs(text)
    if not paragraphs:
        return []

    chunks: list[dict] = []
    current: list[str] = []
    current_len = 0
    index = 1

    for para in paragraphs:
        para_len = len(para)
        if current and current_len + para_len + 2 > chunk_size:
            chunk_text_value = "\n\n".join(current).strip()
            chunks.append(
                {
                    "index": index,
                    "title": extract_title(chunk_text_value),
                    "text": chunk_text_value,
                }
            )
            index += 1
            current = current[-overlap:] if overlap > 0 else []
            current_len = sum(len(item) for item in current)

        current.append(para)
        current_len += para_len + 2

    if current:
        chunk_text_value = "\n\n".join(current).strip()
        chunks.append(
            {
                "index": index,
                "title": extract_title(chunk_text_value),
                "text": chunk_text_value,
            }
        )

    return chunks


def build_index(files: Iterable[Path]) -> dict:
    files = list(files)
    chunks: list[dict] = []
    document_frequency: dict[str, int] = {}

    for source_path in files:
        raw_text = read_source(source_path)
        text = clean_text(raw_text)
        for chunk in chunk_text(text, overlap=0):
            if is_low_value_chunk(chunk["text"], chunk["index"]):
                continue
            terms: dict[str, int] = {}
            for token in tokenize(chunk["text"]):
                terms[token] = terms.get(token, 0) + 1
            if not terms:
                continue
            for token in terms:
                document_frequency[token] = document_frequency.get(token, 0) + 1
            chunks.append(
                {
                    "id": f"{source_path.stem}:{chunk['index']}",
                    "source": source_path.name,
                    "title": chunk["title"],
                    "text": chunk["text"],
                    "terms": terms,
                    "quality": quality_weight(chunk["text"]),
                }
            )

    total_chunks = max(len(chunks), 1)
    idf = {
        token: 1.0 + math.log((1.0 + total_chunks) / (1.0 + freq))
        for token, freq in document_frequency.items()
    }
    return {
        "version": 1,
        "chunk_count": len(chunks),
        "sources": [path.name for path in files],
        "idf": idf,
        "chunks": chunks,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build CozyMind knowledge index")
    parser.add_argument("inputs", nargs="+", help="Paths to .txt/.md/.docx/.pdf files")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help=f"Output JSON path (default: {DEFAULT_OUTPUT})",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    files = [Path(item).expanduser().resolve() for item in args.inputs]
    missing = [str(path) for path in files if not path.exists()]
    if missing:
        raise SystemExit("Файл не найден:\n" + "\n".join(missing))

    output_path = Path(args.output).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    index = build_index(files)
    output_path.write_text(
        json.dumps(index, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"Готово: {index['chunk_count']} фрагментов из {len(files)} файлов "
        f"сохранены в {output_path}"
    )


if __name__ == "__main__":
    main()
