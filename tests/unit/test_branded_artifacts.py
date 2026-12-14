import io
from zipfile import ZipFile
import pytest
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from pptx import Presentation
from branding.artifacts import Section, build_docx, build_pptx
from branding.profile import PROFILE, artifact_guidance, ASSETS


def test_docx_uses_brand_styles_logo_and_draft_metadata():
    data = build_docx(
        "Пример материала", (Section("Раздел", ("Текст на русском языке.",)),)
    )
    doc = Document(io.BytesIO(data))
    assert doc.styles["Normal"].font.name == "Open Sans"
    assert doc.styles["Normal"].font.size.pt == 11
    assert doc.styles["Title"].font.color.rgb.__str__() == "FF5A1A"
    assert doc.styles["Title"].paragraph_format.alignment == WD_ALIGN_PARAGRAPH.LEFT
    assert "ideco-brand-style/1.0" in doc.core_properties.identifier
    assert "Черновик" in "\n".join(p.text for p in doc.paragraphs)
    with ZipFile(io.BytesIO(data)) as z:
        assert (ASSETS / "ideco-logo-orange.png").read_bytes() in [
            z.read(n) for n in z.namelist() if n.startswith("word/media/")
        ]


def test_letter_requires_template_and_preserves_headers_while_replacing_body(tmp_path):
    sections = (Section("Тема", ("Содержание письма.",)),)
    with pytest.raises(ValueError):
        build_docx("Письмо", sections, kind="letter")
    original = Document()
    original.sections[0].header.paragraphs[0].text = "Template header"
    original.sections[0].footer.paragraphs[0].text = "Template footer"
    original.add_paragraph("Old body must not survive")
    original.add_table(rows=1, cols=1).cell(0, 0).text = "Old table"
    path = tmp_path / "letter.docx"
    original.save(path)
    result = Document(
        io.BytesIO(
            build_docx(
                "ИНФОРМАЦИОННОЕ ПИСЬМО", sections, kind="letter", template_path=path
            )
        )
    )
    assert result.sections[0].header.paragraphs[0].text == "Template header"
    assert result.sections[0].footer.paragraphs[0].text == "Template footer"
    assert "Old body" not in "\n".join(p.text for p in result.paragraphs)
    assert not result.tables
    assert result.paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER


def test_new_deck_keeps_long_content_across_slides_and_uses_official_logo():
    content = " ".join(f"Пункт{i}" for i in range(500))
    data = build_pptx("Проверка оформления", (Section("Длинный раздел", (content,)),))
    deck = Presentation(io.BytesIO(data))
    assert len(deck.slides) > 2
    text = " ".join(
        sh.text for sl in deck.slides for sh in sl.shapes if sh.has_text_frame
    )
    for i in range(500):
        assert f"Пункт{i}" in text
    assert "Черновик" in text
    assert "ideco-brand-style/1.0" in deck.core_properties.identifier
    for slide in deck.slides:
        assert any(
            getattr(sh, "image", None)
            and sh.image.blob == (ASSETS / "ideco-logo-orange.png").read_bytes()
            for sh in slide.shapes
        )
        for shape in slide.shapes:
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    for run in p.runs:
                        assert run.font.name == "Manrope"


def test_design_guidance_covers_all_artifact_formats_without_claiming_review():
    guidance = artifact_guidance()
    assert set(guidance["formats"]) == {"html", "pdf", "docx", "pptx", "graphics"}
    assert (
        guidance["profile"]["rules"]["brand_approval_implies_content_approval"] is False
    )
    assert guidance["profile"]["rules"]["master_presentation_status"] == "not_supplied"


def test_excessive_or_empty_artifact_content_is_rejected():
    for build in [build_docx, build_pptx]:
        with pytest.raises(ValueError):
            build(" ", ())
        with pytest.raises(ValueError):
            build("x" * 151, (Section("a", ("b",)),))


def test_wide_glyph_lines_fit_the_presentation_text_area():
    from PIL import ImageFont

    data = build_pptx("W" * 150, (Section("W" * 150, ("W" * 500,)),))
    deck = Presentation(io.BytesIO(data))
    for slide in deck.slides:
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            for paragraph in shape.text_frame.paragraphs:
                for run in paragraph.runs:
                    name = (
                        "Manrope-Bold.ttf" if run.font.bold else "Manrope-Regular.ttf"
                    )
                    font = ImageFont.truetype(
                        str(ASSETS / "fonts/manrope" / name),
                        size=round(run.font.size.pt * 4),
                    )
                    assert font.getlength(run.text) / 4 <= shape.width / 914400 * 72


def test_docx_explicit_brand_fonts_override_default_office_theme():
    from docx.oxml.ns import qn

    doc = Document(
        io.BytesIO(build_docx("Заголовок", (Section("Раздел", ("Текст.",)),)))
    )
    for name in ["Normal", "Title", "Heading 1", "Heading 2"]:
        fonts = doc.styles[name]._element.rPr.rFonts
        assert not any("theme" in key.lower() for key in fonts.attrib)
        assert fonts.get(qn("w:cs")) == "Open Sans"


def test_docx_does_not_inherit_the_default_blue_office_title_border():
    from docx.oxml.ns import qn

    doc = Document(
        io.BytesIO(build_docx("Заголовок", (Section("Раздел", ("Текст.",)),)))
    )
    assert doc.styles["Title"]._element.pPr.find(qn("w:pBdr")) is None
