"""Brand-aware drafts from structured text, not an AI generator or approval gate.

These functions intentionally create new documents only. The existing PPTX merge
preserves approved source layouts. An official presentation master is still needed.
"""

from dataclasses import dataclass
import io
from pathlib import Path
from PIL import ImageFont
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Mm, Pt, RGBColor
from docx.oxml.ns import qn
from lxml import etree
from pptx import Presentation
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches, Pt as SlidePt
from pptx.dml.color import RGBColor as SlideColor
from branding.profile import ASSETS, PROFILE, STAMP


@dataclass(frozen=True)
class Section:
    title: str
    paragraphs: tuple[str, ...]


def _content(title, sections):
    sections = tuple(sections)
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title) > 150
        or not 1 <= len(sections) <= 30
        or any(
            not isinstance(s, Section)
            or not s.title.strip()
            or len(s.title) > 150
            or not 1 <= len(s.paragraphs) <= 30
            or any(not isinstance(p, str) or len(p) > 10000 for p in s.paragraphs)
            for s in sections
        )
    ):
        raise ValueError("Bounded structured text is required")
    return sections


def _hex(name):
    return PROFILE["colors"][name].lstrip("#")


def build_docx(title, sections, *, kind="report", template_path=None, draft=True):
    sections = _content(title, sections)
    if kind not in {"report", "letter"}:
        raise ValueError("Unsupported document kind")
    if kind == "letter":
        if template_path is None:
            raise ValueError("A supplied letter template is required")
        doc = Document(Path(template_path))
        for child in list(doc._element.body):
            if child.tag.rsplit("}", 1)[-1] != "sectPr":
                doc._element.body.remove(child)
    else:
        doc = Document()
        head = doc.sections[0].header.paragraphs[0]
        head.alignment = WD_ALIGN_PARAGRAPH.LEFT
        head.add_run().add_picture(str(ASSETS / "ideco-logo-orange.png"), width=Mm(40))
    page = doc.sections[0]
    page.page_width, page.page_height = Mm(210), Mm(297)
    page.top_margin, page.left_margin, page.right_margin, page.bottom_margin = (
        Mm(27.5),
        Mm(27.5),
        Mm(15),
        Mm(15),
    )
    if kind == "letter":
        page.header_distance, page.footer_distance = Mm(2.5), Mm(4.7)
    normal = doc.styles["Normal"]
    normal.font.name = PROFILE["fonts"]["document"]
    normal.font.size = Pt(11)
    normal.font.color.rgb = RGBColor.from_string(_hex("ink"))
    normal.paragraph_format.line_spacing = 1.08
    normal.paragraph_format.space_after = Pt(8)
    normal.paragraph_format.alignment = (
        WD_ALIGN_PARAGRAPH.JUSTIFY if kind == "letter" else WD_ALIGN_PARAGRAPH.LEFT
    )
    for name in ["Title", "Heading 1", "Heading 2"]:
        style = doc.styles[name]
        style.font.name = PROFILE["fonts"]["document"]
        style.font.bold = True
        style.font.color.rgb = RGBColor.from_string(
            _hex("orange" if name == "Title" else "deep_purple")
        )
        style.font.size = Pt(
            (12 if kind == "letter" else 20) if name == "Title" else 14
        )
        style.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT
    # Explicit fonts must also override theme and complex-script attributes;
    # otherwise Office renderers can silently substitute the default theme face.
    for name in ["Normal", "Title", "Heading 1", "Heading 2"]:
        fonts = doc.styles[name]._element.get_or_add_rPr().get_or_add_rFonts()
        for attribute in list(fonts.attrib):
            if "theme" in attribute.lower():
                del fonts.attrib[attribute]
        for script in ["ascii", "hAnsi", "eastAsia", "cs"]:
            fonts.set(qn("w:" + script), PROFILE["fonts"]["document"])
    for relation in doc.part.rels.values():
        if relation.reltype.endswith("/theme"):
            root = etree.fromstring(
                relation.target_part.blob,
                etree.XMLParser(resolve_entities=False, no_network=True),
            )
            for font in root.xpath(
                '//*[local-name()="majorFont" or local-name()="minorFont"]/*[local-name()="latin"]'
            ):
                font.set("typeface", PROFILE["fonts"]["document"])
            relation.target_part._blob = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True
            )
    for name in ["Normal", "Title", "Heading 1", "Heading 2"]:
        properties = doc.styles[name]._element.get_or_add_pPr()
        for border in list(properties.findall(qn("w:pBdr"))):
            properties.remove(border)
    first = doc.add_paragraph(title, "Title")
    if kind == "letter":
        # The supplied floating company-details block extends below the body
        # margin. Reserve its vertical clear space instead of wrapping title text.
        first.paragraph_format.space_before = Mm(24)

    first.alignment = (
        WD_ALIGN_PARAGRAPH.CENTER if kind == "letter" else WD_ALIGN_PARAGRAPH.LEFT
    )
    if draft:
        doc.add_paragraph(
            "Черновик · оформление Ideco. Содержание не прошло фактчекинг и ревью."
        )
    for section in sections:
        doc.add_heading(section.title, level=1)
        for paragraph in section.paragraphs:
            doc.add_paragraph(paragraph)
    doc.core_properties.identifier = STAMP
    doc.core_properties.author = "Ideco Content Factory"
    doc.core_properties.title = title
    doc.core_properties.subject = (
        "Черновик: оформление не означает утверждение содержания"
    )
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _textbox(slide, text, x, y, w, h, *, size=18, color="ink", bold=False):
    box = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    frame = box.text_frame
    frame.word_wrap = True
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
    for index, line in enumerate(text.split("\n")):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = line
        paragraph.alignment = PP_ALIGN.LEFT
        paragraph.space_after = SlidePt(0)
        paragraph.line_spacing = 1.15
        for run in paragraph.runs:
            run.font.name = PROFILE["fonts"]["presentation"]
            run.font.size = SlidePt(size)
            run.font.bold = bold
            run.font.color.rgb = SlideColor.from_string(_hex(color))
    return box


