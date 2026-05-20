"""
Text extraction from artifact files (PDF, PPTX, DOCX, EML).
Returns plain text, truncated to MAX_CHARS to keep context manageable.
"""

import email
import logging
from pathlib import Path

log = logging.getLogger(__name__)

MAX_CHARS = 12_000


def extract(file_path: str) -> str:
    ext = Path(file_path).suffix.lower()
    try:
        if ext == ".pdf":
            return _pdf(file_path)
        if ext == ".pptx":
            return _pptx(file_path)
        if ext == ".docx":
            return _docx(file_path)
        if ext == ".eml":
            return _eml(file_path)
    except Exception as e:
        log.warning("extractor: %s — %s", file_path, e)
    return ""


def _pdf(path: str) -> str:
    import pdfplumber
    parts = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if text:
                parts.append(text.strip())
    return _trim("\n\n".join(parts))


def _pptx(path: str) -> str:
    from pptx import Presentation
    parts = []
    prs = Presentation(path)
    for slide in prs.slides:
        slide_texts = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    line = " ".join(run.text for run in para.runs).strip()
                    if line:
                        slide_texts.append(line)
        if slide_texts:
            parts.append("\n".join(slide_texts))
    return _trim("\n\n---\n\n".join(parts))


def _docx(path: str) -> str:
    from docx import Document
    doc = Document(path)
    parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    return _trim("\n\n".join(parts))


def _eml(path: str) -> str:
    with open(path, "rb") as f:
        msg = email.message_from_bytes(f.read())
    parts = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            parts.append(payload.decode(msg.get_content_charset() or "utf-8", errors="replace"))
    return _trim("\n\n".join(parts))


def _trim(text: str) -> str:
    text = text.strip()
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n[...текст обрезан...]"
    return text
