import io
from zipfile import ZipFile
import pytest
from agents.contracts import Draft, Section as DraftSection
from branding.artifacts import Section, build_docx, build_pptx
from core.pipeline.design import OfficeRenderer, inspect_office


@pytest.mark.parametrize(
    "paragraphs",
    [
        ("Учебный шлюз: экспорт CSV, версии и проверка доступа.",),
        tuple(
            "Длинный учебный абзац с кириллицей. "
            + ("Проверка сохранности текста и переноса строк. " * 12)
            + str(i)
            for i in range(12)
        ),
        ("Кириллица: ёж, съёмка, объём, Й; цифры 0123456789; знаки «кавычки» и №.",),
    ],
)
def test_actual_docx_pdf_preserves_complete_cyrillic_content(paragraphs):
    draft = Draft(
        title="Учебный материал",
        sections=(DraftSection(title="Проверки", paragraphs=paragraphs),),
    )
    data = build_docx(draft.title, [Section("Проверки", paragraphs)], draft=False)
    pdf, checks = OfficeRenderer().render(data, "docx", draft)
    assert pdf.startswith(b"%PDF")
    assert checks["passed"], checks["findings"]


def test_presentation_design_is_checked_but_missing_official_master_blocks():
    draft = Draft(
        title="Учебная презентация",
        sections=(
            DraftSection(title="Кириллица", paragraphs=("Проверка текста слайда.",)),
        ),
    )
    data = build_pptx(
        draft.title, [Section("Кириллица", ("Проверка текста слайда.",))], draft=False
    )
    pdf, checks = OfficeRenderer().render(data, "pptx", draft)
    assert pdf.startswith(b"%PDF")
    assert checks["findings"] == ["official_master_not_supplied"]
    assert not checks["passed"]


def test_missing_logo_cannot_pass_structure_check():
    data = build_docx("Материал", [Section("Раздел", ("Текст.",))])
    modified = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as original, ZipFile(modified, "w") as archive:
        for name in original.namelist():
            archive.writestr(
                name,
                b"not-the-official-logo" if "/media/" in name else original.read(name),
            )
    assert "official_logo_missing" in inspect_office(modified.getvalue(), "docx")