def _wrap_text(text, size, *, bold=False):
    """Measure supplied Cyrillic/Latin fonts, including unbroken wide glyphs."""
    filename = "Manrope-Bold.ttf" if bold else "Manrope-Regular.ttf"
    font = ImageFont.truetype(
        str(ASSETS / "fonts/manrope" / filename), size=round(size * 4)
    )
    maximum = 11.8 * 72 * 4 * 0.98
    lines, line = [], ""
    for word in text.split():
        candidate = line + " " + word if line else word
        if line and font.getlength(candidate) > maximum:
            lines.append(line)
            line = ""
        while font.getlength(word) > maximum:
            low, high = 1, len(word)
            while low < high:
                middle = (low + high + 1) // 2
                if font.getlength(word[:middle]) <= maximum:
                    low = middle
                else:
                    high = middle - 1
            lines.append(word[:low])
            word = word[low:]
        if word:
            line = line + " " + word if line else word
    if line:
        lines.append(line)
    return lines or [""]


def _slide(deck, title, *, draft=True):
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_picture(
        str(ASSETS / "ideco-logo-orange.png"),
        Inches(0.75),
        Inches(0.45),
        width=Inches(1.9),
    )
    _textbox(
        slide,
        "Черновик · оформление Ideco" if draft else "ideco.ru",
        0.75,
        7.0,
        10,
        0.25,
        size=10,
        color="purple",
    )
    heading_size = 28
    heading_lines = _wrap_text(title, heading_size, bold=True)
    while len(heading_lines) * heading_size * 1.15 > 1.4 * 72 and heading_size > 18:
        heading_size -= 1
        heading_lines = _wrap_text(title, heading_size, bold=True)
    _textbox(
        slide,
        "\n".join(heading_lines),
        0.75,
        1.3,
        11.8,
        1.4,
        size=heading_size,
        color="deep_purple",
        bold=True,
    )
    return slide


def build_pptx(title, sections, *, draft=True):
    sections = _content(title, sections)
    deck = Presentation()
    deck.slide_width = Inches(13.333333)
    deck.slide_height = Inches(7.5)
    cover = _slide(deck, title, draft=draft)
    if draft:
        _textbox(
            cover,
            "Пример применения фирменного стиля.\nСодержание не прошло фактчекинг и ревью.",
            0.75,
            3.2,
            11.8,
            1.2,
            size=20,
            color="purple",
        )
    for section in sections:
        lines = []
        for paragraph in section.paragraphs:
            lines.extend(_wrap_text(paragraph, 18))
            lines.append("")
        for start in range(0, len(lines), 10):
            heading = section.title if start == 0 else section.title + " · продолжение"
            slide = _slide(deck, heading, draft=draft)
            _textbox(
                slide,
                "\n".join(lines[start : start + 10]),
                0.75,
                2.95,
                11.8,
                3.7,
                size=18,
            )
    deck.core_properties.identifier = STAMP
    deck.core_properties.author = "Ideco Content Factory"
    deck.core_properties.title = title
    deck.core_properties.subject = (
        "Черновой макет; официальная мастер-презентация пока не поставлена"
    )
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()
