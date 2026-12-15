"""One-shot parser with no credentials, tools or network adapters."""

import io, json, sys, posixpath
from zipfile import ZipFile
from core.files.validation import xml, validate, MIMES, MAX_BYTES, UploadRejected

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def parse(kind, data):
    validate("input." + kind, MIMES[kind], data)
    lines = []
    warnings = []
    if kind == "txt":
        lines = [data.decode("utf-8-sig")]
    elif kind == "pdf":
        import pdfplumber

        with pdfplumber.open(io.BytesIO(data)) as pdf:
            # Resolve the parsed catalogue as well as screening raw names.
            if any(
                k in pdf.doc.catalog for k in ["OpenAction", "AA", "AcroForm", "Names"]
            ):
                raise UploadRejected("active_pdf")
            if len(pdf.pages) > 100:
                raise UploadRejected("page_limit")
            for i, page in enumerate(pdf.pages):
                text = page.extract_text() or ""
                if not text.strip():
                    warnings.append("page_requires_ocr")
                lines.extend([f"Страница {i+1}", text])
                if page.images:
                    warnings.append("images_require_visual_review")
    else:
        with ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if any("/media/" in n or "/charts/" in n for n in names):
                warnings.append("images_require_visual_review")
            if kind == "docx":
                main = xml(archive.read("word/document.xml"))
                body = main.find(W + "body")
                if body is None:
                    raise UploadRejected("empty_document")
                for node in body:
                    if node.tag == W + "tbl":
                        for row in node.findall(W + "tr"):
                            lines.append(
                                " | ".join(
                                    "".join(n.text or "" for n in cell.iter(W + "t"))
                                    for cell in row.findall(W + "tc")
                                )
                            )
                    else:
                        lines.append("".join(n.text or "" for n in node.iter(W + "t")))
                for name in names:
                    if name.startswith(
                        (
                            "word/header",
                            "word/footer",
                            "word/footnotes",
                            "word/endnotes",
                        )
                    ) and name.endswith(".xml"):
                        lines.extend(
                            "".join(n.text or "" for n in p.iter(W + "t"))
                            for p in xml(archive.read(name)).iter(W + "p")
                        )
                if main.findall(".//" + W + "instrText"):
                    warnings.append("dynamic_fields_require_review")
            else:
                presentation = xml(archive.read("ppt/presentation.xml"))
                rels = {
                    r.get("Id"): r.get("Target")
                    for r in xml(archive.read("ppt/_rels/presentation.xml.rels"))
                }
                slides = presentation.findall(".//" + P + "sldId")
                if not 1 <= len(slides) <= 100:
                    raise UploadRejected("page_limit")
                for i, slide in enumerate(slides):
                    target = rels.get(slide.get(R + "id"), "")
                    name = posixpath.normpath(
                        target.lstrip("/")
                        if target.startswith("/")
                        else "ppt/" + target
                    )
                    if not name.startswith("ppt/slides/") or name not in names:
                        raise UploadRejected("invalid_slide_order")
                    root = xml(archive.read(name))
                    tree = root.find(".//" + P + "spTree")
                    lines.append(f"Слайд {i+1}")
                    for shape in tree if tree is not None else []:
                        tables = shape.findall(".//" + A + "tbl")
                        if tables:
                            for table in tables:
                                for row in table.findall(A + "tr"):
                                    lines.append(
                                        " | ".join(
                                            " ".join(
                                                t.text or "" for t in cell.iter(A + "t")
                                            )
                                            for cell in row.findall(A + "tc")
                                        )
                                    )
                        else:
                            lines.extend(
                                "".join(t.text or "" for t in p.iter(A + "t"))
                                for p in shape.iter(A + "p")
                            )
                for name in names:
                    if name.startswith("ppt/notesSlides/notesSlide") and name.endswith(
                        ".xml"
                    ):
                        lines.extend(
                            "".join(t.text or "" for t in p.iter(A + "t"))
                            for p in xml(archive.read(name)).iter(A + "p")
                        )
    text = "\n".join(p for p in lines if p.strip())
    if not text.strip():
        raise UploadRejected("no_extractable_text")
    if len(text) > 50000:
        raise UploadRejected("extracted_text_limit")
    return {"text": text, "warnings": sorted(set(warnings))}


def main():
    import socket, resource

    def no_network(*args, **kwargs):
        raise RuntimeError("Network disabled")

    socket.socket.connect = no_network
    socket.socket.connect_ex = no_network
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1000000, 1000000))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    result = parse(sys.argv[1], data)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stderr.write("extraction_failed\n")
        raise SystemExit(1)
