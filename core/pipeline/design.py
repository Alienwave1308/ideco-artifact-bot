"""Inspect actual generated Office bytes and render them in a bounded local process."""

from hashlib import sha256
import io
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from zipfile import ZipFile
from lxml import etree
from docx import Document
from pptx import Presentation
from branding.profile import ASSETS, PROFILE_SHA256, STAMP
from core.pipeline.guards import InvalidAgentOutput


class RendererUnavailable(RuntimeError):
    pass


def inspect_office(data, format, *, letter_template=None):
    findings = []
    allowed_media = set()
    if letter_template is not None:
        with ZipFile(letter_template) as template:
            allowed_media = {
                sha256(template.read(n)).hexdigest()
                for n in template.namelist()
                if "/media/" in n
            }
    with ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if name.endswith(".rels"):
                root = etree.fromstring(
                    archive.read(name),
                    etree.XMLParser(resolve_entities=False, no_network=True),
                )
                if any(n.get("TargetMode") == "External" for n in root):
                    findings.append("external_relationship")
        logo = (ASSETS / "ideco-logo-orange.png").read_bytes()
        media = [archive.read(n) for n in archive.namelist() if "/media/" in n]
        if logo not in media and not any(
            sha256(m).hexdigest() in allowed_media for m in media
        ):
            findings.append("official_logo_missing")
    if format == "docx":
        document = Document(io.BytesIO(data))
        if document.core_properties.identifier != STAMP:
            findings.append("wrong_brand_version")
        if document.styles["Normal"].font.name != "Open Sans":
            findings.append("wrong_font")
        if str(document.styles["Title"].font.color.rgb) != "FF5A1A":
            findings.append("wrong_title_color")
    elif format == "pptx":
        presentation = Presentation(io.BytesIO(data))
        if presentation.core_properties.identifier != STAMP:
            findings.append("wrong_brand_version")
        for slide in presentation.slides:
            for shape in slide.shapes:
                if (
                    shape.left < 0
                    or shape.top < 0
                    or shape.left + shape.width > presentation.slide_width + 10
                    or shape.top + shape.height > presentation.slide_height + 10
                ):
                    findings.append("shape_outside_slide")
                if shape.has_text_frame:
                    for p in shape.text_frame.paragraphs:
                        if any(r.font.name != "Manrope" for r in p.runs):
                            findings.append("wrong_font")
    else:
        raise ValueError("Unsupported material format")
    return sorted(set(findings))


class OfficeRenderer:
    id = "office-render-check"
    version = "1"
    synthetic = False

    def render(self, data, format, draft, *, letter_template=None):
        findings = inspect_office(data, format, letter_template=letter_template)
        if "external_relationship" in findings:
            raise RendererUnavailable("unsafe_office_relationship")
        executable = shutil.which("soffice") or shutil.which("libreoffice")
        if not executable:
            raise RendererUnavailable("renderer_not_configured")
        with tempfile.TemporaryDirectory(prefix="ideco-render-") as name:
            root = Path(name)
            root.chmod(0o700)
            source = root / ("material." + format)
            source.write_bytes(data)
            config = etree.Element("fontconfig")
            for family in ["manrope", "open-sans"]:
                etree.SubElement(config, "dir").text = str(ASSETS / "fonts" / family)
            etree.SubElement(config, "cachedir").text = str(root / "font-cache")
            alias = etree.SubElement(config, "alias")
            etree.SubElement(alias, "family").text = "TT Interphases Pro"
            prefer = etree.SubElement(alias, "prefer")
            etree.SubElement(prefer, "family").text = "Open Sans"
            font_config = root / "fonts.conf"
            font_config.write_bytes(etree.tostring(config))
            profile = (root / "lo-profile").as_uri()
            environment = os.environ | {"FONTCONFIG_FILE": str(font_config)}
            process = subprocess.Popen(
                [
                    executable,
                    f"-env:UserInstallation={profile}",
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(root),
                    str(source),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                start_new_session=True,
            )
            try:
                process.communicate(timeout=45)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise RendererUnavailable("renderer_timeout") from None
            output = root / "material.pdf"
            if (
                process.returncode
                or not output.is_file()
                or output.stat().st_size > 20000000
            ):
                raise RendererUnavailable("renderer_failed")
            pdf = output.read_bytes()
        import pdfplumber

        fonts = set()
        text = []
        with pdfplumber.open(io.BytesIO(pdf)) as document:
            if len(document.pages) > 100:
                raise RendererUnavailable("too_many_pages")
            for page in document.pages:
                text.append(page.extract_text() or "")
                for char in page.chars:
                    fonts.add(char["fontname"])
                    if (
                        char["x0"] < 0
                        or char["top"] < 0
                        or char["x1"] > page.width + 1
                        or char["bottom"] > page.height + 1
                    ):
                        findings.append("text_outside_page")
        normalize = lambda s: re.sub(r"\s+", "", s)
        rendered = normalize("".join(text))
        if any(normalize(block) not in rendered for block in draft.blocks.values()):
            findings.append("content_missing_in_render")
        if any(
            not any(family in font for family in ["Manrope", "OpenSans"])
            for font in fonts
        ):
            findings.append("font_substitution")
        # The supplied package has no official presentation master. Structural
        # compliance must not silently waive that production dependency.
        if format == "pptx":
            findings.append("official_master_not_supplied")
        report = {
            "artifact_hash": sha256(data).hexdigest(),
            "pdf_hash": sha256(pdf).hexdigest(),
            "draft_hash": draft.digest,
            "brand_hash": PROFILE_SHA256,
            "rendered": True,
            "fonts": sorted(fonts),
            "findings": sorted(set(findings)),
            "passed": not findings,
            "inspector": self.id,
            "version": self.version,
        }
        if letter_template is not None:
            report["template_hash"] = sha256(
                Path(letter_template).read_bytes()
            ).hexdigest()
        return pdf, report
