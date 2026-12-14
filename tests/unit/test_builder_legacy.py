import io
from pathlib import Path
import zipfile

import pytest
from pptx import Presentation
from pptx.util import Inches
from PIL import Image

from builder.merge import count_slides_in_file, merge_pptx, remove_slides, slide_count


def deck(path, *titles):
    presentation = Presentation()
    presentation.slide_width = Inches(12)
    presentation.slide_height = Inches(7)
    for title in titles:
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = title
    presentation.save(path)
    return str(path)


def contents(data):
    return [shape.text for slide in Presentation(io.BytesIO(data)).slides for shape in slide.shapes if shape.has_text_frame]


def test_merge_keeps_slide_order_text_and_first_deck_dimensions(tmp_path):
    first = deck(tmp_path / "first.pptx", "A", "B")
    second = deck(tmp_path / "second.pptx", "C")
    result = merge_pptx([first, second])
    assert contents(result) == ["A", "B", "C"]
    assert slide_count(result) == 3
    with zipfile.ZipFile(io.BytesIO(result)) as archive:
        assert len(archive.namelist()) == len(set(archive.namelist()))
    assert Presentation(io.BytesIO(result)).slide_width == Inches(12)
    assert count_slides_in_file(first) == 2


def test_remove_slides_uses_one_based_indices_and_deduplicates(tmp_path):
    path = deck(tmp_path / "input.pptx", "A", "B", "C", "D")
    data = Path(path).read_bytes()
    assert contents(remove_slides(data, [2, 2, 4, 0, 100])) == ["A", "C"]


def test_unusable_input_reports_failure_instead_of_empty_presentation(tmp_path):
    bad = tmp_path / "bad.pptx"
    bad.write_text("Not a presentation")
    with pytest.raises(RuntimeError, match="слайды"):
        merge_pptx([str(bad), str(tmp_path / "absent.pptx")])
    assert count_slides_in_file(str(bad)) == 0


def test_merge_keeps_distinct_images_and_a_single_layout_per_slide(tmp_path):
    paths = []
    expected_images = []
    for index, color in enumerate(["red", "blue"]):
        image = tmp_path / f"image{index}.png"
        Image.new("RGB", (10, 10), color=color).save(image)
        expected_images.append(image.read_bytes())
        path = tmp_path / f"deck{index}.pptx"
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_picture(str(image), Inches(1), Inches(1))
        presentation.save(path)
        paths.append(str(path))
    result = Presentation(io.BytesIO(merge_pptx(paths)))
    assert [slide.shapes[0].image.blob for slide in result.slides] == expected_images
    assert [slide.slide_layout.name for slide in result.slides] == ["Blank", "Blank"]
