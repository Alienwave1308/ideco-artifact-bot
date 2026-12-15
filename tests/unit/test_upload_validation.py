import io
from zipfile import ZipFile
import pytest
from branding.artifacts import build_docx, Section
from core.files.validation import validate, UploadRejected
from core.files.extraction import extract

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_plain_text_and_docx_tables_are_not_silently_lost():
    from docx import Document

    data = build_docx("Учебный документ", [Section("Раздел", ("Текст с кириллицей.",))])
    document = Document(io.BytesIO(data))
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Параметр"
    table.cell(0, 1).text = "Значение"
    output = io.BytesIO()
    document.save(output)
    kind = validate("Учебный.docx", DOCX, output.getvalue())
    result = extract(kind, output.getvalue())
    assert (
        "Параметр | Значение" in result["text"]
        and "Текст с кириллицей." in result["text"]
    )
    assert "images_require_visual_review" in result["warnings"]
    assert (
        extract(validate("a.txt", "text/plain", "Привет".encode()), "Привет".encode())[
            "text"
        ]
        == "Привет"
    )


@pytest.mark.parametrize(
    "name,mime,data",
    [
        ("../file.txt", "text/plain", b"x"),
        ("a.pdf", "text/plain", b"x"),
        ("a.txt", "text/plain", b"\x00binary"),
        ("a.docm", DOCX, b"fake"),
        ("a.docx", DOCX, b"not-a-zip"),
        ("a.txt", "text/plain", b"a" * 5000001),
    ],
)
def test_wrong_format_names_and_sizes_are_rejected(name, mime, data):
    with pytest.raises(UploadRejected):
        validate(name, mime, data)


@pytest.mark.parametrize(
    "entry,data",
    [
        ("../escape", b"x"),
        ("word/vbaProject.bin", b"fake"),
        (
            "word/_rels/document.xml.rels",
            b'<Relationships><Relationship TargetMode="External" Target="https://example.invalid"/></Relationships>',
        ),
        (
            "word/document.xml",
            b'<!DOCTYPE x [<!ENTITY x SYSTEM "file:///private/file">]><x/>',
        ),
        ("bomb", b"0" * 2000001),
    ],
)
def test_archive_attacks_are_refused(entry, data):
    original = build_docx("Материал", [Section("Раздел", ("Текст.",))])
    out = io.BytesIO()
    from zipfile import ZIP_DEFLATED

    with ZipFile(io.BytesIO(original)) as src, ZipFile(
        out, "w", compression=ZIP_DEFLATED
    ) as dst:
        for name in src.namelist():
            if name != entry:
                dst.writestr(name, src.read(name))
        dst.writestr(entry, data)
    with pytest.raises(UploadRejected):
        validate("a.docx", DOCX, out.getvalue())


def test_pptx_slide_order_and_tables_are_extracted():
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    for value in ["Первый", "Второй"]:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        shape = slide.shapes.add_textbox(0, 0, Inches(4), Inches(1))
        shape.text = value
    table = (
        deck.slides[1].shapes.add_table(1, 2, 0, Inches(2), Inches(4), Inches(1)).table
    )
    table.cell(0, 0).text = "Ключ"
    table.cell(0, 1).text = "Значение"
    data = io.BytesIO()
    deck.save(data)
    result = extract(
        validate(
            "a.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            data.getvalue(),
        ),
        data.getvalue(),
    )
    assert result["text"].index("Первый") < result["text"].index("Второй")
    assert "Ключ | Значение" in result["text"]


def test_pdf_text_and_active_pdf_rejection():
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = b"BT /F1 12 Tf 20 250 Td (Synthetic product text) Tj ET"
    objects.append(
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream"
    )
    pdf = b"%PDF-1.4\n"
    offsets = [0]
    for i, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += str(i).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref = len(pdf)
    pdf += (
        b"xref\n0 6\n0000000000 65535 f \n"
        + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets[1:])
        + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n"
        + str(xref).encode()
        + b"\n%%EOF"
    )
    assert (
        "Synthetic product text"
        in extract(validate("a.pdf", "application/pdf", pdf), pdf)["text"]
    )
    with pytest.raises(UploadRejected):
        validate("a.pdf", "application/pdf", pdf + b" /J#53 (attack)")


def test_no_silent_truncation_of_large_text():
    with pytest.raises(UploadRejected):
        extract("txt", ("Продукт " * 10000).encode())
