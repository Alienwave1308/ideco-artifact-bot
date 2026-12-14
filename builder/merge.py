"""
PPTX merging, slide editing, and PDF conversion.

Merging strategy: copy each slide's XML + all related parts (images, etc.)
into a fresh Presentation. rId references in the copied XML are remapped to
the new relationship IDs so images survive the move.
"""

import asyncio
import copy
import io
import os
import tempfile
from pathlib import Path

from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.opc.packuri import PackURI

_LO_LOCK = asyncio.Lock()


def _find_libreoffice() -> str:
    import shutil
    for name in ("libreoffice", "soffice"):
        path = shutil.which(name)
        if path:
            return path
    for path in (
        "/usr/bin/libreoffice",
        "/usr/bin/soffice",
        "/usr/lib/libreoffice/program/soffice",
        "/opt/libreoffice/program/soffice",
        "/snap/bin/libreoffice",
    ):
        if os.path.exists(path):
            return path
    raise RuntimeError(
        "LibreOffice не найден на сервере. Установите: sudo apt install libreoffice"
    )

_PNS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_SUPPORTED = {".pptx", ".ppt"}


# ── Public API ────────────────────────────────────────────────────────────────

def merge_pptx(file_paths: list[str]) -> bytes:
    """Merge PPTX files into one. Returns PPTX bytes."""
    dest = Presentation()
    size_set = False

    for source_index, path in enumerate(file_paths, start=1):
        if not os.path.exists(path):
            continue
        if Path(path).suffix.lower() not in _SUPPORTED:
            continue
        try:
            src = Presentation(path)
            slides = list(src.slides)
            # Imported graphs include layouts, masters, themes and images. Their
            # original names collide with the destination and other decks.
            # Only filenames change, so relationship base directories stay valid.
            for part in src.part.package.iter_parts():
                part.partname = PackURI(
                    f"{part.partname.baseURI}/ideco_import{source_index}_{part.partname.filename}"
                )
            if not size_set:
                dest.slide_width = src.slide_width
                dest.slide_height = src.slide_height
                size_set = True
            for slide in slides:
                _copy_slide(dest, slide)
        except Exception:
            pass

    if len(dest.slides) == 0:
        raise RuntimeError("Не удалось добавить слайды из выбранных файлов")

    buf = io.BytesIO()
    dest.save(buf)
    return buf.getvalue()


def count_slides_in_file(path: str) -> int:
    try:
        return len(Presentation(path).slides)
    except Exception:
        return 0


def slide_count(pptx_bytes: bytes) -> int:
    return len(Presentation(io.BytesIO(pptx_bytes)).slides)


def remove_slides(pptx_bytes: bytes, indices: list[int]) -> bytes:
    """Remove slides by 1-based index. Returns updated PPTX bytes."""
    buf = io.BytesIO(pptx_bytes)
    prs = Presentation(buf)
    n = len(prs.slides)

    to_remove = sorted({i for i in indices if 1 <= i <= n}, reverse=True)
    for idx in to_remove:
        _remove_slide(prs, idx - 1)

    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


async def pptx_to_pdf(pptx_bytes: bytes) -> bytes:
    """Convert PPTX bytes → PDF bytes via LibreOffice."""
    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = os.path.join(tmpdir, "input.pptx")
        with open(src_path, "wb") as f:
            f.write(pptx_bytes)

        lo = _find_libreoffice()
        async with _LO_LOCK:
            proc = await asyncio.create_subprocess_exec(
                lo, "--headless", "--convert-to", "pdf",
                "--outdir", tmpdir, src_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=120)

        pdf_path = os.path.join(tmpdir, "input.pdf")
        if not os.path.exists(pdf_path):
            raise RuntimeError("LibreOffice не смог конвертировать файл")

        with open(pdf_path, "rb") as f:
            return f.read()


# ── Internal helpers ──────────────────────────────────────────────────────────

def _copy_slide(dest_prs: Presentation, src_slide) -> None:
    blank = dest_prs.slide_layouts[6]
    dest_slide = dest_prs.slides.add_slide(blank)
    # The source supplies its own layout; leaving the blank layout here creates
    # two layout relationships and makes slide.slide_layout ambiguous.
    for r_id, rel in list(dest_slide.part.rels.items()):
        if rel.reltype == RT.SLIDE_LAYOUT:
            dest_slide.part.drop_rel(r_id)

    # Copy all rels from source slide → destination slide, build rId map
    rId_map: dict[str, str] = {}
    for old_rId, rel in src_slide.part.rels.items():
        try:
            if rel.is_external:
                new_rId = dest_slide.part.relate_to(
                    rel.target_ref, rel.reltype, is_external=True
                )
            else:
                new_rId = dest_slide.part.relate_to(rel.target_part, rel.reltype)
            rId_map[old_rId] = new_rId
        except Exception:
            pass

    # Serialize source cSld (background + shapes), patch rId refs, replace in dest
    src_cSld = src_slide._element.find(f"{{{_PNS}}}cSld")
    if src_cSld is None:
        return

    new_cSld = copy.deepcopy(src_cSld)
    # Remap each reference exactly once: sequential string replacement can
    # accidentally rewrite a newly assigned rId as another old rId.
    for element in new_cSld.iter():
        for attribute, value in list(element.attrib.items()):
            if attribute.startswith(f"{{{_RNS}}}") and value in rId_map:
                element.set(attribute, rId_map[value])
    dest_cSld = dest_slide._element.find(f"{{{_PNS}}}cSld")
    if dest_cSld is not None:
        dest_slide._element.replace(dest_cSld, new_cSld)
    else:
        dest_slide._element.insert(0, new_cSld)


def _remove_slide(prs: Presentation, index: int) -> None:
    """Remove slide at 0-based index."""
    sldIdLst = prs.slides._sldIdLst
    slide_elem = sldIdLst[index]
    rId = slide_elem.get(f"{{{_RNS}}}id")
    sldIdLst.remove(slide_elem)
    if rId and rId in prs.part.rels._rels:
        del prs.part.rels._rels[rId]
